"""
Refill nutrition facts for products imported with empty `nutrients`.

Why: OFF product schema 1003 moved nutrition from `nutriments` to
`nutrition.aggregated_set`, and the bulk-dump import only read the old field, so
thousands of products that DO have label facts on OFF were stored with nutrients={}.

This fetches only those barcodes from the OFF product API (polite rate, resumable
cache), then rescores them in code. No Groq calls.

Usage:
  # 1) Dry run (default): fetch into the cache, report what would change. Writes nothing to the DB.
  python -m etl.refill_nutrients --cache refill_cache.jsonl
  # 2) Apply from the cache (no refetch):
  python -m etl.refill_nutrients --cache refill_cache.jsonl --apply
"""
import argparse
import asyncio
import csv
import gzip
import json
import logging
import os
import sys
import time
from typing import Any, Dict, List

import httpx
from sqlalchemy import text
from sqlmodel import select

from app.core.database import async_session_factory
from app.models.products import Product
from app.services.openfoodfacts import (
    HEADERS, extract_nutrients, has_real_nutrients, sanitize_nutrients,
)
from etl.pregenerate_groq import apply_deterministic_analysis

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

PRODUCT_URL = "https://world.openfoodfacts.org/api/v2/product/{barcode}.json"
# The CSV export has every product's per-100 g nutrient columns, at a tenth of the JSONL size.
CSV_URL = "https://openfoodfacts-ds.s3.eu-west-3.amazonaws.com/en.openfoodfacts.org.products.csv.gz"
FIELDS = ",".join([
    "code", "nutriments", "nutrition", "nutrition_data_per", "nutrient_levels",
    "nutriscore_grade", "nova_group", "nova_groups_tags", "serving_size",
])


def _load_cache(path: str) -> Dict[str, Dict[str, Any]]:
    done: Dict[str, Dict[str, Any]] = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                    done[rec["barcode"]] = rec
                except (ValueError, KeyError):
                    continue
    return done


async def _empty_barcodes() -> List[str]:
    async with async_session_factory() as session:
        rows = (await session.execute(
            select(Product.barcode, Product.nutrients).where(Product.source == "OFF")
        )).all()
    return sorted(b for b, n in rows if not has_real_nutrients(n))


async def fetch_all(barcodes: List[str], cache_path: str, per_minute: int) -> None:
    done = _load_cache(cache_path)
    todo = [b for b in barcodes if b not in done or done[b]["status"] == "error"]
    logger.info(f"{len(barcodes):,} empty products; {len(barcodes) - len(todo):,} already cached; fetching {len(todo):,}")
    interval = 60.0 / per_minute
    async with httpx.AsyncClient(headers=HEADERS, timeout=20.0) as client:
        with open(cache_path, "a", encoding="utf-8") as out:
            for i, barcode in enumerate(todo, 1):
                started = time.monotonic()
                rec: Dict[str, Any] = {"barcode": barcode}
                for attempt in range(4):
                    try:
                        r = await client.get(PRODUCT_URL.format(barcode=barcode), params={"fields": FIELDS})
                        if r.status_code == 429 or r.status_code >= 500:
                            raise httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
                        data = r.json() if r.status_code == 200 else {}
                        if data.get("status") == 1 and data.get("product"):
                            rec.update(status="found", product=data["product"])
                        else:
                            rec.update(status="not_found")
                        break
                    except (httpx.HTTPError, ValueError) as e:
                        rec.update(status="error", error=str(e))
                        await asyncio.sleep(min(60, 10 * (attempt + 1)))
                out.write(json.dumps(rec, ensure_ascii=False) + "\n")
                out.flush()
                if i % 250 == 0:
                    logger.info(f"Fetched {i:,}/{len(todo):,}")
                wait = interval - (time.monotonic() - started)
                if wait > 0:
                    await asyncio.sleep(wait)


async def download_parallel(url: str, dest: str, parts: int = 8) -> None:
    """One connection to OFF's S3 gets ~2 Mbit/s from India; 8 ranged connections get ~40."""
    async with httpx.AsyncClient(headers=HEADERS, timeout=60.0, follow_redirects=True) as client:
        size = int((await client.head(url)).headers["content-length"])
        if os.path.exists(dest) and os.path.getsize(dest) == size:
            logger.info(f"{dest} already downloaded")
            return
        step = -(-size // parts)
        done = [0] * parts
        with open(dest, "wb") as f:
            f.truncate(size)

        async def fetch(i: int) -> None:
            start, end = i * step, min(size, (i + 1) * step) - 1
            for attempt in range(5):
                pos = start + done[i]
                if pos > end:
                    return
                try:
                    async with client.stream("GET", url, headers={"Range": f"bytes={pos}-{end}"}) as r:
                        r.raise_for_status()
                        with open(dest, "r+b") as f:
                            f.seek(pos)
                            async for chunk in r.aiter_bytes(1 << 20):
                                f.write(chunk)
                                done[i] += len(chunk)
                    return
                except httpx.HTTPError as e:
                    logger.warning(f"part {i} retry {attempt + 1}: {e}")
                    await asyncio.sleep(3)
            raise RuntimeError(f"part {i} failed")

        async def progress() -> None:
            while sum(done) < size:
                await asyncio.sleep(30)
                logger.info(f"Downloaded {sum(done) / 1e6:,.0f} / {size / 1e6:,.0f} MB")

        ticker = asyncio.create_task(progress())
        try:
            await asyncio.gather(*(fetch(i) for i in range(parts)))
        finally:
            ticker.cancel()
        if sum(done) != size:
            raise RuntimeError(f"incomplete download: {sum(done)} of {size} bytes")


def _num(value: str):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def load_from_csv(csv_path: str, barcodes: List[str], cache_path: str) -> None:
    """Writes CSV rows for the wanted barcodes into the cache, in the API's product layout."""
    want = set(barcodes)
    done = _load_cache(cache_path)
    csv.field_size_limit(10 ** 8)
    added = 0
    with gzip.open(csv_path, "rt", encoding="utf-8", errors="ignore", newline="") as f, \
            open(cache_path, "a", encoding="utf-8") as out:
        reader = csv.DictReader(f, delimiter="\t")
        nutrient_cols = [c for c in reader.fieldnames or [] if c.endswith("_100g")]
        for row in reader:
            code = row.get("code") or ""
            if code not in want or done.get(code, {}).get("status") == "found":
                continue
            # The CSV fills its nutrient columns with OFF's ingredient-based estimates when no
            # label was entered (e.g. loose produce, "334.58000000000004 kcal" dal), without
            # marking them. Only rows whose label facts are entered count as label data.
            label_entered = "en:nutrition-facts-completed" in (row.get("states_tags") or "")
            nutriments = ({c: v for c in nutrient_cols if (v := _num(row.get(c))) is not None}
                          if label_entered else {})
            product = {
                "code": code,
                "nutriments": nutriments,
                "nutriscore_grade": row.get("nutriscore_grade") or None,
                "nova_group": row.get("nova_group") or None,
                "serving_size": row.get("serving_size") or None,
            }
            out.write(json.dumps({"barcode": code, "status": "found", "source": "csv", "product": product}) + "\n")
            added += 1
    logger.info(f"CSV: wrote {added:,} of {len(want):,} wanted barcodes to the cache")


def _refill_fields(p: Product, off: Dict[str, Any]) -> bool:
    nutrients = sanitize_nutrients(extract_nutrients(off))
    if not has_real_nutrients(nutrients):
        return False
    p.nutrients = nutrients
    if off.get("nutrient_levels"):
        p.nutrient_levels = off["nutrient_levels"]
    grade = str(off.get("nutriscore_grade") or "").lower().strip()
    if grade and grade not in ("unknown", "not-applicable"):
        p.nutri_score = grade
    if off.get("nova_group") is not None and p.nova_group is None:
        try:
            p.nova_group = int(off["nova_group"])
            p.nova_tags = off.get("nova_groups_tags") or p.nova_tags
        except (TypeError, ValueError):
            pass
    if off.get("serving_size") and not p.serving_size:
        p.serving_size = off["serving_size"]
    return True


async def apply_or_report(cache_path: str, apply: bool, samples: int = 10) -> None:
    cache = _load_cache(cache_path)
    found = {b: r["product"] for b, r in cache.items() if r.get("status") == "found"}
    counts = {"cached": len(cache), "found_on_off": len(found),
              "not_found": sum(r.get("status") == "not_found" for r in cache.values()),
              "errors": sum(r.get("status") == "error" for r in cache.values()),
              "gains_nutrients": 0, "still_empty": 0, "guessed_score_cleared": 0}
    verdicts: Dict[str, int] = {}
    shown: List[str] = []

    async with async_session_factory() as session:
        if not apply:
            # Belt and braces: the dry run cannot write even if something flushes.
            await session.execute(text("SET TRANSACTION READ ONLY"))
        # Every cached barcode that is still without label facts, whether or not OFF had it.
        barcodes = sorted(b for b, r in cache.items() if r.get("status") in ("found", "not_found"))
        for start in range(0, len(barcodes), 200):
            chunk = barcodes[start:start + 200]
            rows = (await session.execute(select(Product).where(Product.barcode.in_(chunk)))).scalars().all()
            for p in rows:
                if has_real_nutrients(p.nutrients):
                    continue  # filled since the fetch (e.g. by a live scan)
                with session.no_autoflush:
                    if p.barcode in found and _refill_fields(p, found[p.barcode]):
                        apply_deterministic_analysis(p)
                        counts["gains_nutrients"] += 1
                        verdicts[p.verdict] = verdicts.get(p.verdict, 0) + 1
                        if len(shown) < samples:
                            n = p.nutrients
                            shown.append(
                                f"{p.barcode}  {p.name[:30]:30} | {(p.brand or '')[:14]:14} | "
                                f"{n.get('energy-kcal_100g', '?')} kcal, sugar {n.get('sugars_100g', '?')} g, "
                                f"salt {n.get('salt_100g', '?')} g -> {p.health_score} {p.verdict}"
                            )
                        continue
                    counts["still_empty"] += 1
                    if p.health_score is not None or p.verdict is not None:
                        # Scored from estimates only: clear it and ask for a label photo instead.
                        apply_deterministic_analysis(p)
                        counts["guessed_score_cleared"] += 1
            if apply:
                await session.commit()
                logger.info(f"Applied through {start + len(chunk):,}/{len(barcodes):,}")
            else:
                # Drop the edited objects so loading the next chunk can't autoflush them.
                session.expunge_all()
        if not apply:
            await session.rollback()

    logger.info(("APPLIED" if apply else "DRY RUN (nothing written)") + f": {json.dumps(counts)}")
    logger.info(f"New verdicts: {json.dumps(verdicts)}")
    for line in shown:
        logger.info("  " + line)


async def recap_partial_labels(apply: bool) -> None:
    """Rescores already-scored rows whose label data lacks sugar or salt and that sit above the
    partial-label cap. Only those rows change, so Groq-written prose elsewhere is kept."""
    from app.services.scoring import PARTIAL_LABEL_CAP
    changed: Dict[str, int] = {}
    async with async_session_factory() as session:
        if not apply:
            await session.execute(text("SET TRANSACTION READ ONLY"))
        rows = (await session.execute(
            select(Product).where(Product.health_score > PARTIAL_LABEL_CAP)
        )).scalars().all()
        with session.no_autoflush:
            for p in rows:
                n = p.nutrients or {}
                if not has_real_nutrients(n):
                    continue
                if n.get("sugars_100g") is not None and (n.get("salt_100g") is not None or n.get("sodium_100g") is not None):
                    continue
                before = p.verdict
                apply_deterministic_analysis(p)
                key = f"{before}->{p.verdict}"
                changed[key] = changed.get(key, 0) + 1
        if apply:
            await session.commit()
        else:
            session.expunge_all()
            await session.rollback()
    logger.info(("APPLIED" if apply else "DRY RUN (nothing written)")
                + f" partial-label cap on already-scored rows: {json.dumps(changed)}")


def main():
    parser = argparse.ArgumentParser(description="Refill empty nutrients from Open Food Facts.")
    parser.add_argument("--cache", default="refill_nutrients_cache.jsonl", help="Resumable fetch cache (JSONL)")
    parser.add_argument("--apply", action="store_true", help="Write to the database (default: dry run)")
    parser.add_argument("--skip-fetch", action="store_true", help="Only report/apply from the existing cache")
    parser.add_argument("--limit", type=int, default=None, help="Fetch at most N barcodes (for a quick sample)")
    parser.add_argument("--per-minute", type=int, default=14, help="OFF throttles above ~15 product reads/min (measured Nov 2026)")
    parser.add_argument("--csv", help="Path of OFF's products CSV export (.csv.gz); downloaded there if missing. "
                                      "Fills the cache from it in minutes; the API then only fetches what it lacks.")
    args = parser.parse_args()

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    async def run():
        if not args.skip_fetch and not args.apply:
            barcodes = await _empty_barcodes()
            if args.limit:
                barcodes = barcodes[: args.limit]
            if args.csv:
                await download_parallel(CSV_URL, args.csv)
                load_from_csv(args.csv, barcodes, args.cache)
            await fetch_all(barcodes, args.cache, args.per_minute)
        await apply_or_report(args.cache, apply=args.apply)
        await recap_partial_labels(apply=args.apply)

    asyncio.run(run())


if __name__ == "__main__":
    main()

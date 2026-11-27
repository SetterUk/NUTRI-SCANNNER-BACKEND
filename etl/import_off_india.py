"""
Open Food Facts India Importer -> PostgreSQL `product` table.

Eliminates repeated live Open Food Facts HTTP calls by pre-populating PostgreSQL
with Indian packaged food products and deterministic scores (analysis_version=0
so the LLM explanation is generated lazily on first scan and cached).

Usage:
  1) Stream from local Open Food Facts bulk dump (.jsonl.gz):
     python -m etl.import_off_india --jsonl openfoodfacts-products.jsonl.gz

  2) Fetch directly from Open Food Facts India Search API (no bulk download needed):
     python -m etl.import_off_india --api --pages 50
"""
import argparse
import asyncio
import gzip
import json
import logging
import re
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional

import httpx
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import async_session_factory, init_db
from app.models.products import Product
from app.services.openfoodfacts import extract_nutrients, has_real_nutrients, sanitize_nutrients
from app.services.scoring import compute_health_score

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

BATCH_SIZE = 200


def _is_indian_product(raw: Dict[str, Any]) -> bool:
    code = str(raw.get("code") or "")
    if code.startswith("890"):
        return True
    countries_tags = raw.get("countries_tags") or []
    if any("india" in str(c).lower() for c in countries_tags):
        return True
    countries = str(raw.get("countries") or "").lower()
    return "india" in countries


def _build_image_url(code: str, raw: Dict[str, Any]) -> Optional[str]:
    direct = raw.get("image_front_url") or raw.get("image_url")
    if direct:
        return direct
    images = raw.get("images")
    if not isinstance(images, dict) or not images:
        return None

    # Prefer front_en, then any front_*, then "1"
    key = None
    if "front_en" in images:
        key = "front_en"
    else:
        for k in images:
            if str(k).startswith("front_"):
                key = k
                break
    if not key and "1" in images:
        key = "1"
    if not key:
        return None

    info = images.get(key)
    if not isinstance(info, dict) or not info.get("rev"):
        return None
    rev = info["rev"]

    digits = re.sub(r"\D", "", code)
    if not digits:
        return None
    if len(digits) <= 8:
        folder = digits
    else:
        padded = digits.zfill(13)
        folder = f"{padded[:3]}/{padded[3:6]}/{padded[6:9]}/{padded[9:]}"
    return f"https://images.openfoodfacts.org/images/products/{folder}/{key}.{rev}.400.jpg"


def _to_product_row(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    code = str(raw.get("code") or "").strip()
    digits = re.sub(r"\D", "", code)
    # Valid retail barcodes (EAN-8, UPC-A, EAN-13, ITF-14) are 8-14 digits; reject junk 15-26 digit codes.
    if not code or len(digits) < 8 or len(digits) > 14:
        return None
    name = (
        raw.get("product_name")
        or raw.get("product_name_en")
        or raw.get("product_name_hi")
        or raw.get("generic_name")
        or ""
    ).strip()
    if not name:
        return None

    # Reads both the classic `nutriments` dict and the 2026 `nutrition.aggregated_set` layout.
    nutrients = sanitize_nutrients(extract_nutrients(raw))
    ingredients_text = (raw.get("ingredients_text") or raw.get("ingredients_text_en") or "").strip()
    if not nutrients and not ingredients_text:
        return None

    ingredients_tags = raw.get("ingredients_tags") or []
    ingredients_list = (
        [t.replace("en:", "").replace("-", " ").title() for t in ingredients_tags]
        if ingredients_tags
        else ([i.strip() for i in ingredients_text.split(",") if i.strip()] or ["Unknown Ingredients"])
    )

    nova_raw = raw.get("nova_group")
    try:
        nova_group = int(nova_raw) if nova_raw is not None else None
    except (TypeError, ValueError):
        nova_group = None

    nutri_score = raw.get("nutriscore_grade") or raw.get("nutrition_grades")
    if nutri_score:
        nutri_score = str(nutri_score).lower().strip()
        if nutri_score in ("unknown", "not-applicable", ""):
            nutri_score = None

    categories = raw.get("categories_tags") or []
    categories_str = ",".join(str(c) for c in categories) if isinstance(categories, list) else str(raw.get("categories") or "")
    additives_tags = raw.get("additives_tags") or []
    food_groups = raw.get("food_groups_tags") or raw.get("food_groups") or []
    diet_tags = raw.get("ingredients_analysis_tags") or []
    nutrient_levels = raw.get("nutrient_levels") or {}
    allergens = raw.get("allergens") or ",".join(raw.get("allergens_tags") or [])
    serving_size = raw.get("serving_size")

    # Never assign a health_score or verdict when nutrition facts are completely empty.
    has_nutrients = has_real_nutrients(nutrients)
    score_res = compute_health_score(
        nutrients=nutrients,
        nova_group=nova_group,
        nutri_score=nutri_score,
        additives_tags=additives_tags,
        nutrient_levels=nutrient_levels,
        ingredients=ingredients_list,
        ingredients_text=ingredients_text,
        categories=categories_str,
        serving_size=serving_size,
        product_name=name,
        food_groups=food_groups,
        off_allergens=allergens,
    )

    now = datetime.utcnow()
    return {
        "barcode": code[:64],
        "name": name[:255],
        "brand": (raw.get("brands") or "")[:255] or None,
        "image_url": _build_image_url(code, raw),
        "ingredients": ingredients_list[:100],
        "ingredients_text": ingredients_text[:4000] or None,
        "nutrients": nutrients,
        "quantity": raw.get("quantity"),
        "nova_group": nova_group,
        "nova_tags": raw.get("nova_groups_tags") or [],
        "nutri_score": nutri_score,
        "categories": categories_str[:2000] or None,
        "food_groups": food_groups,
        "diet_tags": diet_tags,
        "verdict": score_res.verdict if has_nutrients else None,
        "is_good_for_health": score_res.is_good_for_health if has_nutrients else None,
        "health_scale": score_res.health_scale if has_nutrients else None,
        "safe_consumption_frequency": score_res.safe_consumption_frequency if has_nutrients else None,
        "health_score": score_res.health_score if has_nutrients else None,
        "score_breakdown": {
            "concerns": score_res.concerns,
            "positives": score_res.positives,
            "category": score_res.category_group,
            "allergens": score_res.allergens,
            "data_confidence": score_res.data_confidence,
        },
        "analysis_version": 0,  # Triggers lazy LLM explanation on first user scan
        "source": "OFF",
        "scan_count": 0,
        "countries": (raw.get("countries") or "India")[:500],
        "allergens": allergens[:1000] or None,
        "additives_tags": additives_tags,
        "serving_size": serving_size,
        "ecoscore_grade": raw.get("ecoscore_grade"),
        "nutrient_levels": nutrient_levels,
        "packaging": (raw.get("packaging") or "")[:500] or None,
        "created_at": now,
        "updated_at": now,
    }


async def _upsert_batch(session: AsyncSession, rows: List[Dict[str, Any]]) -> int:
    if not rows:
        return 0
    stmt = pg_insert(Product).values(rows)
    update_cols = {
        c: stmt.excluded[c]
        for c in (
            "name", "brand", "image_url", "ingredients", "ingredients_text", "nutrients",
            "quantity", "nova_group", "nova_tags", "nutri_score", "categories", "food_groups",
            "diet_tags", "verdict", "is_good_for_health", "health_scale",
            "safe_consumption_frequency", "health_score", "score_breakdown",
            "countries", "allergens", "additives_tags", "serving_size",
            "ecoscore_grade", "nutrient_levels", "packaging", "updated_at",
        )
    }
    stmt = stmt.on_conflict_do_update(index_elements=["barcode"], set_=update_cols)
    await session.execute(stmt)
    await session.commit()
    return len(rows)


async def import_from_jsonl(path: str, limit: Optional[int] = None):
    await init_db()
    opener = gzip.open if path.endswith(".gz") else open
    batch: List[Dict[str, Any]] = []
    total_saved = 0
    scanned = 0

    async with async_session_factory() as session:
        with opener(path, "rt", encoding="utf-8", errors="ignore") as f:
            for line in f:
                scanned += 1
                if scanned % 50000 == 0:
                    logger.info(f"Heartbeat: scanned {scanned:,} lines | imported {total_saved:,} Indian products...")
                lower_line = line.lower()
                if "india" not in lower_line and '"890' not in lower_line:
                    continue
                try:
                    raw = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not _is_indian_product(raw):
                    continue
                row = _to_product_row(raw)
                if not row:
                    continue
                batch.append(row)
                if len(batch) >= BATCH_SIZE:
                    total_saved += await _upsert_batch(session, batch)
                    batch.clear()
                    logger.info(f"Scanned {scanned} lines | Imported {total_saved} Indian products...")
                if limit and total_saved >= limit:
                    break
        if batch:
            total_saved += await _upsert_batch(session, batch)
    logger.info(f"Done! Imported {total_saved} Indian products from {path}.")


async def import_from_api(pages: int = 50, page_size: int = 100):
    await init_db()
    total_saved = 0
    url = "https://in.openfoodfacts.org/api/v2/search"
    fields = (
        "code,product_name,product_name_en,brands,image_front_url,image_url,"
        "ingredients_text,ingredients_text_en,ingredients_tags,nutriments,quantity,"
        "nova_group,nova_groups_tags,nutriscore_grade,categories_tags,food_groups_tags,"
        "ingredients_analysis_tags,countries,countries_tags,allergens,allergens_tags,"
        "additives_tags,serving_size,ecoscore_grade,nutrient_levels,packaging"
    )

    async with httpx.AsyncClient(timeout=30.0) as client, async_session_factory() as session:
        for page in range(1, pages + 1):
            params = {
                "countries_tags_en": "india",
                "sort_by": "unique_scans_n",
                "page": page,
                "page_size": page_size,
                "fields": fields,
            }
            resp = await client.get(url, params=params, headers={"User-Agent": "HealthHeat-ETL/1.0"})
            if resp.status_code != 200:
                logger.warning(f"Page {page} returned HTTP {resp.status_code}, stopping.")
                break
            products = resp.json().get("products") or []
            if not products:
                break
            rows = [r for p in products if (r := _to_product_row(p)) is not None]
            if rows:
                total_saved += await _upsert_batch(session, rows)
            logger.info(f"Page {page}/{pages} | Total imported: {total_saved}")
            await asyncio.sleep(0.4)  # polite rate limit

    logger.info(f"Done! Imported {total_saved} top Indian products from Open Food Facts API.")


def main():
    parser = argparse.ArgumentParser(description="Import Open Food Facts India products into PostgreSQL.")
    parser.add_argument("--jsonl", help="Path to openfoodfacts-products.jsonl.gz")
    parser.add_argument("--limit", type=int, default=None, help="Max products to import from jsonl")
    parser.add_argument("--api", action="store_true", help="Fetch top Indian products via OFF API")
    parser.add_argument("--pages", type=int, default=50, help="Number of API pages (100 products/page)")
    args = parser.parse_args()

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    if args.jsonl:
        asyncio.run(import_from_jsonl(args.jsonl, limit=args.limit))
    elif args.api:
        asyncio.run(import_from_api(pages=args.pages))
    else:
        parser.error("Specify either --jsonl <path> or --api")


if __name__ == "__main__":
    main()

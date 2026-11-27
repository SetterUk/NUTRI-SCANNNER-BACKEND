"""
Populate missing generic explanations for pre-imported products in PostgreSQL.

Two modes:
  1) --fill-deterministic (instant, $0 cost, fills all ~12,989 rows in seconds):
     Uses scoring.py + nutritionist.explain() + additive/ingredient flagging so
     every product in Neon has non-null health_reason, summary, nutrition_analysis,
     and ingredients_analysis with analysis_version=4 (zero 6s LLM wait on scan).

  2) --groq --limit 500 (upgrades top products with Groq llama-3.3-70b-versatile):
     Rotates across GROQ_API_KEYS and gracefully stops on daily rate limits.
"""
import argparse
import asyncio
import json
import logging
import sys
from datetime import datetime
from typing import Any, Dict, List

from sqlalchemy import update
from sqlmodel import select

from app.agents.nutritionist import breakdown, explain
from app.core.database import async_session_factory
from app.models.products import Product
from app.services.openfoodfacts import MISSING_NUTRITION_MESSAGE, has_real_nutrients
from app.services.scoring import (
    _RED_ADDITIVES,
    _ORANGE_ADDITIVES,
    _GREEN_ADDITIVES,
    compute_health_score,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

GENERIC_ANALYSIS_VERSION = 4
GROQ_MODEL = "openai/gpt-oss-120b"


def _deterministic_ingredients_analysis(product: Product) -> List[Dict[str, str]]:
    """Builds clean ingredient/additive flags without an LLM call."""
    out: List[Dict[str, str]] = []
    seen = set()

    for tag in (product.additives_tags or []):
        code = str(tag).lower().replace("en:", "").replace("-", "").strip()
        if not code or code in seen:
            continue
        seen.add(code)
        if code in _RED_ADDITIVES:
            out.append({
                "name": code.upper(),
                "quantity": "Additive",
                "status": "Bad",
                "reason": "High-risk additive (artificial color, preservative, or sweetener to avoid).",
            })
        elif code in _ORANGE_ADDITIVES:
            out.append({
                "name": code.upper(),
                "quantity": "Additive",
                "status": "Moderate",
                "reason": "Moderate-risk additive — best limited in daily diet.",
            })
        elif code in _GREEN_ADDITIVES:
            out.append({
                "name": code.upper(),
                "quantity": "Additive",
                "status": "Good",
                "reason": "Naturally occurring or safe food acid/vitamin.",
            })

    for ing in (product.ingredients or [])[:10]:
        name = str(ing).strip()
        if not name or name.lower() in seen or name == "Unknown Ingredients":
            continue
        seen.add(name.lower())
        low = name.lower()
        if any(w in low for w in ("sugar", "glucose", "fructose", "syrup", "palm oil", "palmolein", "maida", "refined wheat")):
            status, reason = "Bad", "Refined sugar, refined flour, or high-saturated-fat oil."
        elif any(w in low for w in ("whole", "oat", "millet", "almond", "peanut", "lentil", "dal", "milk", "fiber")):
            status, reason = "Good", "Whole-food or nutrient-dense ingredient."
        else:
            status, reason = "Moderate", "Standard food ingredient."
        out.append({"name": name, "quantity": "Listed", "status": status, "reason": reason})
        if len(out) >= 12:
            break
    return out


_SWAP_TIPS = {
    "beverages": "Swap sugary or artificially sweetened drinks for unsweetened nimbu pani, fresh coconut water, or plain chaas.",
    "confectionery": "Keep portions small and pair with unsweetened nuts, or swap for dates, dark chocolate (70%+), or roasted makhana.",
    "snacks": "Pair a small portion with roasted chana or sprouts, or swap fried/refined snacks for roasted makhana or unsalted almonds.",
    "grains_bakery": "Choose 100% whole-grain/millet options without palm oil or added sugar, and pair with protein like dahi or paneer.",
    "dairy": "Prefer plain unsweetened curd, paneer, or milk over flavored/sweetened dairy.",
    "condiments": "Use sparingly as a flavouring rather than a main component; homemade chutneys cut hidden salt and sugar.",
    "oils": "Use measured teaspoons (1–2 tsp per meal) and rotate cold-pressed mustard, groundnut, or olive oil.",
    "protein_foods": "Great protein base—pair with high-fiber vegetables or whole grains for sustained energy.",
    "whole_foods": "Minimally processed whole food—great as an everyday staple in balanced portions.",
}


def _rich_summary(scoring, product: Product, fallback_exp: dict) -> str:
    """Builds a natural, category- and nutrient-specific summary with Indian swap advice."""
    cat = scoring.category_group or "packaged_foods"
    concerns = [c.lower() for c in (scoring.concerns or [])]
    positives = [p.lower() for p in (scoring.positives or [])]

    highlights = []
    if positives:
        highlights.append(f"stands out for {', '.join(positives[:2])}")
    if concerns:
        highlights.append(f"is held back by {', '.join(concerns[:2])}")

    if highlights:
        first_sent = f"{product.name} {' and '.join(highlights)}."
    else:
        first_sent = fallback_exp["summary"]

    tip = _SWAP_TIPS.get(cat, f"Keep portions aligned with the suggested frequency ({scoring.safe_consumption_frequency}).")
    if scoring.health_score >= 70:
        second_sent = f"Fits well into a balanced Indian diet ({scoring.safe_consumption_frequency})."
    else:
        second_sent = f"Suggested frequency: {scoring.safe_consumption_frequency}. {tip}"
    return f"{first_sent} {second_sent}"


def apply_deterministic_analysis(p: Product) -> bool:
    """Scores and explains a product in code ($0). Returns False when it has no nutrition
    facts: then score and verdict are cleared rather than guessed."""
    p.analysis_version = GENERIC_ANALYSIS_VERSION
    p.updated_at = datetime.utcnow()
    if not has_real_nutrients(p.nutrients):
        p.verdict = None
        p.is_good_for_health = None
        p.health_scale = None
        p.safe_consumption_frequency = None
        p.health_score = None
        p.health_reason = MISSING_NUTRITION_MESSAGE
        p.summary = MISSING_NUTRITION_MESSAGE
        p.nutrition_analysis = None
        p.ingredients_analysis = _deterministic_ingredients_analysis(p)
        return False
    scoring = compute_health_score(
        nutrients=p.nutrients or {},
        nova_group=p.nova_group,
        nutri_score=p.nutri_score,
        additives_tags=p.additives_tags or [],
        nutrient_levels=p.nutrient_levels or {},
        ingredients=p.ingredients or [],
        ingredients_text=p.ingredients_text or "",
        categories=p.categories,
        serving_size=p.serving_size,
        product_name=p.name,
        food_groups=p.food_groups or [],
        off_allergens=p.allergens,
    )
    exp = explain(scoring, p.name, p.nutrients or {})
    p.verdict = scoring.verdict
    p.is_good_for_health = scoring.is_good_for_health
    p.health_scale = scoring.health_scale
    p.safe_consumption_frequency = scoring.safe_consumption_frequency
    p.health_score = scoring.health_score
    p.score_breakdown = breakdown(scoring)
    p.health_reason = exp["health_reason"]
    p.summary = _rich_summary(scoring, p, exp)
    p.nutrition_analysis = exp["nutrition_analysis"]
    p.ingredients_analysis = _deterministic_ingredients_analysis(p)
    return True


async def fill_deterministic(batch_size: int = 250, refresh_templates: bool = False):
    updated_total = 0
    last_barcode = ""
    async with async_session_factory() as session:
        while True:
            if refresh_templates:
                # Only update rows that still have the old short template (never overwrite Groq-upgraded prose)
                stmt = (
                    select(Product)
                    .where(
                        Product.barcode > last_barcode,
                        (Product.summary.ilike("%was compared with other%")) | (Product.summary.is_(None)),
                    )
                    .order_by(Product.barcode.asc())
                    .limit(batch_size)
                )
            else:
                stmt = (
                    select(Product)
                    .where((Product.analysis_version < GENERIC_ANALYSIS_VERSION) | (Product.summary.is_(None)))
                    .limit(batch_size)
                )
            rows = (await session.execute(stmt)).scalars().all()
            if not rows:
                break
            last_barcode = rows[-1].barcode

            for p in rows:
                apply_deterministic_analysis(p)
                session.add(p)

            await session.commit()
            updated_total += len(rows)
            logger.info(f"Filled rich explanations for {updated_total:,} products...")

    logger.info(f"Done! {updated_total:,} products now have rich instant responses.")


async def upgrade_with_groq(limit: int = 500, offset: int = 0):
    # Imported here: GroqKeyManager raises at import when no keys are set, and the
    # deterministic modes (and etl.refill_nutrients) must run without Groq.
    from app.core.groq_manager import groq_manager
    upgraded = 0
    async with async_session_factory() as session:
        stmt = (
            select(Product)
            .where(Product.image_url.is_not(None), Product.health_score.is_not(None))
            .order_by(Product.scan_count.desc(), Product.barcode.asc())
            .offset(offset)
            .limit(limit)
        )
        rows = (await session.execute(stmt)).scalars().all()
        logger.info(f"Upgrading {len(rows)} products with Groq ({GROQ_MODEL})...")

        for p in rows:
            prompt = (
                f"Product: {p.name} ({p.brand or 'Unknown'})\n"
                f"Score: {p.health_score}/100 ({p.verdict})\n"
                f"Concerns: {(p.score_breakdown or {}).get('concerns', [])}\n"
                f"Positives: {(p.score_breakdown or {}).get('positives', [])}\n"
                f"Ingredients: {(p.ingredients_text or '')[:800]}\n"
                "Return JSON with keys: health_reason (1 sentence), summary (2 crisp sentences)."
            )
            max_attempts = max(3, len(groq_manager.keys))
            for attempt in range(max_attempts):
                client = groq_manager.get_best_client()
                try:
                    resp = await client.chat.completions.create(
                        model=GROQ_MODEL,
                        messages=[
                            {"role": "system", "content": "Output valid JSON only with keys health_reason and summary."},
                            {"role": "user", "content": prompt},
                        ],
                        response_format={"type": "json_object"},
                        temperature=0.2,
                        max_tokens=1500,
                    )
                    data = json.loads(resp.choices[0].message.content)
                    if data.get("health_reason"):
                        p.health_reason = str(data["health_reason"]).strip()
                    if data.get("summary"):
                        p.summary = str(data["summary"]).strip()
                    p.updated_at = datetime.utcnow()
                    session.add(p)
                    upgraded += 1
                    if upgraded % 25 == 0:
                        await session.commit()
                        logger.info(f"Groq upgraded {upgraded}/{len(rows)}...")
                    await asyncio.sleep(0.5)
                    break
                except Exception as e:
                    err_str = str(e).lower()
                    if "429" in err_str or "rate limit" in err_str:
                        groq_manager.mark_rate_limited(client, retry_after_seconds=60.0)
                        logger.warning(f"Groq rate limit hit on attempt {attempt+1}, switching keys...")
                        await asyncio.sleep(1)
                    elif "401" in err_str or "invalid_api_key" in err_str or "invalid api key" in err_str:
                        groq_manager.mark_rate_limited(client, retry_after_seconds=86400.0)
                        logger.warning(f"Disabled invalid Groq API key on attempt {attempt+1}, retrying with next key...")
                    else:
                        logger.warning(f"Skipping {p.barcode}: {e}")
                        break
        await session.commit()
    logger.info(f"Groq upgrade finished: {upgraded} products updated.")


def main():
    parser = argparse.ArgumentParser(description="Pre-generate product explanations in Neon.")
    parser.add_argument("--fill-deterministic", action="store_true", help="Fill all NULL products instantly ($0)")
    parser.add_argument("--refresh-templates", action="store_true", help="Upgrade short template summaries with rich Indian swap prose (preserves Groq rows)")
    parser.add_argument("--groq", action="store_true", help="Upgrade top products with Groq")
    parser.add_argument("--limit", type=int, default=500, help="Max products for Groq upgrade")
    parser.add_argument("--offset", type=int, default=0, help="Offset to skip already upgraded products")
    args = parser.parse_args()

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    if args.fill_deterministic:
        asyncio.run(fill_deterministic())
    elif args.refresh_templates:
        asyncio.run(fill_deterministic(refresh_templates=True))
    elif args.groq:
        asyncio.run(upgrade_with_groq(limit=args.limit, offset=args.offset))
    else:
        parser.error("Specify --fill-deterministic or --groq")


if __name__ == "__main__":
    main()

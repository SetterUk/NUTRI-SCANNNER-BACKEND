import asyncio
import logging
import httpx
from typing import Optional, Dict, Any, List

logger = logging.getLogger(__name__)

# OFF asks every app to identify itself; anonymous clients get throttled first.
HEADERS = {"User-Agent": "HealthHeat/1.0 (Android nutrition app; https://nutri-scanner.onrender.com)"}

PRODUCT_URL = "https://world.openfoodfacts.org/api/v2/product/{barcode}.json"
# The classic /cgi/search.pl and /api/v2/search endpoints are frequently unavailable;
# search-a-licious is OFF's supported search service.
SEARCH_URL = "https://search.openfoodfacts.org/search"

# The search index has no ingredient text or additives, so it is only used to shortlist;
# the shortlisted products are then fetched in full with get_product_from_api().
_SEARCH_FIELDS = "code,product_name,brands,nutriscore_grade,nutriscore_score"


def _diet_tags(product: Dict[str, Any]) -> List[str]:
    """OFF's vegan/vegetarian analysis, e.g. ['en:non-vegan', 'en:vegetarian']."""
    return [t for t in product.get("ingredients_analysis_tags") or []
            if "vegan" in t or "vegetarian" in t]


class OFFUnavailable(Exception):
    """OFF is down or throttling us. Distinct from "product not found"."""


async def get_product_from_api(barcode: str, retries: int = 1) -> Optional[Dict[str, Any]]:
    """Returns None when OFF doesn't know the barcode; raises OFFUnavailable when OFF can't answer."""
    url = PRODUCT_URL.format(barcode=barcode)
    last_error = None
    for attempt in range(retries + 1):
        try:
            async with httpx.AsyncClient(headers=HEADERS) as client:
                response = await client.get(url, timeout=10.0)
            if response.status_code >= 500 or response.status_code == 429:
                raise OFFUnavailable(f"HTTP {response.status_code}")
            try:
                data = response.json()
            except ValueError:
                # OFF serves an HTML "temporarily unavailable" page when overloaded
                raise OFFUnavailable("non-JSON response")
            if data.get("status") != 1:
                return None
            return _product_fields(data["product"])
        except (OFFUnavailable, httpx.HTTPError) as e:
            last_error = e
            if attempt < retries:
                await asyncio.sleep(0.8 * (attempt + 1))
    logger.warning(f"OFF unavailable for {barcode}: {last_error}")
    raise OFFUnavailable(str(last_error))


# OFF product schema 1003 (2026) replaced the flat `nutriments` dict with
# `nutrition.aggregated_set`; bulk dumps carry the new layout for migrated products.
_UNIT_TO_GRAMS = {"g": 1.0, "mg": 1e-3, "µg": 1e-6, "μg": 1e-6, "mcg": 1e-6, "ug": 1e-6}
_ESTIMATE_KEYS = ("fruits-vegetables-nuts", "fruits-vegetables-legumes")


MISSING_NUTRITION_MESSAGE = (
    "Nutrition facts are missing for this product. Snap the back label to get a verified score."
)


# Values printed on a nutrition label. OFF's v2 view also carries ingredient-based estimates
# (e.g. added-sugars_100g, fruit/veg %) as plain keys; those alone are not label facts.
_CORE_NUTRIENTS = (
    "energy-kcal_100g", "energy_100g", "energy-kj_100g", "fat_100g", "saturated-fat_100g",
    "carbohydrates_100g", "sugars_100g", "proteins_100g", "salt_100g", "sodium_100g", "fiber_100g",
)


def has_real_nutrients(nutrients: Any) -> bool:
    """True when at least one nutrition-label value (energy, fat, sugar, salt, ...) is present."""
    return isinstance(nutrients, dict) and any(nutrients.get(k) is not None for k in _CORE_NUTRIENTS)


def _nutrients_from_set(nset: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, entry in (nset.get("nutrients") or {}).items():
        if not isinstance(entry, dict) or entry.get("value") is None:
            continue
        try:
            value = float(entry["value"])
        except (TypeError, ValueError):
            continue
        unit = (entry.get("unit") or "").strip()
        if entry.get("source") == "estimate":
            # Old dumps kept only the fruit/veg share estimate, under its own key.
            if key in _ESTIMATE_KEYS:
                out[f"{key}-estimate-from-ingredients_100g"] = value
            continue
        if unit in _UNIT_TO_GRAMS:
            value *= _UNIT_TO_GRAMS[unit]
            unit = "g"
        elif key == "energy" and unit == "kcal":
            out.setdefault("energy-kcal_100g", value)
            value, unit = value * 4.184, "kJ"
        out[key] = value
        out[f"{key}_100g"] = value
        out[f"{key}_value"] = value
        out[f"{key}_unit"] = unit
    return out


def extract_nutrients(product: Dict[str, Any]) -> Dict[str, Any]:
    """Per-100 g/ml nutrients in the classic flat `nutriments` layout, from either schema."""
    legacy = product.get("nutriments")
    if has_real_nutrients(legacy):
        return legacy
    nutrition = product.get("nutrition")
    if not isinstance(nutrition, dict):
        return {}
    sets = [nutrition.get("aggregated_set")] + list(nutrition.get("input_sets") or [])
    for nset in sets:
        if (isinstance(nset, dict) and nset.get("per") in ("100g", "100ml")
                and nset.get("preparation", "as_sold") == "as_sold"):
            found = _nutrients_from_set(nset)
            if has_real_nutrients(found):
                return found
    return legacy if isinstance(legacy, dict) else {}


# Upper bounds per 100 g/ml; anything above is a data-entry error, not food.
_NUTRIENT_LIMITS = {
    "energy-kcal_100g": 950.0, "energy_100g": 4000.0, "energy-kj_100g": 4000.0,
    "sugars_100g": 100.0, "salt_100g": 100.0, "sodium_100g": 40.0, "fat_100g": 100.0,
    "saturated-fat_100g": 100.0, "proteins_100g": 100.0, "fiber_100g": 100.0,
    "carbohydrates_100g": 100.0,
}


def sanitize_nutrients(raw_nutrients: Any) -> Dict[str, Any]:
    """Drops physically impossible values (e.g. 31,000 kcal/100 g or >100 g/100 g)."""
    if not isinstance(raw_nutrients, dict):
        return {}
    cleaned = dict(raw_nutrients)
    for key, limit in _NUTRIENT_LIMITS.items():
        if key not in cleaned:
            continue
        try:
            val = float(cleaned[key])
            bad = val < 0 or val > limit
        except (TypeError, ValueError):
            bad = True
        if bad:
            cleaned.pop(key, None)
    if not has_real_nutrients(cleaned):
        return {}
    return cleaned


def _product_fields(product: Dict[str, Any]) -> Dict[str, Any]:
    name = (
        product.get("product_name")
        or product.get("product_name_en")
        or product.get("product_name_hi")
        or product.get("generic_name")
        or "Unknown Product"
    )
    return {
        "name": name,
        "brand": product.get("brands", "Unknown Brand"),
        "image_url": product.get("image_url", None),
        "image_small_url": product.get("image_front_small_url") or product.get("image_url"),
        "quantity": product.get("quantity", ""),
        "ingredients_text": product.get("ingredients_text", ""),
        "ingredients_tags": product.get("ingredients_original_tags", []),
        "nutri_score": product.get("nutriscore_grade", "unknown"),
        "nova_group": product.get("nova_group"),
        "nova_tags": product.get("nova_groups_tags", []),
        # Full list, broad → specific. Keeping only the first (broadest) tag put most
        # Indian snacks in the wrong scoring group.
        "categories": ",".join(product.get("categories_tags") or []) or None,
        "food_groups": product.get("food_groups_tags") or [],
        "diet_tags": _diet_tags(product),
        "nutrients": sanitize_nutrients(extract_nutrients(product)),
        "countries": product.get("countries", ""),
        "allergens": ",".join(product.get("allergens_tags") or []) or product.get("allergens", ""),
        "additives_tags": product.get("additives_tags", []),
        "serving_size": product.get("serving_size", ""),
        "ecoscore_grade": product.get("ecoscore_grade", ""),
        "nutrient_levels": product.get("nutrient_levels", {}),
        "packaging": product.get("packaging", "")
    }


async def search_category_candidates(category_tag: str, exclude_code: str,
                                     page_size: int = 30) -> List[Dict[str, Any]]:
    """Barcodes of products sold in India in the same OFF category, best Nutri-Score first."""
    params = {
        "q": f'categories_tags:"{category_tag}" AND countries_tags:"en:india"',
        "page_size": page_size,
        "fields": _SEARCH_FIELDS,
        "sort_by": "nutriscore_score",
    }
    try:
        async with httpx.AsyncClient(headers=HEADERS) as client:
            response = await client.get(SEARCH_URL, params=params, timeout=8.0)
            response.raise_for_status()
            hits = response.json().get("hits") or []
    except Exception as e:
        logger.warning(f"OFF alternatives search failed for {category_tag}: {e}")
        return []

    return [
        {"code": h["code"], "nutri_score": h.get("nutriscore_grade")}
        for h in hits
        if h.get("code") and h["code"] != exclude_code and h.get("product_name")
    ]

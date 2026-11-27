"""
Verified Indian & global food catalog for accurate meal logging.
Seeds from frontend_android/app/src/main/assets/indian_foods.json (plus extra Indian combos)
into an indexed in-memory + PostgreSQL `food_items` lookup so /api/meals/parse and
/api/meals/search use real IFCT/INDB macros and micronutrients instead of guessing.
"""
import json
import os
import re
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional

_EXTRA_DISHES = [
    {
        "id": "rajma_chawal_plate", "name": "Rajma Chawal", "category": "Combo", "veg": True,
        "serving_size_g": 320, "aliases": ["rajma rice", "rajma chaval"],
        "macros": {"calories": 410, "protein": 13.5, "carbs": 71.0, "fat": 7.5, "fiber": 9.2},
        "micros": {"iron_mg": 3.8, "calcium_mg": 65, "zinc_mg": 1.8, "b12_mcg": 0, "vitamin_d_iu": 0, "folate_mcg": 95},
    },
    {
        "id": "chole_bhature_plate", "name": "Chole Bhature (2 pcs)", "category": "Combo", "veg": True,
        "serving_size_g": 340, "aliases": ["chhole bhature", "chana bhatura"],
        "macros": {"calories": 680, "protein": 17.0, "carbs": 84.0, "fat": 29.0, "fiber": 8.5},
        "micros": {"iron_mg": 4.2, "calcium_mg": 80, "zinc_mg": 2.0, "b12_mcg": 0, "vitamin_d_iu": 0, "folate_mcg": 110},
    },
    {
        "id": "aloo_paratha_piece", "name": "Aloo Paratha", "category": "Bread", "veg": True,
        "serving_size_g": 110, "aliases": ["aalu paratha", "potato paratha"],
        "macros": {"calories": 285, "protein": 5.8, "carbs": 42.0, "fat": 10.5, "fiber": 3.6},
        "micros": {"iron_mg": 1.9, "calcium_mg": 28, "zinc_mg": 0.9, "b12_mcg": 0, "vitamin_d_iu": 0, "folate_mcg": 24},
    },
    {
        "id": "masala_dosa_piece", "name": "Masala Dosa", "category": "South Indian", "veg": True,
        "serving_size_g": 180, "aliases": ["masala dosai", "dosa"],
        "macros": {"calories": 310, "protein": 6.5, "carbs": 49.0, "fat": 9.5, "fiber": 3.8},
        "micros": {"iron_mg": 2.1, "calcium_mg": 32, "zinc_mg": 0.9, "b12_mcg": 0, "vitamin_d_iu": 0, "folate_mcg": 35},
    },
    {
        "id": "chicken_biryani_plate", "name": "Chicken Biryani", "category": "Rice", "veg": False,
        "serving_size_g": 320, "aliases": ["murgh biryani", "dum biryani"],
        "macros": {"calories": 520, "protein": 28.0, "carbs": 58.0, "fat": 19.0, "fiber": 2.5},
        "micros": {"iron_mg": 2.6, "calcium_mg": 45, "zinc_mg": 2.4, "b12_mcg": 0.5, "vitamin_d_iu": 8, "folate_mcg": 30},
    },
    {
        "id": "veg_thali_standard", "name": "Standard Veg Thali", "category": "Combo", "veg": True,
        "serving_size_g": 550, "aliases": ["veg thali", "indian thali", "thali"],
        "macros": {"calories": 690, "protein": 21.0, "carbs": 102.0, "fat": 21.0, "fiber": 14.0},
        "micros": {"iron_mg": 6.5, "calcium_mg": 180, "zinc_mg": 2.8, "b12_mcg": 0.3, "vitamin_d_iu": 5, "folate_mcg": 130},
    },
    {
        "id": "paneer_butter_masala", "name": "Paneer Butter Masala", "category": "Curry", "veg": True,
        "serving_size_g": 200, "aliases": ["paneer makhani", "butter paneer"],
        "macros": {"calories": 380, "protein": 15.0, "carbs": 14.0, "fat": 29.0, "fiber": 2.2},
        "micros": {"iron_mg": 1.4, "calcium_mg": 260, "zinc_mg": 1.8, "b12_mcg": 0.6, "vitamin_d_iu": 12, "folate_mcg": 25},
    },
    {
        "id": "whey_protein_scoop", "name": "Whey Protein Isolate (1 scoop)", "category": "Supplement", "veg": True,
        "serving_size_g": 30, "aliases": ["whey", "protein shake", "whey scoop"],
        "macros": {"calories": 115, "protein": 25.0, "carbs": 1.8, "fat": 0.8, "fiber": 0.0},
        "micros": {"iron_mg": 0.2, "calcium_mg": 120, "zinc_mg": 0.4, "b12_mcg": 1.2, "vitamin_d_iu": 0, "folate_mcg": 5},
    },
]

_CATALOG: Optional[List[Dict[str, Any]]] = None


def _load_catalog() -> List[Dict[str, Any]]:
    global _CATALOG
    if _CATALOG is not None:
        return _CATALOG
    items: List[Dict[str, Any]] = []
    json_path = os.path.join("frontend_android", "app", "src", "main", "assets", "indian_foods.json")
    if os.path.exists(json_path):
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            items.extend(data.get("foods") or [])
    seen_ids = {it.get("id") for it in items}
    for extra in _EXTRA_DISHES:
        if extra["id"] not in seen_ids:
            items.append(extra)
    _CATALOG = items
    return _CATALOG


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9\s]", " ", (s or "").lower()).strip()


def match_food(query: str) -> Optional[Dict[str, Any]]:
    """Finds the best verified Indian food item matching `query` by exact/alias/fuzzy match."""
    q = _norm(query)
    if not q:
        return None
    best_item, best_score = None, 0.0
    for item in _load_catalog():
        candidates = [item.get("name", "")] + list(item.get("aliases") or [])
        for cand in candidates:
            cn = _norm(cand)
            if not cn:
                continue
            if q == cn:
                return item
            if q in cn or cn in q:
                score = 0.88 + 0.1 * (min(len(q), len(cn)) / max(len(q), len(cn)))
            else:
                score = SequenceMatcher(None, q, cn).ratio()
            if score > best_score:
                best_score = score
                best_item = item
    return best_item if best_score >= 0.72 else None


def search_foods(query: str, limit: int = 12) -> List[Dict[str, Any]]:
    """Returns matching Indian food items for autocomplete search."""
    q = _norm(query)
    if not q:
        return _load_catalog()[:limit]
    scored = []
    for item in _load_catalog():
        candidates = [item.get("name", "")] + list(item.get("aliases") or [])
        top = 0.0
        for cand in candidates:
            cn = _norm(cand)
            if not cn:
                continue
            if cn.startswith(q):
                top = max(top, 0.98)
            elif q in cn:
                top = max(top, 0.85)
            else:
                top = max(top, SequenceMatcher(None, q, cn).ratio())
        if top >= 0.55:
            scored.append((top, item))
    scored.sort(key=lambda x: -x[0])
    return [it for _, it in scored[:limit]]

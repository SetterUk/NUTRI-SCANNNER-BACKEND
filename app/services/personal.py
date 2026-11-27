"""
Deterministic per-user safety checks (allergies and diet). These never depend on the LLM:
a missed allergen is the worst mistake this app can make.
"""
import re
from typing import Optional

from app.services.scoring import ALLERGEN_LABELS, user_allergen_categories

_MEAT_FISH = re.compile(
    r"\b(?:meat|chicken|mutton|beef|pork|lamb|fish|prawn|shrimp|crab|gelatine?|lard|anchovy|tuna|"
    r"salmon|sardine|bacon|ham|sausage)s?\b"
)
_EGG = re.compile(r"\b(?:egg|eggs|albumin)\b")
_DAIRY = re.compile(r"\b(?:milk|ghee|butter|paneer|cheese|cream|curd|yogurt|whey|casein|khoa|khoya|lactose)s?\b")
_JAIN_EXCLUDED = re.compile(r"\b(?:onion|garlic|potato|carrot|beetroot|radish)(?:s|es)?\b")
_PLANT_MILK = re.compile(r"\b(?:coconut|almond|soy|soya|oat|rice|cashew|peanut|cocoa|nut|shea)\s+(?:milk|butter|cream)s?\b")
_ADDED_SUGAR = re.compile(r"\b(?:sugar|sucrose|glucose|fructose|corn syrup|high fructose|invert syrup|maltose|dextrose|jaggery|honey|molasses|maltodextrin)\b")


def _diet(profile_ctx: dict) -> str:
    return (profile_ctx.get("dietary_preferences") or "").strip().lower()


def _num(nutrients: dict, *keys: str) -> Optional[float]:
    for k in keys:
        v = nutrients.get(k)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return None


def _user_conditions(profile_ctx: dict) -> set:
    """Normalize explicit health_tags plus conditions mentioned in uploaded medical_reports."""
    conds = {str(t).strip().lower() for t in (profile_ctx.get("health_tags") or []) if t}
    blob = " ".join([
        " ".join(conds),
        str(profile_ctx.get("health_goals") or ""),
        str(profile_ctx.get("medical_reports") or ""),
    ]).lower()
    if re.search(r"diabet|prediabet|hba1c|blood sugar|hyperglyc|insulin", blob):
        conds.add("diabetes")
    if re.search(r"hypertension|high bp|high blood pressure|bp patient", blob):
        conds.add("hypertension")
    if re.search(r"cholesterol|hyperlipid|dyslipid|triglyceride|ldl|heart disease|cardiac", blob):
        conds.add("high_cholesterol")
    if re.search(r"kidney|renal|ckd|creatinine", blob):
        conds.add("kidney")
    return conds


def personal_alerts(allergens: list, diet_tags: Optional[list], ingredients_text: Optional[str],
                    profile_ctx: Optional[dict], nutrients: Optional[dict] = None) -> list:
    """Plain-language reasons this product is unsuitable for this user. Empty list = no conflict."""
    if not profile_ctx:
        return []
    alerts = []
    text = (ingredients_text or "").lower()
    diet_tags = [t.lower() for t in (diet_tags or [])]

    user_cats = user_allergen_categories(profile_ctx.get("allergies"))
    diet = _diet(profile_ctx)
    if "gluten" in diet:
        user_cats.add("gluten")
    for cat in sorted(user_cats & set(allergens or [])):
        alerts.append(f"Contains {ALLERGEN_LABELS.get(cat, cat)}, which is in your allergies")

    non_veg = "en:non-vegetarian" in diet_tags or bool(_MEAT_FISH.search(text))
    has_egg = "egg" in (allergens or []) or bool(_EGG.search(text))
    if diet in ("vegetarian", "jain", "vegan", "eggitarian", "eggetarian") and non_veg:
        alerts.append("Not vegetarian")
    elif diet in ("vegetarian", "jain", "vegan") and has_egg:
        alerts.append("Contains egg")
    if diet == "vegan" and not non_veg:
        if "en:non-vegan" in diet_tags or _DAIRY.search(_PLANT_MILK.sub(" ", text)) or "honey" in text:
            alerts.append("Not vegan")
    if diet == "jain":
        m = _JAIN_EXCLUDED.search(text)
        if m:
            alerts.append(f"Contains {m.group(0)}, which a Jain diet excludes")

    # Health-condition & medical-report checks (run when product nutrients are passed, e.g. /personal)
    if nutrients:
        conds = _user_conditions(profile_ctx)
        sugars = _num(nutrients, "sugars_100g", "sugar_100g")
        carbs = _num(nutrients, "carbohydrates_100g", "carbs_100g")
        fiber = _num(nutrients, "fiber_100g", "fibers_100g")
        sodium_g = _num(nutrients, "sodium_100g")
        salt_g = _num(nutrients, "salt_100g")
        sodium_mg = (sodium_g * 1000.0) if sodium_g is not None else ((salt_g * 400.0) if salt_g is not None else None)
        sat_fat = _num(nutrients, "saturated-fat_100g", "saturated_fat_100g")
        trans_fat = _num(nutrients, "trans-fat_100g", "trans_fat_100g")
        protein = _num(nutrients, "proteins_100g", "protein_100g")

        if "diabetes" in conds or "prediabetes" in conds:
            if sugars is not None and sugars >= 10.0:
                alerts.append(f"High sugar ({sugars:.1f}g/100g) — unsuitable for diabetes / blood sugar control")
            elif sugars is not None and sugars >= 5.0 and _ADDED_SUGAR.search(text):
                alerts.append(f"Contains added sugar ({sugars:.1f}g/100g) — limit or avoid for diabetes")
            elif carbs is not None and carbs >= 60.0 and (fiber is None or fiber < 3.0):
                alerts.append(f"High refined carbs ({carbs:.0f}g/100g, low fiber) — can spike blood sugar")

        if "hypertension" in conds or "high_bp" in conds:
            if sodium_mg is not None and sodium_mg >= 400.0:
                alerts.append(f"High sodium ({sodium_mg:.0f}mg/100g) — not recommended for high blood pressure")

        if "high_cholesterol" in conds or "cholesterol" in conds or "heart_disease" in conds:
            if (sat_fat is not None and sat_fat >= 5.0) or (trans_fat is not None and trans_fat >= 0.5):
                alerts.append("High saturated or trans fat — unsuitable for cholesterol / heart health")

        if "kidney" in conds or "ckd" in conds or "renal" in conds:
            if (sodium_mg is not None and sodium_mg >= 400.0) or (protein is not None and protein >= 20.0):
                alerts.append("High sodium or protein content — check with your doctor for kidney health")

    return alerts


def apply_personal_alerts(analysis: dict, alerts: list, override_verdict: bool = True) -> dict:
    """Attaches this user's allergy/diet conflicts. With override_verdict (the "Is this good for
    me?" answer) the verdict becomes AVOID; without it (the general review from /scan) the
    product's own verdict stays and the alerts are shown beside it. The score is always kept:
    it describes the product, and the alert says why this user should skip it anyway."""
    out = dict(analysis)
    out["personal_alerts"] = alerts
    out["personal_checked"] = True
    if alerts and override_verdict:
        out["verdict"] = "AVOID"
        out["is_good_for_health"] = False
        out["safe_consumption_frequency"] = "Not suitable for you"
    return out

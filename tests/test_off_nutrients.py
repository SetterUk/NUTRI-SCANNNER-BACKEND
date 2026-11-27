"""OFF schema 1003 nutrients, the no-nutrients scan path, and refresh fingerprinting."""
from datetime import datetime

import asyncio

import httpx
import pytest

from app.api import routes
from app.api.deps import get_current_user_optional
from app.core.database import get_session
from app.main import app
from app.models.products import Product
from app.models.users import User, UserProfile
from app.services.openfoodfacts import (
    MISSING_NUTRITION_MESSAGE, extract_nutrients, has_real_nutrients, sanitize_nutrients,
)
from etl.pregenerate_groq import apply_deterministic_analysis


def _entry(value, unit="g", source="packaging"):
    return {"source": source, "source_per": "100g", "unit": unit, "value": value}


# Shape copied from the live OFF v3.5 response for Maggi (8901058017687), trimmed.
NEW_SCHEMA = {
    "nutrition": {
        "aggregated_set": {
            "per": "100g", "preparation": "as_sold",
            "nutrients": {
                "energy-kcal": _entry(384, "kcal"),
                "energy": _entry(1611.7, "kJ"),
                "sugars": _entry(1.8),
                "salt": _entry(2.5),
                "saturated-fat": _entry(8.2),
                "iron": _entry(6.9, "mg"),
                "nova-group": _entry(4, ""),
                "fruits-vegetables-nuts": _entry(1.48, "%", source="estimate"),
                "added-sugars": _entry(0.2, source="estimate"),
            },
        },
        "input_sets": [],
    }
}


def test_new_schema_is_flattened_to_classic_keys():
    n = extract_nutrients(NEW_SCHEMA)
    assert n["energy-kcal_100g"] == 384
    assert n["sugars_100g"] == 1.8 and n["salt_100g"] == 2.5
    assert n["iron_100g"] == pytest.approx(0.0069)  # mg -> g, like the old layout
    assert n["fruits-vegetables-nuts-estimate-from-ingredients_100g"] == 1.48
    assert "added-sugars_100g" not in n  # estimates are not label facts


def test_legacy_nutriments_pass_through():
    legacy = {"nutriments": {"sugars_100g": 10, "energy-kcal_100g": 200}}
    assert extract_nutrients(legacy) == legacy["nutriments"]


def test_legacy_with_only_nova_falls_back_to_new_schema():
    raw = {"nutriments": {"nova-group": 4, "nova-group_100g": 4}, **NEW_SCHEMA}
    assert extract_nutrients(raw)["sugars_100g"] == 1.8


def test_prepared_only_aggregate_uses_as_sold_input_set():
    raw = {"nutrition": {
        "aggregated_set": {"per": "100g", "preparation": "prepared", "nutrients": {"sugars": _entry(5)}},
        "input_sets": [{"per": "100g", "preparation": "as_sold", "nutrients": {"sugars": _entry(70)}}],
    }}
    assert extract_nutrients(raw)["sugars_100g"] == 70


def test_estimates_alone_are_not_nutrition_facts():
    raw = {"nutrition": {"aggregated_set": {"per": "100g", "nutrients": {
        "fruits-vegetables-nuts": _entry(10, "%", source="estimate")}}}}
    assert not has_real_nutrients(extract_nutrients(raw))


def test_v2_estimate_keys_alone_are_not_label_facts():
    # Real v2 payload for "Cluster Beans" (0000101481737): only ingredient-based estimates.
    v2 = {"nutriments": {"added-sugars_100g": 0, "fruits-vegetables-nuts-estimate-from-ingredients_100g": 100}}
    assert not has_real_nutrients(sanitize_nutrients(extract_nutrients(v2)))


def test_sanitize_drops_impossible_values_and_empties_nova_only():
    cleaned = sanitize_nutrients({"energy-kcal_100g": 31000, "sugars_100g": 12})
    assert "energy-kcal_100g" not in cleaned and cleaned["sugars_100g"] == 12
    assert sanitize_nutrients({"nova-group_100g": 4}) == {}


def _product(**kw):
    base = dict(barcode="8901234567890", name="Peanut Chikki", source="OFF", ingredients=["Peanuts", "Jaggery"],
                ingredients_text="Peanuts (60%), jaggery", nutrients={}, analysis_version=4,
                updated_at=datetime.utcnow(), alternatives=[], alternatives_version=99,
                alternatives_updated_at=datetime.utcnow(), summary="old guessed summary", health_score=None)
    base.update(kw)
    return Product(**base)


def test_deterministic_analysis_clears_score_without_nutrients():
    p = _product(health_score=81, verdict="GREAT")
    assert apply_deterministic_analysis(p) is False
    assert p.health_score is None and p.verdict is None
    assert p.summary == MISSING_NUTRITION_MESSAGE


def test_deterministic_analysis_scores_with_nutrients():
    p = _product(nutrients={"energy-kcal_100g": 500, "sugars_100g": 40, "salt_100g": 0.1,
                            "saturated-fat_100g": 6, "fat_100g": 25, "proteins_100g": 14})
    assert apply_deterministic_analysis(p) is True
    assert p.health_score is not None and p.verdict


class _Result:
    def __init__(self, obj):
        self._obj = obj

    def scalars(self):
        return self

    def first(self):
        return self._obj


class _FakeSession:
    """Answers the two lookups /api/scan makes (product, then profile)."""

    def __init__(self, product, profile):
        self.product, self.profile = product, profile

    async def execute(self, stmt):
        entity = stmt.column_descriptions[0]["entity"]
        return _Result(self.product if entity is Product else self.profile)

    def add(self, obj):
        pass

    async def commit(self):
        pass

    async def refresh(self, obj):
        pass


@pytest.fixture
def scan_client(monkeypatch):
    product = _product()
    profile = UserProfile(user_id=1, allergies=["Peanuts"], health_tags=[])
    session = _FakeSession(product, profile)

    async def _no_llm(*a, **k):
        raise AssertionError("the LLM must not run for a product without nutrition facts")

    monkeypatch.setattr(routes, "_run_analysis", _no_llm)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_current_user_optional] = lambda: User(id=1, email="t@example.com")
    yield product
    app.dependency_overrides.clear()


def test_scan_without_nutrients_skips_llm_but_keeps_allergy_alert(scan_client):
    product = scan_client

    async def _post():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(f"/api/scan/{product.barcode}")

    r = asyncio.run(_post())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["health_score"] is None
    assert body["summary"] == MISSING_NUTRITION_MESSAGE
    assert body["personal_alerts"], "peanut allergy must still be flagged"
    assert body["personal_checked"] is True
    assert body["verdict"] is None  # general review only; the personal verdict is /personal
    assert product.health_score is None  # nothing guessed was written back


def test_fingerprint_ignores_unrelated_nutrient_keys():
    a = _product(nutrients={"sugars_100g": 10.0, "sugars_unit": "g"})
    b = _product(nutrients={"sugars_100g": 10.001, "sugars_serving": 3})
    c = _product(nutrients={"sugars_100g": 12.0})
    assert routes._label_fingerprint(a) == routes._label_fingerprint(b)
    assert routes._label_fingerprint(a) != routes._label_fingerprint(c)

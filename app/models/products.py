from typing import Optional, List, Dict, Any
from sqlmodel import SQLModel, Field, JSON
from datetime import datetime

class Product(SQLModel, table=True):
    barcode: str = Field(primary_key=True)

    name: str
    brand: Optional[str] = None
    image_url: Optional[str] = None

    ingredients: List[str] = Field(sa_type=JSON)
    ingredients_text: Optional[str] = None
    nutrients: Optional[Dict[str, Any]] = Field(default=None, sa_type=JSON)
    quantity: Optional[str] = None
    nova_group: Optional[int] = None
    nova_tags: Optional[List[str]] = Field(default=None, sa_type=JSON)
    nutri_score: Optional[str] = None
    # Comma-separated OFF category tags, broad → specific
    categories: Optional[str] = None
    food_groups: Optional[List[str]] = Field(default=None, sa_type=JSON)
    diet_tags: Optional[List[str]] = Field(default=None, sa_type=JSON)

    # Generic (profile-free) AI analysis. Personalized results live in PersonalizedAnalysis;
    # they must never be cached here, or one user's verdict is shown to everyone.
    verdict: Optional[str] = None
    is_good_for_health: Optional[bool] = None
    health_reason: Optional[str] = None
    health_scale: Optional[float] = None
    safe_consumption_frequency: Optional[str] = None
    health_score: Optional[int] = None
    summary: Optional[str] = None
    ingredients_analysis: List[Dict[str, Any]] = Field(default=[], sa_type=JSON)
    nutrition_analysis: Dict[str, Any] = Field(default={}, sa_type=JSON)
    score_breakdown: Optional[Dict[str, Any]] = Field(default=None, sa_type=JSON)

    # Bumped when the cached generic analysis format/meaning changes; rows with an older
    # version are re-fetched from OFF and re-analysed. v2 = first version guaranteed to be
    # profile-free. v3 = full category list, five-band verdicts, score breakdown.
    analysis_version: int = Field(default=0)

    # Healthier products from the same category (see services/alternatives.py), unfiltered;
    # allergy/diet filtering happens per request.
    alternatives: Optional[List[Dict[str, Any]]] = Field(default=None, sa_type=JSON)
    alternatives_version: int = Field(default=0)
    alternatives_updated_at: Optional[datetime] = None

    # Metadata
    source: str = Field(default="OFF") # "OFF" or "MANUAL"
    scan_count: int = Field(default=1)
    
    countries: Optional[str] = None
    allergens: Optional[str] = None
    additives_tags: Optional[List[str]] = Field(default=None, sa_type=JSON)
    serving_size: Optional[str] = None
    ecoscore_grade: Optional[str] = None
    nutrient_levels: Optional[Dict[str, Any]] = Field(default=None, sa_type=JSON)
    packaging: Optional[str] = None

    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)

class PersonalizedAnalysis(SQLModel, table=True):
    """AI verdict for one user + product, valid only while the user's profile is unchanged."""
    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    barcode: str = Field(foreign_key="product.barcode", index=True)
    profile_hash: str
    payload: Dict[str, Any] = Field(default={}, sa_type=JSON)
    created_at: datetime = Field(default_factory=datetime.utcnow)

class UserAddedProduct(SQLModel, table=True):
    """
    Table for tracking products that were not found in Open Food Facts.
    All fields are optional as per requirements.
    """
    id: Optional[int] = Field(default=None, primary_key=True)
    name: Optional[str] = None
    quantity: Optional[str] = None
    barcode: Optional[str] = None
    created_at: datetime = Field(default_factory=datetime.utcnow)


class ProductContribution(SQLModel, table=True):
    """Audit & moderation queue for user-submitted edits and OCR extractions."""
    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    barcode: str = Field(index=True)
    source: str = Field(default="MANUAL")  # "MANUAL" | "OCR"
    payload: Dict[str, Any] = Field(default={}, sa_type=JSON)
    status: str = Field(default="pending")  # "pending" | "applied"
    created_at: datetime = Field(default_factory=datetime.utcnow)


class FoodCache(SQLModel, table=True):
    """Cached per-100g macros for universal foods outside the static Indian catalog, so repeat logs never vary."""
    normalized_name: str = Field(primary_key=True)
    display_name: str
    default_serving_g: float = Field(default=100.0)
    kcal_100g: float = Field(default=0.0)
    protein_100g: float = Field(default=0.0)
    carbs_100g: float = Field(default=0.0)
    fat_100g: float = Field(default=0.0)
    fiber_100g: float = Field(default=0.0)
    created_at: datetime = Field(default_factory=datetime.utcnow)

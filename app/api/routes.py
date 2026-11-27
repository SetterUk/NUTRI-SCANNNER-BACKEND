from typing import Optional
from fastapi import APIRouter, HTTPException, Depends
from sqlmodel import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_session
from app.models.products import Product, UserAddedProduct, PersonalizedAnalysis, ProductContribution, FoodCache
from app.services.openfoodfacts import (
    MISSING_NUTRITION_MESSAGE, OFFUnavailable, get_product_from_api, has_real_nutrients,
)
from app.services.alternatives import ALTERNATIVES_VERSION, find_alternatives, filter_for_user
from app.services.personal import personal_alerts, apply_personal_alerts
from app.services.scoring import compute_health_score, extract_allergens
from app.models.schemas import ProductResponse, ReportMissingRequest, ManualProductRequest, UserRegister, UserLogin, ContributeProductRequest
from app.api.deps import create_access_token, get_current_user, get_password_hash, verify_password, get_current_user_optional
from app.models.users import User, UserProfile, UserScan
from google.oauth2 import id_token
from google.auth.transport import requests as google_requests
from app.core.config import settings
from pydantic import BaseModel
from sqlalchemy.orm import selectinload
from typing import List

# --- 1. IMPORT THE LANGGRAPH WORKFLOW ---
from app.agents.workflow import nutrition_app_workflow
import asyncio
import logging
import base64
import hashlib
import json
import os
import time
from datetime import datetime, timedelta
from fastapi import Request
from app.core.limiter import limiter

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

router = APIRouter()

@router.get("/ping")
async def ping():
    return {"ping": "pong"}

class TokenData(BaseModel):
    id_token: str

@router.post("/auth/register")
@limiter.limit("5/minute")
async def register_user(request: Request, data: UserRegister, session: AsyncSession = Depends(get_session)):
    """Email/Password Registration"""
    # 1. Check if email exists
    statement = select(User).where(User.email == data.email)
    result = await session.execute(statement)
    if result.scalars().first():
        raise HTTPException(status_code=400, detail="Email already registered")

    # 2. Create User
    new_user = User(
        email=data.email,
        hashed_password=get_password_hash(data.password),
        full_name=data.full_name
    )
    session.add(new_user)
    await session.flush()

    # 3. Create Profile
    profile = UserProfile(user_id=new_user.id)
    session.add(profile)
    await session.commit()
    await session.refresh(new_user)

    # 4. Generate Token
    access_token = create_access_token(data={"sub": str(new_user.id)})
    return {"access_token": access_token, "token_type": "bearer", "user_id": new_user.id}

@router.post("/auth/login")
@limiter.limit("5/minute")
async def login_user(request: Request, data: UserLogin, session: AsyncSession = Depends(get_session)):
    """Email/Password Login"""
    statement = select(User).where(User.email == data.email)
    result = await session.execute(statement)
    user = result.scalars().first()

    if not user or not user.hashed_password:
        raise HTTPException(status_code=401, detail="Invalid email or password")
    
    if not verify_password(data.password, user.hashed_password):
        raise HTTPException(status_code=401, detail="Invalid email or password")

    access_token = create_access_token(data={"sub": str(user.id)})
    return {"access_token": access_token, "token_type": "bearer", "user_id": user.id}

@router.post("/auth/google")
async def google_auth(data: TokenData, session: AsyncSession = Depends(get_session)):
    """Verifies Google ID Token and returns custom JWT."""
    try:
        # 1. Verify Google Token
        id_info = id_token.verify_oauth2_token(
            data.id_token, 
            google_requests.Request(),
            audience=settings.GOOGLE_CLIENT_ID
        )

        google_id = id_info['sub']
        email = id_info['email']
        name = id_info.get('name', "User")

        # 2. Check if user exists
        statement = select(User).where(User.google_id == google_id)
        result = await session.execute(statement)
        user = result.scalars().first()

        if not user:
            # Create new user
            user = User(
                google_id=google_id,
                email=email,
                full_name=name
            )
            session.add(user)
            await session.flush() # Get user.id

            # Create default profile
            profile = UserProfile(user_id=user.id)
            session.add(profile)
            await session.commit()
            await session.refresh(user)
        
        # 3. Create backend JWT
        access_token = create_access_token(data={"sub": str(user.id)})

        return {
            "access_token": access_token,
            "token_type": "bearer",
            "user": {
                "id": user.id,
                "email": user.email,
                "full_name": user.full_name
            }
        }
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Invalid Google token: {str(e)}")

@router.post("/scan/{barcode}", response_model=ProductResponse)
@limiter.limit("20/minute")
async def scan_product(
    barcode: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: Optional[User] = Depends(get_current_user_optional)
):
    # Fetch user profile for personalization if user is authenticated
    profile = None
    if current_user:
        profile_stmt = select(UserProfile).where(UserProfile.user_id == current_user.id)
        profile_result = await session.execute(profile_stmt)
        profile = profile_result.scalars().first()

    # 1. CHECK CACHE FOR BASE PRODUCT DATA
    logger.info(f"Querying DB for barcode {barcode}")
    statement = select(Product).where(Product.barcode == barcode)
    result = await session.execute(statement)
    product = result.scalars().first()
    logger.info(f"DB query finished for barcode {barcode}")

    if not product:
        # 2. FETCH EXTERNAL DATA IF NOT IN CACHE
        logger.info(f"Fetching from OFF API for {barcode}")
        try:
            raw_data = await get_product_from_api(barcode)
        except OFFUnavailable:
            raise HTTPException(status_code=503, detail="The product database is busy. Please try again in a moment.")
        logger.info(f"OFF API response received for {barcode}")
        if not raw_data:
            raise HTTPException(status_code=404, detail="Product not found in global database.")

        product = Product(barcode=barcode, name=raw_data.get("name") or "Unknown", source="OFF", ingredients=[])
        _apply_off_data(product, raw_data)
        session.add(product)
    else:
        product.scan_count += 1
        # Refresh OFF rows if stale (>30 days) or analysed before current version so OFF corrections arrive.
        is_stale_off = (
            product.updated_at is None
            or datetime.utcnow() - product.updated_at > timedelta(days=30)
        )
        if product.source == "OFF" and ((product.analysis_version or 0) < GENERIC_ANALYSIS_VERSION or is_stale_off):
            before = _label_fingerprint(product)
            try:
                raw_data = await get_product_from_api(barcode, retries=0)
            except OFFUnavailable:
                raw_data = None
            if raw_data:
                _apply_off_data(product, raw_data)
                # Re-analyse only when OFF actually changed the label data; otherwise the 30-day
                # check would regenerate every product's prose with Groq once a month.
                if is_stale_off and _label_fingerprint(product) != before:
                    product.analysis_version = 0
            elif is_stale_off:
                # OFF down or product removed: try again in a day, not on every scan.
                product.updated_at = datetime.utcnow() - timedelta(days=29)
        session.add(product)

    # 3. ANALYSIS: /api/scan/{barcode} serves the cached generic (profile-free) analysis so all
    #    pre-imported products respond immediately with zero LLM wait. Groq only runs here when a
    #    brand-new product arrives. Personalized LLM insights are generated on-demand via
    #    POST /api/scan/{barcode}/personal when the user taps "Is this good for me?".
    profile_ctx = _profile_context(profile)

    agent_output = None
    has_nutrients = has_real_nutrients(product.nutrients)
    if not has_nutrients:
        # No label facts: never score or call the LLM; ask for a back-label photo instead.
        # (Running the analysis here used to write a guessed score back to the row.)
        logger.info(f"No nutrition facts for barcode {barcode}; skipping analysis")
        agent_output = _missing_nutrition_output(product)
    elif product.health_score is not None and (product.analysis_version or 0) >= GENERIC_ANALYSIS_VERSION:
        logger.info(f"Serving cached generic analysis for barcode {barcode}")
        agent_output = {k: getattr(product, k) for k in ANALYSIS_FIELDS}

    # Run the LLM analysis (only for new/uncached products) and alternatives concurrently.
    analysis_coro = _run_analysis(product, {}) if agent_output is None else None
    alternatives_coro = _refresh_alternatives(product, session) if _alternatives_stale(product) else None

    async def _safe_alternatives():
        if alternatives_coro is None:
            return None
        try:
            return await asyncio.wait_for(alternatives_coro, timeout=3.5)
        except (asyncio.TimeoutError, Exception) as e:
            logger.warning(f"Alternatives lookup timed out or failed for {product.barcode}: {e}")
            return None

    results = await asyncio.gather(*(c for c in (analysis_coro, _safe_alternatives()) if c is not None))
    if analysis_coro is not None:
        agent_output = results[0]
    if alternatives_coro is not None:
        alts = results[-1]
        if alts is not None:
            product.alternatives = alts
            product.alternatives_version = ALTERNATIVES_VERSION
            product.alternatives_updated_at = datetime.utcnow()

    if analysis_coro is not None:
        if agent_output is not None:
            for k in ANALYSIS_FIELDS:
                setattr(product, k, agent_output.get(k))
            product.analysis_version = GENERIC_ANALYSIS_VERSION
        else:
            agent_output = {
                "verdict": None,
                "health_score": None,
                "summary": "We couldn't analyse this product right now. Please try again in a moment.",
                "ingredients_analysis": [],
            }

    await session.commit()
    await session.refresh(product)

    # 4. LOG THE SCAN FOR THE USER
    if current_user:
        session.add(UserScan(user_id=current_user.id, barcode=barcode))
        await session.commit()

    # Build response: Product Data + Generic Analysis + instant deterministic per-user safety checks
    response_data = product.model_dump()
    response_data.update(agent_output)
    response_data["alternatives"] = filter_for_user(product.alternatives, profile_ctx)
    # Allergy/diet checks read ingredients and allergen tags, not the score, so they run even
    # when nutrition facts (and therefore the score) are missing.
    # General review: the product's own verdict for everyone. This user's allergy/diet conflicts
    # ride along as a warning banner; the personal verdict comes from /scan/{barcode}/personal.
    if current_user:
        allergens = extract_allergens(product.ingredients_text or "", product.allergens)
        alerts = personal_alerts(allergens, product.diet_tags, product.ingredients_text, profile_ctx)
        response_data = apply_personal_alerts(response_data, alerts, override_verdict=False)
    return response_data


@router.get("/products/search", response_model=List[ProductResponse])
async def search_products_by_name(
    q: str,
    limit: int = 20,
    session: AsyncSession = Depends(get_session),
):
    """Fast trigram-indexed product name & brand search across the local Indian food catalog."""
    term = (q or "").strip()
    if len(term) < 2:
        return []
    safe_limit = max(1, min(limit, 50))
    stmt = (
        select(Product)
        .where((Product.name.ilike(f"%{term}%")) | (Product.brand.ilike(f"%{term}%")))
        .order_by(Product.scan_count.desc(), Product.health_score.desc().nulls_last())
        .limit(safe_limit)
    )
    products = (await session.execute(stmt)).scalars().all()
    out = []
    for p in products:
        row = p.model_dump()
        row["alternatives"] = []
        out.append(row)
    return out


@router.post("/scan/{barcode}/personal", response_model=ProductResponse)
@limiter.limit("20/minute")
async def scan_product_personal(
    barcode: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """On-demand personalized LLM insight ("Ask AI — Is This Good For Me?")."""
    product = (await session.execute(select(Product).where(Product.barcode == barcode))).scalars().first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found. Please scan the barcode first.")

    profile = (
        await session.execute(select(UserProfile).where(UserProfile.user_id == current_user.id))
    ).scalars().first()
    profile_ctx = _profile_context(profile)

    if not has_real_nutrients(product.nutrients):
        # Without label facts the LLM could only guess; allergy/diet alerts still apply below.
        agent_output = _missing_nutrition_output(product)
    elif not any(v for v in profile_ctx.values()):
        # No profile set: return generic analysis + alerts without an extra LLM call.
        agent_output = {k: getattr(product, k) for k in ANALYSIS_FIELDS}
    else:
        profile_hash = hashlib.sha256(
            # The product's label data is part of the key: an edited label must not keep serving
            # a personal verdict that was written for the old one.
            json.dumps({"analysis_version": GENERIC_ANALYSIS_VERSION, "label": _label_fingerprint(product),
                        **profile_ctx}, sort_keys=True, default=str).encode()
        ).hexdigest()
        cached_personal = (
            await session.execute(
                select(PersonalizedAnalysis).where(
                    PersonalizedAnalysis.user_id == current_user.id,
                    PersonalizedAnalysis.barcode == barcode,
                )
            )
        ).scalars().first()

        if cached_personal and cached_personal.profile_hash == profile_hash:
            logger.info(f"Serving cached personalized analysis for user {current_user.id}, barcode {barcode}")
            agent_output = cached_personal.payload
        else:
            agent_output = await _run_analysis(product, profile_ctx)
            if agent_output is None:
                raise HTTPException(status_code=503, detail="Could not generate personalized insight right now.")
            if cached_personal:
                cached_personal.profile_hash = profile_hash
                cached_personal.payload = agent_output
                cached_personal.created_at = datetime.utcnow()
                session.add(cached_personal)
            else:
                session.add(
                    PersonalizedAnalysis(
                        user_id=current_user.id,
                        barcode=barcode,
                        profile_hash=profile_hash,
                        payload=agent_output,
                    )
                )
            await session.commit()

    response_data = product.model_dump()
    response_data.update(agent_output)
    response_data["alternatives"] = filter_for_user(product.alternatives, profile_ctx)
    # Allergy/diet checks read ingredients and allergen tags, not the score, so they run even
    # when nutrition facts (and therefore the score) are missing.
    allergens = extract_allergens(product.ingredients_text or "", product.allergens)
    alerts = personal_alerts(
        allergens, product.diet_tags, product.ingredients_text, profile_ctx, nutrients=product.nutrients
    )
    response_data = apply_personal_alerts(response_data, alerts)
    return response_data


def _label_fingerprint(product: Product) -> tuple:
    """The label data the score depends on: per-100 g values, ingredients and additives."""
    values = {}
    for k, v in (product.nutrients or {}).items():
        if k.endswith("_100g"):
            try:
                values[k] = round(float(v), 2)
            except (TypeError, ValueError):
                continue
    return (
        tuple(sorted(values.items())),
        (product.ingredients_text or "").strip().lower(),
        tuple(sorted(product.additives_tags or [])),
    )


def _missing_nutrition_output(product: Product) -> dict:
    """Analysis fields for a product with no label facts: no score, no verdict, ask for a photo."""
    out = {k: getattr(product, k) for k in ANALYSIS_FIELDS}
    out.update({
        "health_score": None, "verdict": None, "is_good_for_health": None,
        "health_scale": None, "safe_consumption_frequency": None,
        "health_reason": MISSING_NUTRITION_MESSAGE, "summary": MISSING_NUTRITION_MESSAGE,
    })
    return out


def _apply_off_data(product: Product, raw: dict) -> None:
    product.name = raw.get("name") or product.name or "Unknown"
    product.brand = raw.get("brand")
    product.image_url = raw.get("image_url") or product.image_url
    product.quantity = raw.get("quantity", "")
    product.ingredients_text = raw.get("ingredients_text", "")
    product.ingredients = raw.get("ingredients_tags") or ["Unknown Ingredients"]
    product.nutrients = raw.get("nutrients", {})
    product.nova_group = raw.get("nova_group")
    product.nova_tags = raw.get("nova_tags") or []
    product.nutri_score = raw.get("nutri_score")
    product.categories = raw.get("categories")
    product.food_groups = raw.get("food_groups") or []
    product.diet_tags = raw.get("diet_tags") or []
    product.countries = raw.get("countries")
    product.allergens = raw.get("allergens")
    product.additives_tags = raw.get("additives_tags") or []
    product.serving_size = raw.get("serving_size")
    product.ecoscore_grade = raw.get("ecoscore_grade")
    product.nutrient_levels = raw.get("nutrient_levels", {})
    product.packaging = raw.get("packaging")
    product.updated_at = datetime.utcnow()


def _alternatives_stale(product: Product) -> bool:
    if product.source != "OFF" or not product.categories:
        return False
    if (product.alternatives_version or 0) < ALTERNATIVES_VERSION or product.alternatives is None:
        return True
    updated = product.alternatives_updated_at
    return updated is None or datetime.utcnow() - updated > timedelta(days=30)


async def _refresh_alternatives(product: Product, session: Optional[AsyncSession] = None) -> Optional[list]:
    """None means the search failed (keep what we had); [] means nothing better exists."""
    try:
        current = compute_health_score(
            nutrients=product.nutrients or {}, nova_group=product.nova_group,
            nutri_score=product.nutri_score, additives_tags=product.additives_tags or [],
            nutrient_levels=product.nutrient_levels or {}, ingredients=product.ingredients or [],
            ingredients_text=product.ingredients_text or "", categories=product.categories,
            serving_size=product.serving_size, product_name=product.name,
            food_groups=product.food_groups or [], off_allergens=product.allergens,
        )
        return await find_alternatives(product, current.health_score, session=session)
    except Exception as e:
        logger.warning(f"Alternatives lookup failed for {product.barcode}: {e}")
        return None


ANALYSIS_FIELDS = [
    "verdict", "is_good_for_health", "health_reason", "health_scale",
    "safe_consumption_frequency", "health_score", "summary",
    "ingredients_analysis", "nutrition_analysis", "score_breakdown",
]
GENERIC_ANALYSIS_VERSION = 4  # 4: potato crisps scored as snacks, not whole foods


def _profile_context(profile: Optional[UserProfile]) -> dict:
    if not profile:
        return {}
    return {
        "age": profile.age,
        "weight_kg": profile.weight_kg,
        "height": profile.height,
        "gender": profile.gender,
        "activity_level": profile.activity_level,
        "dietary_preferences": profile.dietary_preferences,
        "health_tags": profile.health_tags or [],
        "allergies": profile.allergies or [],
        "health_goals": profile.health_goals,
        "medical_reports": (profile.medical_reports or "").strip()[:1500] or None,
    }


async def _run_analysis(product: Product, profile_ctx: dict) -> Optional[dict]:
    """Runs the LangGraph workflow. Returns None on failure (never cache a failed analysis)."""
    initial_state = {
        "barcode": product.barcode,
        "product_name": product.name,
        "ingredients": product.ingredients,
        "ingredients_text": product.ingredients_text or "",
        "category_tag": product.categories or "",
        "food_groups": product.food_groups or [],
        "off_allergens": product.allergens,
        "is_food": True,
        "analysis_result": None,
        "final_response": {},
        # Scoring engine inputs
        "nova_group": product.nova_group,
        "nutri_score": product.nutri_score,
        "additives_tags": product.additives_tags or [],
        "nutrient_levels": product.nutrient_levels or {},
        "serving_size": product.serving_size,
        "nutrients": product.nutrients or {},
        "scoring_result": None,
        "user_profile": profile_ctx or None,
    }
    try:
        final_state = await nutrition_app_workflow.ainvoke(initial_state)
        output = final_state.get("final_response") or {}
        return {k: output.get(k) for k in ANALYSIS_FIELDS} | {
            k: v for k, v in output.items() if k not in ANALYSIS_FIELDS
        }
    except Exception as e:
        logger.error(f"Agent Workflow Failed for {product.barcode}: {e}", exc_info=True)
        return None


@router.get("/scan/history", response_model=List[ProductResponse])
async def get_scan_history(
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    """
    Get the user's scan history, ordered by most recent first.
    """
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    # Fetch the latest 50 distinct scans for the user
    # Note: A real app might group by barcode or distinct, but this is simple history
    statement = (
        select(Product, UserScan.scanned_at)
        .join(UserScan, UserScan.barcode == Product.barcode)
        .where(UserScan.user_id == current_user.id)
        .order_by(UserScan.scanned_at.desc())
        .limit(200)
    )
    result = await session.execute(statement)
    products = result.all()
    
    return await _history_rows(session, current_user.id, products, limit=50)

@router.post("/report-missing")
async def report_missing_product(
    data: ReportMissingRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    """
    Log a product that was not found in the external database.
    Saves ONLY to UserAddedProduct table.
    """
    new_log = UserAddedProduct(
        name=data.name,
        quantity=data.quantity,
        barcode=data.barcode
    )
    session.add(new_log)
    await session.commit()
    return {"status": "success", "message": "Product reported successfully"}

@router.patch("/scan/{barcode}/contribute")
@limiter.limit("10/minute")
async def contribute_to_product(
    barcode: str,
    request: Request,
    data: ContributeProductRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    """
    Logs user-submitted product edits into ProductContribution.
    Applies directly only to missing/unverified rows or rows with empty ingredients;
    verified OFF products are queued for moderation instead of being overwritten.
    """
    import re as _re
    if not _re.fullmatch(r"\d{8,14}", barcode.strip()):
        raise HTTPException(status_code=400, detail="Invalid barcode format (must be 8-14 digits).")

    statement = select(Product).where(Product.barcode == barcode)
    result = await session.execute(statement)
    product = result.scalars().first()

    ingredients_text = (data.ingredients_text or "").strip()[:4000]
    ingredients_list = [i.strip() for i in ingredients_text.split(",") if i.strip()]

    can_apply_directly = (
        product is None
        or product.source in ("MANUAL", "COMMUNITY_UNVERIFIED")
        or not (product.ingredients_text or "").strip()
    )

    contribution = ProductContribution(
        user_id=current_user.id,
        barcode=barcode,
        source="MANUAL",
        payload={"name": data.name, "ingredients_text": ingredients_text},
        status="applied" if can_apply_directly else "pending",
    )
    session.add(contribution)

    if not can_apply_directly:
        await session.commit()
        return {"status": "queued", "message": "Thank you! Your edit was queued for review."}

    if not product:
        product = Product(
            barcode=barcode,
            name=data.name,
            ingredients_text=ingredients_text,
            ingredients=ingredients_list,
            source="MANUAL",
        )
        session.add(product)
    else:
        if product.source != "OFF":
            product.name = data.name
            product.source = "COMMUNITY_UNVERIFIED"
        product.ingredients_text = ingredients_text
        product.ingredients = ingredients_list
        product.health_score = None
        product.verdict = None
        product.summary = None
        product.ingredients_analysis = []
        product.nutrition_analysis = {}
        product.analysis_version = 0
        
    # Handle Image Upload
    if data.image_base64 and len(data.image_base64) > 7_000_000:
        raise HTTPException(status_code=413, detail="Image too large (max ~5 MB).")
    if data.image_base64:
        try:
            # Create static/images directory if it doesn't exist
            image_dir = os.path.join("app", "static", "images")
            os.makedirs(image_dir, exist_ok=True)
            
            # Remove base64 header if present (e.g. data:image/jpeg;base64,...)
            img_data = data.image_base64
            if "," in img_data:
                img_data = img_data.split(",")[1]
            
            image_bytes = base64.b64decode(img_data)
            
            # Save file
            filename = f"{barcode}_{int(time.time())}.jpg"
            filepath = os.path.join(image_dir, filename)
            with open(filepath, "wb") as f:
                f.write(image_bytes)
                
            # Set URL
            product.image_url = f"/static/images/{filename}"
        except Exception as e:
            logger.error(f"Failed to process image upload for {barcode}: {e}")

    session.add(product)
    await session.commit()
    return {"status": "success", "message": "Product contributed successfully"}

@router.get("/history", response_model=List[ProductResponse])
async def get_user_history(
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    """
    Returns the list of products previously scanned by the user, ordered by most recent.
    """
    statement = (
        select(Product, UserScan.scanned_at)
        .join(UserScan, UserScan.barcode == Product.barcode)
        .where(UserScan.user_id == current_user.id)
        .order_by(UserScan.scanned_at.desc())
    )
    result = await session.execute(statement)
    products = result.all()
    
    return await _history_rows(session, current_user.id, products)


async def _history_rows(session: AsyncSession, user_id: int, product_scans, limit: Optional[int] = None) -> list:
    """Unique products, newest scan first, from (Product, scanned_at) rows.
    Populates with the user's personalized analysis or fallback computed score."""
    seen, unique_products = set(), []
    for p, scanned_at in product_scans:
        if p.barcode in seen:
            continue
        seen.add(p.barcode)
        unique_products.append((p, scanned_at))
        if limit and len(unique_products) >= limit:
            break

    if not unique_products:
        return []

    # Batch query personalized analysis for this user
    barcodes = [p.barcode for p, _ in unique_products]
    personal_stmt = select(PersonalizedAnalysis).where(
        PersonalizedAnalysis.user_id == user_id,
        PersonalizedAnalysis.barcode.in_(barcodes)
    )
    personal_res = await session.execute(personal_stmt)
    personal_by_barcode = {pa.barcode: pa.payload for pa in personal_res.scalars().all()}

    rows = []
    for p, scanned_at in unique_products:
        row = p.model_dump()
        row["alternatives"] = []
        row["scanned_at"] = scanned_at

        # 1. Overlay personalized analysis if it exists for this user
        if p.barcode in personal_by_barcode:
            payload = personal_by_barcode[p.barcode]
            for field in ANALYSIS_FIELDS:
                if field in payload and payload[field] is not None:
                    row[field] = payload[field]

        # 2. If health_score is still missing or 0, compute score deterministically
        if row.get("health_score") is None:
            try:
                computed = compute_health_score(
                    nutrients=p.nutrients or {}, nova_group=p.nova_group,
                    nutri_score=p.nutri_score, additives_tags=p.additives_tags or [],
                    nutrient_levels=p.nutrient_levels or {}, ingredients=p.ingredients or [],
                    ingredients_text=p.ingredients_text or "", categories=p.categories,
                    serving_size=p.serving_size, product_name=p.name,
                    food_groups=p.food_groups or [], off_allergens=p.allergens,
                )
                row["health_score"] = computed.health_score
                row["verdict"] = computed.verdict
                row["health_scale"] = computed.health_scale
                row["is_good_for_health"] = computed.is_good_for_health
                row["safe_consumption_frequency"] = computed.safe_consumption_frequency
                if not row.get("score_breakdown"):
                    row["score_breakdown"] = {
                        "concerns": computed.concerns,
                        "positives": computed.positives,
                        "category": computed.category_group,
                        "allergens": computed.allergens,
                        "data_confidence": computed.data_confidence,
                    }
            except Exception as e:
                logger.warning(f"Error computing fallback score for {p.barcode}: {e}")

        rows.append(row)

    return rows


@router.get("/profile")
async def get_profile(
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    """Get the current user's profile"""
    stmt = select(UserProfile).where(UserProfile.user_id == current_user.id)
    res = await session.execute(stmt)
    profile = res.scalars().first()

    if not profile:
        profile = UserProfile(user_id=current_user.id)
        session.add(profile)
        await session.commit()
        await session.refresh(profile)

    return profile

class ProfileUpdateRequest(BaseModel):
    preferred_name: Optional[str] = None
    dietary_preferences: Optional[str] = None
    health_goals: Optional[str] = None
    allergies: Optional[List[str]] = None
    health_tags: Optional[List[str]] = None
    age: Optional[int] = None
    height: Optional[float] = None
    weight_kg: Optional[float] = None
    gender: Optional[str] = None
    activity_level: Optional[str] = None
    medical_reports: Optional[str] = None

@router.put("/profile")
async def update_profile(
    data: ProfileUpdateRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    """Update User Profile Data (Allergies, Diets, etc.)"""
    stmt = select(UserProfile).where(UserProfile.user_id == current_user.id)
    res = await session.execute(stmt)
    profile = res.scalars().first()

    if not profile:
        profile = UserProfile(user_id=current_user.id)
        session.add(profile)

    if data.preferred_name is not None:
        profile.preferred_name = data.preferred_name.strip() or None
    if data.dietary_preferences is not None:
        profile.dietary_preferences = data.dietary_preferences.strip() or None
    if data.health_goals is not None:
        profile.health_goals = data.health_goals.strip() or None
    if data.allergies is not None:
        profile.allergies = data.allergies
    if data.health_tags is not None:
        profile.health_tags = data.health_tags
    if data.age is not None:
        profile.age = data.age
    if data.height is not None:
        profile.height = data.height
    if data.weight_kg is not None:
        profile.weight_kg = data.weight_kg
    if data.gender is not None:
        profile.gender = data.gender.strip() or None
    if data.activity_level is not None:
        profile.activity_level = data.activity_level.strip() or None
    if data.medical_reports is not None:
        profile.medical_reports = data.medical_reports.strip()[:20000] or None

    await session.commit()
    await session.refresh(profile)
    return {"status": "success", "message": "Profile updated successfully"}

class ChatMessage(BaseModel):
    role: str
    content: str

class ChatRequest(BaseModel):
    messages: List[ChatMessage]

async def _groq_chat_with_retry(messages: list, model: str = "openai/gpt-oss-120b", **kwargs):
    """Calls Groq while rotating past 429 rate-limited and 401 invalid keys."""
    from app.core.groq_manager import groq_manager
    attempts = max(3, len(groq_manager.keys))
    last_err = None
    for _ in range(attempts):
        client = groq_manager.get_best_client()
        try:
            return await client.chat.completions.create(model=model, messages=messages, **kwargs)
        except Exception as e:
            last_err = e
            err = str(e).lower()
            if "429" in err or "rate limit" in err:
                groq_manager.mark_rate_limited(client, retry_after_seconds=60.0)
            elif "401" in err or "invalid_api_key" in err or "invalid api key" in err:
                groq_manager.mark_rate_limited(client, retry_after_seconds=86400.0)
            else:
                raise
    raise last_err


@router.post("/chat")
@limiter.limit("20/minute")
async def chat_with_nutritionist(
    request: Request,
    data: ChatRequest,
    current_user: User = Depends(get_current_user)
):
    try:
        # Never allow client-supplied system messages to override NutriBot's server prompt.
        system_prompt = (
            "You are NutriBot, an expert culinary nutritionist and meal planning coach. "
            "Provide practical Indian meal plans, food swaps, and macro calculations based on ICMR/IFCT dietary guidelines. "
            "Always answer nutritional, dietary, and meal planning queries directly and refuse non-food/unrelated tasks."
        )
        raw_messages = [{"role": "system", "content": system_prompt}]
        total_chars = 0
        for m in data.messages[-20:]:
            text = (m.content or "").strip()[:4000]
            if not text:
                continue
            role = "user" if m.role == "system" else (m.role if m.role in {"user", "assistant"} else "user")
            if m.role == "system":
                text = f"[Context from app]\n{text}"
            if total_chars + len(text) > 12000:
                break
            total_chars += len(text)
            raw_messages.append({"role": role, "content": text})

        response = await _groq_chat_with_retry(
            messages=raw_messages,
            model="openai/gpt-oss-120b",
            # Chat answers are everyday food advice; the default (medium) reasoning made replies slow.
            reasoning_effort="low",
        )
        content = response.choices[0].message.content or ""
        return {"response": content}
    except Exception as e:
        logger.error(f"Chat error: {e}")
        raise HTTPException(status_code=500, detail="Error generating response")


class MealParseRequest(BaseModel):
    text: str


@router.get("/meals/search")
async def search_meal_foods(q: str = "", limit: int = 12):
    """Instant verified Indian & fitness food search for meal logging autocomplete."""
    from app.services.meal_catalog import search_foods
    safe_limit = max(1, min(limit, 30))
    results = []
    for f in search_foods(q, limit=safe_limit):
        macros = f.get("macros") or {}
        results.append({
            "food_id": f.get("id"),
            "name": f.get("name"),
            "category": f.get("category"),
            "veg": f.get("veg", True),
            "serving_size_g": float(f.get("serving_size_g") or 100.0),
            "calories": float(macros.get("calories") or 0),
            "protein": float(macros.get("protein") or 0),
            "carbs": float(macros.get("carbs") or 0),
            "fat": float(macros.get("fat") or 0),
            "fiber": float(macros.get("fiber") or 0),
        })
    return {"items": results}


async def _resolve_parsed_meal_items(raw_items: list, session: Optional[AsyncSession] = None) -> list:
    """Matches AI-extracted food items against the verified Indian food catalog, then FoodCache for consistency."""
    from app.services.meal_catalog import match_food, _norm
    resolved = []
    for it in (raw_items or []):
        if not isinstance(it, dict) or not it.get("name"):
            continue
        name = str(it["name"]).strip()[:80]
        try:
            grams = max(1.0, min(float(it.get("grams") or 100.0), 3000.0))
        except (TypeError, ValueError):
            grams = 100.0

        matched = match_food(name)
        if matched:
            srv_g = max(1.0, float(matched.get("serving_size_g") or 100.0))
            k = grams / srv_g
            macros = matched.get("macros") or {}
            micros = matched.get("micros") or {}
            resolved.append({
                "food_id": matched["id"],
                "name": matched["name"],
                "grams": round(grams, 1),
                "calories": round(float(macros.get("calories") or 0) * k, 1),
                "protein": round(float(macros.get("protein") or 0) * k, 1),
                "carbs": round(float(macros.get("carbs") or 0) * k, 1),
                "fat": round(float(macros.get("fat") or 0) * k, 1),
                "fiber": round(float(macros.get("fiber") or 0) * k, 1),
                "iron": round(float(micros.get("iron_mg") or 0) * k, 2),
                "calcium": round(float(micros.get("calcium_mg") or 0) * k, 1),
                "zinc": round(float(micros.get("zinc_mg") or 0) * k, 2),
                "b12": round(float(micros.get("b12_mcg") or 0) * k, 2),
                "vitamin_d": round(float(micros.get("vitamin_d_iu") or 0) * k, 1),
                "folate": round(float(micros.get("folate_mcg") or 0) * k, 1),
                "is_estimated": False,
            })
        else:
            norm_key = _norm(name)[:80]
            cached_food = None
            if session is not None and norm_key:
                cached_food = (await session.execute(select(FoodCache).where(FoodCache.normalized_name == norm_key))).scalars().first()
            if cached_food:
                scale = grams / 100.0
                resolved.append({
                    "food_id": f"cache:{norm_key}",
                    "name": cached_food.display_name,
                    "grams": round(grams, 1),
                    "calories": round(cached_food.kcal_100g * scale, 1),
                    "protein": round(cached_food.protein_100g * scale, 1),
                    "carbs": round(cached_food.carbs_100g * scale, 1),
                    "fat": round(cached_food.fat_100g * scale, 1),
                    "fiber": round(cached_food.fiber_100g * scale, 1),
                    "iron": 0.0, "calcium": 0.0, "zinc": 0.0, "b12": 0.0, "vitamin_d": 0.0, "folate": 0.0,
                    "is_estimated": True,
                })
            else:
                def _num(key):
                    try:
                        return max(0.0, float(it.get(key) or 0.0))
                    except (TypeError, ValueError):
                        return 0.0
                cal, prot, carb, fat, fib = _num("calories"), _num("protein"), _num("carbs"), _num("fat"), _num("fiber")
                if session is not None and norm_key and cal > 0:
                    factor = 100.0 / grams
                    session.add(FoodCache(
                        normalized_name=norm_key,
                        display_name=name,
                        default_serving_g=round(grams, 1),
                        kcal_100g=round(cal * factor, 2),
                        protein_100g=round(prot * factor, 2),
                        carbs_100g=round(carb * factor, 2),
                        fat_100g=round(fat * factor, 2),
                        fiber_100g=round(fib * factor, 2),
                    ))
                    await session.commit()
                resolved.append({
                    "food_id": f"cache:{norm_key}" if norm_key else None,
                    "name": name,
                    "grams": round(grams, 1),
                    "calories": round(cal, 1),
                    "protein": round(prot, 1),
                    "carbs": round(carb, 1),
                    "fat": round(fat, 1),
                    "fiber": round(fib, 1),
                    "iron": 0.0, "calcium": 0.0, "zinc": 0.0, "b12": 0.0, "vitamin_d": 0.0, "folate": 0.0,
                    "is_estimated": True,
                })
    return resolved


@router.post("/meals/parse")
@limiter.limit("30/minute")
async def parse_meal_text(
    request: Request,
    data: MealParseRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """AI-powered Indian & global multi-item meal parser backed by verified IFCT/INDB food catalog + FoodCache."""
    text = (data.text or "").strip()[:500]
    if not text:
        raise HTTPException(status_code=400, detail="Meal text cannot be empty")

    prompt = (
        f"Parse this meal log into individual food items using realistic Indian/global household portion weights "
        f"(e.g. 1 roti=35g, 1 aloo paratha=110g, 1 katori dal=180g, 1 bowl poha=150g, "
        f"1 plate biryani=320g, 1 dosa=180g, 1 idli=50g, 1 cup chai=150g, 1 scoop whey=30g).\n"
        f"Meal text: \"{text}\"\n"
        "Return ONLY valid JSON:\n"
        '{"meal_slot": "breakfast"|"lunch"|"dinner"|"snack"|null, '
        '"items": [{"name": "string", "grams": number, "calories": number, "protein": number, '
        '"carbs": number, "fat": number, "fiber": number}]}'
    )
    try:
        resp = await _groq_chat_with_retry(
            messages=[
                {"role": "system", "content": "You are an Indian nutrition calculator. Return valid JSON only."},
                {"role": "user", "content": prompt},
            ],
            model="openai/gpt-oss-120b",
            response_format={"type": "json_object"},
            reasoning_effort="low",
            temperature=0,
        )
        parsed = json.loads(resp.choices[0].message.content or "{}")
        slot = parsed.get("meal_slot")
        if slot not in ("breakfast", "lunch", "dinner", "snack"):
            slot = None
        return {"meal_slot": slot, "items": await _resolve_parsed_meal_items(parsed.get("items") or [], session=session)}
    except Exception as e:
        logger.error(f"Meal parse error: {e}")
        raise HTTPException(status_code=503, detail="Meal parser unavailable")


class MealPhotoRequest(BaseModel):
    image_base64: str


@router.post("/meals/photo")
@limiter.limit("10/minute")
async def parse_meal_photo(
    request: Request,
    data: MealPhotoRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Identifies dishes & portions from a meal/thali photo and matches verified Indian food macros."""
    if not data.image_base64:
        raise HTTPException(status_code=400, detail="Missing image.")
    if len(data.image_base64) > 3_800_000:
        raise HTTPException(status_code=413, detail="Image too large (max ~2.8 MB).")

    img_uri = data.image_base64 if data.image_base64.startswith("data:") else f"data:image/jpeg;base64,{data.image_base64}"
    prompt = (
        "Identify each visible food dish in this meal photo and estimate realistic grams per item. "
        "Return ONLY valid JSON:\n"
        '{"meal_slot": "breakfast"|"lunch"|"dinner"|"snack"|null, '
        '"items": [{"name": "string", "grams": number, "calories": number, "protein": number, '
        '"carbs": number, "fat": number, "fiber": number}]}'
    )
    try:
        resp = await _groq_chat_with_retry(
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": img_uri}},
                ],
            }],
            model="meta-llama/llama-4-scout-17b-16e-instruct",
            response_format={"type": "json_object"},
            temperature=0,
        )
        parsed = json.loads(resp.choices[0].message.content or "{}")
        slot = parsed.get("meal_slot") if parsed.get("meal_slot") in ("breakfast", "lunch", "dinner", "snack") else None
        return {"meal_slot": slot, "items": await _resolve_parsed_meal_items(parsed.get("items") or [], session=session)}
    except Exception as e:
        logger.error(f"Meal photo parse error: {e}")
        raise HTTPException(status_code=503, detail="Could not analyze meal photo.")


class OcrProductRequest(BaseModel):
    image_base64: str
    name: Optional[str] = None


@router.post("/scan/{barcode}/ocr", response_model=ProductResponse)
@limiter.limit("10/minute")
async def ocr_product_label(
    barcode: str,
    request: Request,
    data: OcrProductRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Extracts nutrition facts & ingredients from a back-label photo via Vision LLM, scores it, and saves safely."""
    if not data.image_base64:
        raise HTTPException(status_code=400, detail="Missing image.")
    if len(data.image_base64) > 3_800_000:
        raise HTTPException(status_code=413, detail="Image too large for Vision OCR (max ~2.8 MB).")

    img_uri = data.image_base64 if data.image_base64.startswith("data:") else f"data:image/jpeg;base64,{data.image_base64}"
    prompt = (
        "Read the packaged food label in this image and extract nutrition values normalized PER 100g (or 100ml). "
        "Return ONLY valid JSON:\n"
        '{"name": "string or null", "brand": "string or null", "ingredients_text": "string or empty", '
        '"serving_size": "string or null", "energy_kcal_100g": number|null, "sugars_100g": number|null, '
        '"salt_100g": number|null, "sodium_mg_100g": number|null, "saturated_fat_100g": number|null, '
        '"fat_100g": number|null, "carbohydrates_100g": number|null, "proteins_100g": number|null, "fiber_100g": number|null}'
    )
    try:
        resp = await _groq_chat_with_retry(
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": img_uri}},
                ],
            }],
            model="meta-llama/llama-4-scout-17b-16e-instruct",
            response_format={"type": "json_object"},
        )
        extracted = json.loads(resp.choices[0].message.content or "{}")
    except Exception as e:
        logger.error(f"OCR Vision error for {barcode}: {e}")
        raise HTTPException(status_code=503, detail="Could not read nutrition label from image.")

    nutrients = {}
    limits = {
        "energy_kcal_100g": ("energy-kcal_100g", 950.0),
        "sugars_100g": ("sugars_100g", 100.0),
        "salt_100g": ("salt_100g", 100.0),
        "saturated_fat_100g": ("saturated-fat_100g", 100.0),
        "fat_100g": ("fat_100g", 100.0),
        "carbohydrates_100g": ("carbohydrates_100g", 100.0),
        "proteins_100g": ("proteins_100g", 100.0),
        "fiber_100g": ("fiber_100g", 100.0),
    }
    for src, (dst, cap) in limits.items():
        val = extracted.get(src)
        if val is not None:
            try:
                f = float(val)
                if 0.0 <= f <= cap:
                    nutrients[dst] = f
            except (TypeError, ValueError):
                pass
    if "salt_100g" not in nutrients and extracted.get("sodium_mg_100g") is not None:
        try:
            sod_g = float(extracted["sodium_mg_100g"]) / 1000.0
            if 0.0 <= sod_g <= 40.0:
                nutrients["sodium_100g"] = sod_g
                nutrients["salt_100g"] = round(sod_g * 2.5, 3)
        except (TypeError, ValueError):
            pass

    ing_text = (extracted.get("ingredients_text") or "").strip()
    ing_list = [i.strip() for i in ing_text.split(",") if i.strip()]

    product = (await session.execute(select(Product).where(Product.barcode == barcode))).scalars().first()
    can_update_shared = product is None or not has_real_nutrients(product.nutrients) or product.source in ("OCR", "MANUAL")
    session.add(ProductContribution(
        user_id=current_user.id,
        barcode=barcode,
        source="OCR",
        payload={"extracted": extracted, "nutrients": nutrients},
        status="applied" if can_update_shared else "pending",
    ))

    if not product:
        product = Product(barcode=barcode, name=data.name or extracted.get("name") or "Scanned Product", source="OCR", ingredients=ing_list)
    elif can_update_shared:
        if data.name or (extracted.get("name") and not product.name):
            product.name = data.name or extracted.get("name")
        if ing_list:
            product.ingredients = ing_list
        if product.source != "OFF":
            product.source = "OCR"

    if can_update_shared:
        if extracted.get("brand") and not product.brand:
            product.brand = str(extracted["brand"])[:255]
        if ing_text and not (product.ingredients_text or "").strip():
            product.ingredients_text = ing_text[:4000]
        if nutrients:
            merged = dict(product.nutrients or {})
            merged.update(nutrients)
            product.nutrients = merged
        if extracted.get("serving_size") and not product.serving_size:
            product.serving_size = str(extracted["serving_size"])[:100]

        from app.agents.nutritionist import explain, breakdown
        scoring = compute_health_score(
            nutrients=product.nutrients or {},
            nova_group=product.nova_group,
            nutri_score=product.nutri_score,
            additives_tags=product.additives_tags or [],
            nutrient_levels=product.nutrient_levels or {},
            ingredients=product.ingredients or [],
            ingredients_text=product.ingredients_text or "",
            categories=product.categories,
            serving_size=product.serving_size,
            product_name=product.name,
            food_groups=product.food_groups or [],
            off_allergens=product.allergens,
        )
        exp = explain(scoring, product.name, product.nutrients or {})
        product.verdict = scoring.verdict
        product.is_good_for_health = scoring.is_good_for_health
        product.health_scale = scoring.health_scale
        product.safe_consumption_frequency = scoring.safe_consumption_frequency
        product.health_score = scoring.health_score
        product.score_breakdown = breakdown(scoring)
        product.health_reason = exp["health_reason"]
        product.summary = exp["summary"]
        product.nutrition_analysis = exp["nutrition_analysis"]
        product.ingredients_analysis = []
        product.analysis_version = GENERIC_ANALYSIS_VERSION
        product.updated_at = datetime.utcnow()
        session.add(product)

    session.add(UserScan(user_id=current_user.id, barcode=barcode))
    await session.commit()
    await session.refresh(product)

    profile = (await session.execute(select(UserProfile).where(UserProfile.user_id == current_user.id))).scalars().first()
    profile_ctx = _profile_context(profile)
    response_data = product.model_dump()
    response_data["alternatives"] = filter_for_user(product.alternatives, profile_ctx)
    allergens = extract_allergens(product.ingredients_text or "", product.allergens)
    alerts = personal_alerts(allergens, product.diet_tags, product.ingredients_text, profile_ctx)
    return apply_personal_alerts(response_data, alerts, override_verdict=False)


@router.delete("/account")
async def delete_account(
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user)
):
    """Permanently deletes the user, their profile, scan history, meal and weight logs, and
    personalized analyses."""
    from sqlalchemy import delete as sa_delete
    from app.models.tracking import MealEntry, WeightEntry
    uid = current_user.id
    await session.execute(sa_delete(MealEntry).where(MealEntry.user_id == uid))
    await session.execute(sa_delete(WeightEntry).where(WeightEntry.user_id == uid))
    await session.execute(sa_delete(PersonalizedAnalysis).where(PersonalizedAnalysis.user_id == uid))
    await session.execute(sa_delete(UserScan).where(UserScan.user_id == uid))
    await session.execute(sa_delete(UserProfile).where(UserProfile.user_id == uid))
    await session.execute(sa_delete(User).where(User.id == uid))
    await session.commit()
    logger.info(f"Deleted account {uid}")
    return {"status": "deleted"}

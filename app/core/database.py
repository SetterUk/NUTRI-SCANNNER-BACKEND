from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel
from app.core.config import settings

# Import models to ensure they are registered with SQLModel.metadata
from app.models.products import Product, UserAddedProduct, PersonalizedAnalysis, ProductContribution, FoodCache
from app.models.users import User, UserProfile, UserScan
from app.models.tracking import MealEntry, WeightEntry


engine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,
    future=True,
    pool_pre_ping=True,
    pool_recycle=3600
)

async_session_factory = sessionmaker(
    bind = engine,
    class_ = AsyncSession,
    expire_on_commit=False
)

from sqlalchemy import text

async def get_session():
    async with async_session_factory() as session:
        yield session

async def init_db():
    async with engine.begin() as conn:
        # Create any tables that don't exist yet
        await conn.run_sync(SQLModel.metadata.create_all)
        
        # Apply micro-migrations/schema upgrades to existing tables
        try:
            # 1. Add new columns
            await conn.execute(text("ALTER TABLE product ADD COLUMN IF NOT EXISTS source VARCHAR DEFAULT 'OFF';"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS preferred_name VARCHAR;"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS dietary_preferences VARCHAR;"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS health_goals VARCHAR;"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS allergies JSON DEFAULT '[]';"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS health_tags JSON DEFAULT '[]';"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS gender VARCHAR;"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS activity_level VARCHAR;"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS age INTEGER;"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS height FLOAT;"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS weight_kg FLOAT;"))
            
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS bmi FLOAT;"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS bmr FLOAT;"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS tdee FLOAT;"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS daily_calories FLOAT;"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS daily_protein FLOAT;"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS daily_carbs FLOAT;"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS daily_fat FLOAT;"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS daily_fiber FLOAT;"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS daily_water FLOAT;"))
            await conn.execute(text("ALTER TABLE userprofile ADD COLUMN IF NOT EXISTS medical_reports TEXT;"))
            await conn.execute(text("ALTER TABLE product ADD COLUMN IF NOT EXISTS analysis_version INTEGER DEFAULT 0;"))
            await conn.execute(text("ALTER TABLE product ADD COLUMN IF NOT EXISTS food_groups JSON;"))
            await conn.execute(text("ALTER TABLE product ADD COLUMN IF NOT EXISTS diet_tags JSON;"))
            await conn.execute(text("ALTER TABLE product ADD COLUMN IF NOT EXISTS score_breakdown JSON;"))
            await conn.execute(text("ALTER TABLE product ADD COLUMN IF NOT EXISTS alternatives JSON;"))
            await conn.execute(text("ALTER TABLE product ADD COLUMN IF NOT EXISTS alternatives_version INTEGER DEFAULT 0;"))
            await conn.execute(text("ALTER TABLE product ADD COLUMN IF NOT EXISTS alternatives_updated_at TIMESTAMP;"))
            
            # 2. Relax constraints for columns that became Optional
            await conn.execute(text("ALTER TABLE product ALTER COLUMN verdict DROP NOT NULL;"))
            await conn.execute(text("ALTER TABLE product ALTER COLUMN is_good_for_health DROP NOT NULL;"))
            await conn.execute(text("ALTER TABLE product ALTER COLUMN health_reason DROP NOT NULL;"))
            await conn.execute(text("ALTER TABLE product ALTER COLUMN health_scale DROP NOT NULL;"))
            await conn.execute(text("ALTER TABLE product ALTER COLUMN safe_consumption_frequency DROP NOT NULL;"))
            await conn.execute(text("ALTER TABLE product ALTER COLUMN health_score DROP NOT NULL;"))
            await conn.execute(text("ALTER TABLE product ALTER COLUMN summary DROP NOT NULL;"))

            # 3. Fast trigram search indexes for product names & alternatives categories
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm;"))
            await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_product_name_trgm ON product USING GIN (name gin_trgm_ops);"))
            await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_product_categories_trgm ON product USING GIN (categories gin_trgm_ops);"))
            print("Successfully applied automated schema updates.")
        except Exception as e:
            print(f"Automated schema update notice (might already be applied): {e}")        
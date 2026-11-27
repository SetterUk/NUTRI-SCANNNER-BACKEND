import hashlib
import hmac
import logging

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import field_validator, model_validator

class Settings(BaseSettings):
    PROJECT_NAME: str = "Nutri Scanner"
    VERSION: str = "1.0.0"
    DATABASE_URL: str
    GROQ_API_KEYS: str = ""
    GROQ_API_KEY: str = ""

    @property
    def groq_api_keys_list(self) -> list[str]:
        raw = self.GROQ_API_KEYS or self.GROQ_API_KEY
        if not raw:
            return []
        return [k.strip() for k in raw.split(",") if k.strip()]
    # Never a public default: anyone could forge a login token for any user. Set it on the host;
    # generate one with: python -c "import secrets; print(secrets.token_urlsafe(48))"
    # When unset, a key is derived from DATABASE_URL (see below).
    SECRET_KEY: str = ""
    # A daily-habit app: weekly forced sign-ins were silently breaking saves (expired token -> 401).
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 30  # 30 days
    
    # Google Auth Configuration
    GOOGLE_CLIENT_ID: str = ""

    SENTRY_DSN: str = ""

    model_config = SettingsConfigDict(env_file=".env")

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def validate_database_url(cls, v: str) -> str:
        if not v:
            return v
        if v.startswith("postgres://"):
            v = v.replace("postgres://", "postgresql+psycopg://", 1)
        elif v.startswith("postgresql://"):
            v = v.replace("postgresql://", "postgresql+psycopg://", 1)
        return v

    @model_validator(mode="after")
    def derive_secret_key(self):
        if not self.SECRET_KEY:
            # DATABASE_URL is already a secret (whoever has it can read every account), so a key derived
            # from it is no weaker, and it stays the same across restarts, so logins survive them.
            self.SECRET_KEY = hmac.new(b"healthheat-jwt-v1", self.DATABASE_URL.encode(), hashlib.sha256).hexdigest()
            logging.getLogger(__name__).warning(
                "SECRET_KEY is not set; using a key derived from DATABASE_URL. Set SECRET_KEY to choose your own."
            )
        return self

settings = Settings()

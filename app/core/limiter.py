import hashlib
from fastapi import Request
from slowapi import Limiter
from slowapi.util import get_remote_address


def rate_limit_key(request: Request) -> str:
    """Rate-limits per authenticated user when a Bearer token is present, else by real client IP."""
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer ") and len(auth) > 12:
        token_hash = hashlib.sha256(auth[7:].strip().encode()).hexdigest()[:16]
        return f"user:{token_hash}"
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return get_remote_address(request)


limiter = Limiter(key_func=rate_limit_key)

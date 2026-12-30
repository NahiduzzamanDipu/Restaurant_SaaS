import base64
import hashlib
import math
import secrets
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from apps.core.exceptions import BusinessError

TWO_PLACES = Decimal("0.01")
ZERO = Decimal("0.00")


def money(value) -> Decimal:
    """Normalise any numeric to a 2dp Decimal (never float arithmetic)."""
    if value is None or value == "":
        return ZERO
    if isinstance(value, bool):
        raise BusinessError("Invalid amount.")
    if isinstance(value, float) and not math.isfinite(value):
        raise BusinessError("Invalid amount.")
    if not isinstance(value, Decimal):
        try:
            value = Decimal(str(value).strip())
        except (InvalidOperation, ValueError):
            raise BusinessError("Invalid amount.")
    if not value.is_finite():
        raise BusinessError("Invalid amount.")
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def pct(amount: Decimal, rate: Decimal) -> Decimal:
    return money(Decimal(amount) * Decimal(rate) / Decimal("100"))


def secure_token(nbytes: int = 24) -> str:
    return secrets.token_urlsafe(nbytes)


def short_code(length: int = 8) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(length))


def hash_value(value: str) -> str:
    return hashlib.sha256(f"{settings.SECRET_KEY}:{value}".encode()).hexdigest()


def client_ip(request) -> str:
    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    if xff:
        first = next((part.strip() for part in xff.split(",") if part.strip()), "")
        if first:
            return first
    return request.META.get("REMOTE_ADDR", "")


def _parse_rate(rate: str):
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    try:
        count_raw, period = rate.strip().split("/", 1)
        count = int(count_raw)
        key = period.strip().lower()[:1]
        seconds = units[key]
    except (AttributeError, ValueError, KeyError) as exc:
        raise ValueError(f"Invalid rate limit specification: {rate!r}") from exc
    if count <= 0:
        raise ValueError(f"Rate limit count must be positive: {rate!r}")
    return count, seconds


def rate_limited(key: str, rate: str) -> bool:
    """Fixed-window rate limiter backed by the cache (Redis in production).

    Returns True when the caller exceeded ``rate`` (e.g. ``"10/m"``).
    """
    limit, window = _parse_rate(rate)
    bucket = int(timezone.now().timestamp() // window)
    cache_key = f"rl:{key}:{bucket}"
    added = cache.add(cache_key, 1, timeout=window + 1)
    if added:
        return False
    try:
        current = cache.incr(cache_key)
    except ValueError:
        cache.set(cache_key, 1, timeout=window + 1)
        current = 1
    return current > limit


# ------------------------------------------------------------------ field encryption
def _fernet():
    from cryptography.fernet import Fernet

    key = settings.FIELD_ENCRYPTION_KEY
    if not key:
        digest = hashlib.sha256(settings.SECRET_KEY.encode()).digest()
        key = base64.urlsafe_b64encode(digest)
    return Fernet(key if isinstance(key, bytes) else key.encode())


def encrypt_text(value: str) -> str:
    if not value:
        return ""
    return _fernet().encrypt(value.encode()).decode()


def decrypt_text(value: str) -> str:
    if not value:
        return ""
    try:
        return _fernet().decrypt(value.encode()).decode()
    except Exception:  # invalid token / rotated key
        return ""

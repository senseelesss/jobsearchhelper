"""HMAC-signed, expiring links for the review workbook export."""

import hashlib
import hmac
from urllib.parse import urlencode

EXPORT_PATH = "/api/export.xlsx"
LINK_TTL_SECONDS = 7 * 24 * 3600
# Links are never honoured further ahead than this, even with a valid signature.
MAX_TTL_SECONDS = 8 * 24 * 3600


def signing_key(export_signing_key: str, cron_secret: str) -> bytes | None:
    """EXPORT_SIGNING_KEY, else a key derived from CRON_SECRET, else None (disabled)."""
    if export_signing_key:
        return export_signing_key.encode()
    if cron_secret:
        return hmac.new(cron_secret.encode(), b"job-radar-export-link-v1", hashlib.sha256).digest()
    return None


def sign(key: bytes, expires: int) -> str:
    return hmac.new(key, f"export.xlsx:{int(expires)}".encode(), hashlib.sha256).hexdigest()


def export_link(base_url: str, key: bytes, now: float, ttl: int = LINK_TTL_SECONDS) -> str:
    expires = int(now) + int(ttl)
    query = urlencode({"exp": expires, "sig": sign(key, expires)})
    return f"{base_url.rstrip('/')}{EXPORT_PATH}?{query}"


def verify(key: bytes, expires: str, signature: str, now: float) -> bool:
    """Constant-time check of an unexpired link; any malformed input is simply invalid.

    A valid link can be reused until it expires (it is a bearer capability); rotate
    EXPORT_SIGNING_KEY (or CRON_SECRET when it is the source) to revoke all links.
    """
    expires, signature = str(expires or ""), str(signature or "")
    if not (expires.isascii() and expires.isdigit() and len(expires) <= 12):
        return False
    if not (signature.isascii() and len(signature) == 64):
        return False
    moment = int(expires)
    if not now < moment <= now + MAX_TTL_SECONDS:
        return False
    # Bytes, not str: compare_digest raises TypeError for non-ASCII str input.
    return hmac.compare_digest(sign(key, moment).encode(), signature.encode())

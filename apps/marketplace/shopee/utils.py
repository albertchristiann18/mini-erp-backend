import base64
import hashlib
import hmac
import time


def get_timestamp() -> int:
    return int(time.time())


def sign_shop_api(
    partner_id: int,
    path: str,
    timestamp: int,
    access_token: str,
    shop_id: int,
    partner_key: str,
) -> str:
    """Signature for Shop-level API calls."""
    base = f"{partner_id}{path}{timestamp}{access_token}{shop_id}"
    return hmac.new(partner_key.encode(), base.encode(), hashlib.sha256).hexdigest()


def sign_public_api(partner_id: int, path: str, timestamp: int, partner_key: str) -> str:
    """Signature for Public API calls (no access_token, no shop_id)."""
    base = f"{partner_id}{path}{timestamp}"
    return hmac.new(partner_key.encode(), base.encode(), hashlib.sha256).hexdigest()


def verify_webhook_signature(partner_key: str, url: str, raw_body: bytes, signature: str) -> bool:
    """Verify incoming webhook signature from Shopee."""
    if not partner_key or not signature:
        return False
    base = url.encode() + b"|" + raw_body
    digest = hmac.new(partner_key.encode(), base, hashlib.sha256).digest()
    received = signature.encode(errors="replace")
    # Sources disagree on whether Shopee sends hex or base64, so accept both forms of the digest.
    return hmac.compare_digest(received, digest.hex().encode()) or hmac.compare_digest(
        received, base64.b64encode(digest)
    )

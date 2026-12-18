from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse


def _decode_signing_secret(secret: str) -> bytes:
    if secret.startswith("whsec_"):
        raw_b64 = secret[len("whsec_") :]
        try:
            return base64.b64decode(raw_b64)
        except Exception:
            pass
    return secret.encode("utf-8")


def verify_standard_webhooks(
    webhook_id: str,
    webhook_timestamp: str,
    webhook_signature: str,
    raw_body: bytes,
    secret: str,
    max_skew_seconds: int = 300,
) -> tuple[bool, str]:
    """Verify Standard Webhooks (webhook-id, webhook-timestamp, webhook-signature: v1,<b64>)."""
    if not webhook_id or not webhook_timestamp or not webhook_signature:
        return False, "Missing Standard Webhooks headers"

    try:
        ts = int(webhook_timestamp)
    except ValueError:
        return False, "Invalid webhook-timestamp"

    if abs(time.time() - ts) > max_skew_seconds:
        return False, "Stale webhook-timestamp"

    key_bytes = _decode_signing_secret(secret)
    signed_payload = f"{webhook_id}.{webhook_timestamp}.".encode("utf-8") + raw_body
    expected_b64 = base64.b64encode(
        hmac.new(key_bytes, signed_payload, hashlib.sha256).digest()
    ).decode("ascii")

    # webhook-signature can contain multiple space-delimited entries like "v1,<b64> v1,<b64_old>"
    for part in webhook_signature.strip().split():
        if "," not in part:
            continue
        version, sig_val = part.split(",", 1)
        if version == "v1" and hmac.compare_digest(sig_val.strip(), expected_b64):
            return True, "ok"
    return False, "Invalid webhook-signature"


def parse_signature_header(header: str) -> tuple[int, str] | None:
    """Parse legacy 't=1700000000,v1=abcdef...' into (timestamp, hex_digest)."""
    parts: dict[str, str] = {}
    for item in header.split(","):
        if "=" not in item:
            continue
        k, v = item.strip().split("=", 1)
        parts[k] = v
    if "t" not in parts or "v1" not in parts:
        return None
    try:
        return int(parts["t"]), parts["v1"]
    except ValueError:
        return None


class SimHoursAuthMiddleware(BaseHTTPMiddleware):
    """Verify Standard Webhooks (and legacy Bearer+HMAC) on /mcp."""

    def __init__(self, app, max_skew_seconds: int = 300):
        super().__init__(app)
        self.max_skew_seconds = max_skew_seconds

    async def dispatch(self, request: Request, call_next):
        if request.url.path == "/health" or request.url.path.startswith("/webhooks/"):
            return await call_next(request)

        if os.environ.get("SANDBOX_NO_AUTH") == "1":
            return await call_next(request)

        secret = os.environ.get("SIMHOURS_SECRET", "").strip()
        if not secret:
            if os.environ.get("SIMHOURS_WORKDIR"):
                return await call_next(request)
            return JSONResponse({"error": "Server secret not configured"}, status_code=500)

        raw_body = await request.body()

        # Mode A: Standard Webhooks (Sim Hours Factory v1 HTTPS/Sandbox spec)
        wh_sig = request.headers.get("webhook-signature", "")
        if wh_sig or request.headers.get("webhook-id"):
            wh_id = request.headers.get("webhook-id", "")
            wh_ts = request.headers.get("webhook-timestamp", "")
            ok, reason = verify_standard_webhooks(
                wh_id, wh_ts, wh_sig, raw_body, secret, self.max_skew_seconds
            )
            if not ok:
                return JSONResponse({"error": reason}, status_code=401)
            return await call_next(request)

        # Mode B: Legacy / smoke-test Bearer + X-SimHours-Signature
        auth_header = request.headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            return JSONResponse({"error": "Missing authorization or webhook-signature"}, status_code=401)
        token = auth_header.removeprefix("Bearer ").strip()
        if not hmac.compare_digest(token, secret):
            return JSONResponse({"error": "Invalid Bearer token"}, status_code=401)

        sig_header = request.headers.get("x-simhours-signature", "")
        parsed = parse_signature_header(sig_header)
        if not parsed:
            return JSONResponse({"error": "Malformed signature header"}, status_code=401)

        timestamp, provided_v1 = parsed
        if abs(time.time() - timestamp) > self.max_skew_seconds:
            return JSONResponse({"error": "Stale signature timestamp"}, status_code=401)

        signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
        expected_v1 = hmac.new(
            secret.encode("utf-8"),
            signed_payload,
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(provided_v1, expected_v1):
            return JSONResponse({"error": "Invalid HMAC signature"}, status_code=401)

        return await call_next(request)

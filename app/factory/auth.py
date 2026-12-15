import hashlib
import hmac
import os
import time
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse


def parse_signature_header(header: str) -> tuple[int, str] | None:
    """Parse 't=1700000000,v1=abcdef...' into (timestamp, hex_digest)."""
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
    """Verify Bearer token and X-SimHours-Signature HMAC-SHA256."""

    def __init__(self, app, max_skew_seconds: int = 300):
        super().__init__(app)
        self.max_skew_seconds = max_skew_seconds

    async def dispatch(self, request: Request, call_next):
        # Allow a simple health probe without auth if needed
        if request.url.path == "/health":
            return await call_next(request)

        secret = os.environ.get("SIMHOURS_SECRET", "")
        if not secret:
            return JSONResponse({"error": "Server secret not configured"}, status_code=500)

        # 1. Check Authorization: Bearer <secret>
        auth_header = request.headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            return JSONResponse({"error": "Missing Bearer token"}, status_code=401)
        token = auth_header.removeprefix("Bearer ").strip()
        if not hmac.compare_digest(token, secret):
            return JSONResponse({"error": "Invalid Bearer token"}, status_code=401)

        # 2. Check X-SimHours-Signature: t=<unix>,v1=<hex>
        sig_header = request.headers.get("x-simhours-signature", "")
        parsed = parse_signature_header(sig_header)
        if not parsed:
            return JSONResponse({"error": "Malformed signature header"}, status_code=401)

        timestamp, provided_v1 = parsed
        if abs(time.time() - timestamp) > self.max_skew_seconds:
            return JSONResponse({"error": "Stale signature timestamp"}, status_code=401)

        # 3. Compute HMAC-SHA256 over "<t>.<raw_body>"
        raw_body = await request.body()
        signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
        expected_v1 = hmac.new(
            secret.encode("utf-8"),
            signed_payload,
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(provided_v1, expected_v1):
            return JSONResponse({"error": "Invalid HMAC signature"}, status_code=401)

        return await call_next(request)
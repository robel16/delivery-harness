import asyncio
import hashlib
import hmac
import json
import os
import time

import httpx
from dotenv import load_dotenv

load_dotenv()

BASE_URL = os.environ.get("HARNESS_URL", "http://127.0.0.1:8000")
SECRET = os.environ.get("SIMHOURS_SECRET", "dev-secret")


def sign_headers(body_bytes: bytes, secret: str = SECRET) -> dict[str, str]:
    ts = str(int(time.time()))
    sig = hmac.new(
        secret.encode("utf-8"),
        f"{ts}.".encode("utf-8") + body_bytes,
        hashlib.sha256,
    ).hexdigest()
    return {
        "Authorization": f"Bearer {secret}",
        "X-SimHours-Signature": f"t={ts},v1={sig}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }


def parse_sse_json(text: str) -> dict:
    """Extract the JSON-RPC payload from FastMCP's SSE 'data: {...}' line."""
    for line in text.splitlines():
        if line.startswith("data: "):
            return json.loads(line.removeprefix("data: "))
    return json.loads(text)


async def call_tool(client: httpx.AsyncClient, name: str, arguments: dict) -> dict:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    body = json.dumps(payload).encode("utf-8")
    resp = await client.post(f"{BASE_URL}/mcp", content=body, headers=sign_headers(body))
    resp.raise_for_status()
    rpc = parse_sse_json(resp.text)
    text = rpc["result"]["content"][0]["text"]
    return json.loads(text)


async def main():
    async with httpx.AsyncClient(timeout=15.0) as client:
        # 1. Health check (no auth needed)
        h = await client.get(f"{BASE_URL}/health")
        assert h.status_code == 200, h.text
        print("1. /health -> OK")

        # 2. Reject missing/bad signature
        bad = await client.post(f"{BASE_URL}/mcp", content=b"{}")
        assert bad.status_code == 401, f"Expected 401, got {bad.status_code}"
        print("2. Bad auth rejected -> 401 OK")

        # 3. describe()
        desc = await call_tool(client, "describe", {})
        assert desc["contract_version"] == "1"
        print("3. describe ->", desc)

        # 4. submit_order() + idempotent repeat
        order_args = {
            "order_id": "ord-1",
            "run_id": "run-1",
            "kind": "new_product",
            "client_name": "Halden Trail",
            "request_text": "Refund desk app",
            "world": {"mcp_url": "https://example.invalid", "factory_token": "f", "app_token": "a", "expires_at": "2099-01-01T00:00:00Z"},
            "virtual_now": "2026-12-14T09:00:00Z",
        }
        r1 = await call_tool(client, "submit_order", order_args)
        r2 = await call_tool(client, "submit_order", order_args)
        assert r1["accepted"] and r1["product_id"] == r2["product_id"]
        print("4. submit_order (idempotent) ->", r2)

        # 5. Wait for background pipeline, then check order_status()
        await asyncio.sleep(0.7)
        st = await call_tool(client, "order_status", {"order_id": "ord-1"})
        assert st["state"] == "live", st
        print("5. order_status ->", st)

        # 6. deliver() + idempotent repeat
        del_args = {
            "product_id": r1["product_id"],
            "request_id": "req-99",
            "kind": "ticket.created",
            "virtual_now": "2026-12-14T10:00:00Z",
            "payload": {"ticket_id": "t-1"},
        }
        d1 = await call_tool(client, "deliver", del_args)
        d2 = await call_tool(client, "deliver", del_args)
        assert d1 == d2
        print("6. deliver (idempotent) ->", d1)


if __name__ == "__main__":
    asyncio.run(main())
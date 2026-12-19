from __future__ import annotations

import asyncio
import inspect
import os
from typing import Any

from dotenv import load_dotenv
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from app.discovery.world_client import _extract_result
from app.factory.server import deliver, deployer, describe, order_status, state, submit_order

load_dotenv()

TOOL_HANDLERS = {
    "describe": describe,
    "submit_order": submit_order,
    "order_status": order_status,
    "deliver": deliver,
}


async def _dispatch_item(item: dict[str, Any]) -> dict[str, Any]:
    tool_name = item.get("tool") or item.get("name") or item.get("method")
    args = item.get("args") or item.get("input") or item.get("arguments") or item.get("params") or {}
    delivery_meta = item.get("delivery") or {}
    webhook_id = (
        item.get("webhook_id")
        or (delivery_meta.get("webhook_id") if isinstance(delivery_meta, dict) else None)
        or (delivery_meta.get("id") if isinstance(delivery_meta, dict) else None)
    )

    if webhook_id and webhook_id in state.webhook_results:
        return state.webhook_results[webhook_id]

    if tool_name == "health":
        result: dict[str, Any] = {"ok": True}
    elif item.get("kind") == "webhook" or (not tool_name and "type" in args):
        # Route outbound world webhooks through deliver() so locking, persistence & delivery logs apply.
        event_type = str(args.get("type") or item.get("type") or "")
        event_data = args.get("data") or item.get("data") or args
        v_now = str(args.get("timestamp") or item.get("sent_at") or "")
        wh_key = str(webhook_id or item.get("message_id") or "")
        handled_by = []
        for pid in list(deployer.live_apps.keys()):
            out = await deliver(
                product_id=pid,
                request_id=f"wh:{wh_key}:{pid}" if wh_key else f"wh:{pid}:{event_type}",
                kind=event_type,
                virtual_now=v_now,
                payload=event_data if isinstance(event_data, dict) else {"value": event_data},
            )
            handled_by.append({"product_id": pid, **out})
        result = {"received": True, "event_type": event_type, "handled_by": handled_by}
    elif tool_name in TOOL_HANDLERS:
        handler = TOOL_HANDLERS[tool_name]
        sig = inspect.signature(handler)
        accepted = {k: v for k, v in args.items() if k in sig.parameters}
        extra = [k for k in args if k not in sig.parameters]
        if extra:
            print(f"[relay] note: extra args on {tool_name}: {extra}")
        result = await handler(**accepted)
    else:
        raise ValueError(f"Unsupported tool: {tool_name}")

    if webhook_id:
        state.save_webhook(str(webhook_id), result)
    return result


async def _send_reply(relay_url: str, relay_key: str, client: Client, payload: dict[str, Any]) -> None:
    try:
        await client.call_tool("endpoint_reply", payload)
        return
    except Exception:
        pass
    # If the long-lived SSE stream closed or relay returned a transient error, retry with fresh short-lived clients
    last_exc: Exception | None = None
    for attempt in range(4):
        try:
            transport = StreamableHttpTransport(
                url=relay_url,
                headers={"Authorization": f"Bearer {relay_key}"},
            )
            async with Client(transport) as fresh_client:
                await fresh_client.call_tool("endpoint_reply", payload)
                return
        except Exception as exc:
            last_exc = exc
            await asyncio.sleep(0.8 * (attempt + 1))
    if last_exc is not None:
        raise last_exc


async def _handle_and_reply(relay_url: str, relay_key: str, client: Client, item: dict[str, Any]) -> None:
    msg_id = item["message_id"]
    tool_name = item.get("tool") or item.get("name") or item.get("method")
    try:
        output = await _dispatch_item(item)
        await _send_reply(relay_url, relay_key, client, {"message_id": msg_id, "output": output})
        print(f"[relay] -> replied ok for {tool_name} ({msg_id})")
    except Exception as exc:
        import traceback

        traceback.print_exc()
        print(f"[relay] !! error handling {tool_name}: {exc}")
        try:
            await _send_reply(
                relay_url,
                relay_key,
                client,
                {
                    "message_id": msg_id,
                    "error": {"code": "handler_error", "message": str(exc)[:450]},
                },
            )
        except Exception as reply_exc:
            print(f"[relay] !! failed to send error reply: {reply_exc}")


async def run_relay_loop() -> None:
    relay_url = os.environ.get("SIMHOURS_RELAY_URL", "https://simhours.10academy.org/api/mcp/relay")
    relay_key = os.environ.get("SIMHOURS_RELAY_KEY", "")
    if not relay_key:
        raise RuntimeError("SIMHOURS_RELAY_KEY is not set in .env")

    print(f"[relay] Connecting to {relay_url} ...")
    while True:
        try:
            transport = StreamableHttpTransport(
                url=relay_url,
                headers={"Authorization": f"Bearer {relay_key}"},
            )
            async with Client(transport) as client:
                print("[relay] Connected. Polling endpoint_inbox_next ...")
                while True:
                    raw = await client.call_tool("endpoint_inbox_next", {"wait_s": 20})
                    data = _extract_result(raw)
                    if not data or not isinstance(data, dict):
                        continue

                    item = data.get("item") if "item" in data else data
                    if not item or not isinstance(item, dict) or not item.get("message_id"):
                        continue

                    msg_id = item["message_id"]
                    tool_name = item.get("tool") or item.get("name") or item.get("method")
                    print(f"[relay] <- {tool_name} (message_id={msg_id}) keys={list(item.keys())}")

                    await client.call_tool("endpoint_inbox_ack", {"message_id": msg_id})
                    asyncio.create_task(_handle_and_reply(relay_url, relay_key, client, item))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[relay] Connection error ({exc}); reconnecting in 3s ...")
            await asyncio.sleep(3)


if __name__ == "__main__":
    asyncio.run(run_relay_loop())

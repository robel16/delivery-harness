from __future__ import annotations

import asyncio
import json
from typing import Any

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

NON_RETRYABLE_CODES = (
    "invalid_args",
    "not_found",
    "channel_unknown",
    "tool_not_allowed",
    "unknown_tool",
    "run_ended",
    "run_diverged",
)


def _is_retryable(exc: BaseException) -> bool:
    msg = str(exc).lower()
    if any(code in msg for code in NON_RETRYABLE_CODES):
        return False
    return True


def _extract_result(raw: Any) -> Any:
    """Extract clean payload from FastMCP CallToolResult and Sim Hours envelopes."""
    val: Any = None
    if getattr(raw, "structured_content", None) is not None:
        val = raw.structured_content
    elif getattr(raw, "data", None) is not None:
        val = raw.data
    elif hasattr(raw, "content") and raw.content:
        for block in raw.content:
            text = getattr(block, "text", None)
            if text:
                try:
                    val = json.loads(text)
                except Exception:
                    val = text
                break
    else:
        val = raw

    if isinstance(val, dict):
        if "ok" in val:
            if not val.get("ok"):
                err = val.get("error") or val
                raise RuntimeError(f"World tool returned error: {err}")
            if "data" in val and val["data"] is not None:
                val = val["data"]

        if isinstance(val, dict) and "status" in val and "response" in val:
            if val.get("status") not in ("ok", "success", None) and val.get("error"):
                raise RuntimeError(f"World tool returned error: {val['error']}")
            return val["response"]

    return val


class WorldClient:
    """Pooled async MCP client for Sim Hours World endpoints (factory_token and app_token)."""

    def __init__(self, mcp_url: str, token: str):
        self.mcp_url = mcp_url
        self.token = token
        self._client_ctx: Client | None = None
        self._client: Client | None = None
        self._session_lock = asyncio.Lock()

    def _new_client(self) -> Client:
        transport = StreamableHttpTransport(
            url=self.mcp_url,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        return Client(transport)

    async def _get_session(self) -> Client:
        async with self._session_lock:
            if self._client is None:
                ctx = self._new_client()
                self._client = await ctx.__aenter__()
                self._client_ctx = ctx
            return self._client

    async def close(self) -> None:
        async with self._session_lock:
            if self._client_ctx is not None:
                try:
                    await self._client_ctx.__aexit__(None, None, None)
                except Exception:
                    pass
                self._client_ctx = None
                self._client = None

    async def _reset_session(self, failed_client: Client | None = None) -> None:
        async with self._session_lock:
            # Only close if another coroutine hasn't already replaced this failing client
            if failed_client is not None and failed_client is not self._client:
                return
            if self._client_ctx is not None:
                try:
                    await self._client_ctx.__aexit__(None, None, None)
                except Exception:
                    pass
                self._client_ctx = None
                self._client = None

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.3, min=0.3, max=2.0),
        retry=retry_if_exception(_is_retryable),
        reraise=True,
    )
    async def call(self, tool_name: str, arguments: dict[str, Any] | None = None) -> Any:
        args = arguments or {}
        client: Client | None = None
        try:
            client = await self._get_session()
            raw = await client.call_tool(tool_name, args)
            return _extract_result(raw)
        except Exception as exc:
            msg = str(exc).lower()
            if not any(code in msg for code in NON_RETRYABLE_CODES):
                print(f"[world] {tool_name}({list(args.keys())}) failed: {exc}")
                # Force clean session reconnect if transport/connection dropped
                if "closed" in msg or "connect" in msg or "timeout" in msg or "stream" in msg or "error response" in msg:
                    await self._reset_session(client)
            raise

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.5, min=0.5, max=3),
        reraise=True,
    )
    async def list_tools_with_schemas(self) -> dict[str, Any]:
        try:
            client = await self._get_session()
            tools = await client.list_tools()
            return {
                t.name: (
                    getattr(t, "input_schema", None)
                    or getattr(t, "inputSchema", None)
                    or getattr(t, "parameters", None)
                    or {}
                )
                for t in tools
            }
        except Exception:
            await self._reset_session()
            raise

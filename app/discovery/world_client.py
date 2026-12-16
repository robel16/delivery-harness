import json
from typing import Any

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential


def _is_retryable(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return not any(
        code in msg
        for code in (
            "invalid_args",
            "not_found",
            "channel_unknown",
            "tool_not_allowed",
            "unknown_tool",
            "run_ended",
        )
    )


def _extract_result(res: Any) -> Any:
    """Convert a FastMCP CallToolResult into a Python dict/str, unwrapping {ok, data, error}."""
    parsed = None
    if hasattr(res, "data") and res.data is not None:
        parsed = res.data
    else:
        content = getattr(res, "content", None) or []  # type: ignore
        if content and hasattr(content[0], "text"):
            text = content[0].text
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                return text

    if isinstance(parsed, dict) and "ok" in parsed and "data" in parsed:
        if not parsed.get("ok") and parsed.get("error"):
            raise RuntimeError(f"World error: {parsed['error']}")
        parsed = parsed["data"]

    if isinstance(parsed, dict) and "response" in parsed and "status" in parsed:
        return parsed["response"]

    return parsed if parsed is not None else res


class WorldClient:
    """Async MCP client for Sim Hours' world & scenario services."""

    def __init__(self, mcp_url: str, token: str):
        self.mcp_url = mcp_url
        self.token = token

    def _client(self) -> Client:
        transport = StreamableHttpTransport(
            url=self.mcp_url,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        return Client(transport)

    async def list_tools(self) -> list[dict[str, Any]]:
        """Discover all tools exposed by this world (world tools + scenario services)."""
        async with self._client() as client:
            tools = await client.list_tools()
            return [
                {
                    "name": t.name,
                    "description": t.description or "",
                    "inputSchema": getattr(t, "input_schema", None) or getattr(t, "inputSchema", None),
                }
                for t in tools
            ]

    @retry(
        retry=retry_if_exception(_is_retryable),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.5, max=3),
        reraise=True,
    )
    async def call(self, tool_name: str, arguments: dict[str, Any] | None = None) -> Any:
        """Call any world or scenario service tool with automatic retry on transient errors."""
        try:
            async with self._client() as client:
                res = await client.call_tool(tool_name, arguments or {})
                return _extract_result(res)
        except Exception as exc:
            print(f"[world] {tool_name}({list((arguments or {}).keys())}) failed: {exc}")
            raise

    async def view(self) -> Any:
        """Inspect virtual time, personas you can ask, and available actions."""
        return await self.call("view", {})

    async def ask_person(self, persona_id: str, question: str) -> Any:
        """Ask a persona a question (max 500 chars per Sim Hours contract)."""
        trimmed = question.strip()[:500]
        return await self.call("ask_person", {"persona_id": persona_id, "question": trimmed})

    async def mark_build_complete(self, order_id: str, release: dict[str, Any]) -> Any:
        """Notify Sim Hours that v1 is live and the shift can start."""
        return await self.call("mark_build_complete", {"order_id": order_id, "release": release})

    async def report_change_live(self, order_id: str, version: str, commit_sha: str) -> Any:
        """Notify Sim Hours that a change order is now serving live traffic."""
        return await self.call(
            "report_change_live",
            {"order_id": order_id, "version": version, "commit_sha": commit_sha},
        )
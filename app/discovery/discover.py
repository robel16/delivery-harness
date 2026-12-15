import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.discovery.world_client import WorldClient

CONVERSATIONS_DIR = Path("records/conversations")


def _log_qa(order_id: str, persona_id: str, question: str, answer: Any) -> None:
    CONVERSATIONS_DIR.mkdir(parents=True, exist_ok=True)
    log_path = CONVERSATIONS_DIR / f"{order_id}.jsonl"
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "order_id": order_id,
        "persona_id": persona_id,
        "question": question,
        "answer": answer,
    }
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def _extract_persona_ids(view_data: Any) -> list[str]:
    if isinstance(view_data, str):
        try:
            view_data = json.loads(view_data)
        except json.JSONDecodeError:
            return []
    if not isinstance(view_data, dict):
        return []

    raw = (
        view_data.get("personas")
        or view_data.get("people")
        or view_data.get("staff")
        or []
    )
    ids: list[str] = []
    for item in raw:
        if isinstance(item, str):
            ids.append(item)
        elif isinstance(item, dict):
            pid = item.get("id") or item.get("persona_id") or item.get("slug") or item.get("name")
            if pid:
                ids.append(str(pid))
    return ids


PERSONA_QUESTIONS: dict[str, list[str]] = {
    "rosa": [
        "How do you measure success for the returns desk and what percentage of routine tickets should close without your team?",
        "Which tickets must be handed to a person instead of automated, including injury, safety, legal threats, disputes, or repeat returns?",
    ],
    "tomas": [
        "What is the approval limit for single refunds or store credits, and does the exact limit amount require approval?",
        "Where do refunds go (original payment method), what is the refund cap rule, and how do shipping fees and the $8 return label fee work?",
    ],
    "ivy": [
        "What are the exact return windows for unused items (30 days vs 31-60 days vs over 60 days) and how do final-sale items work?",
        "How are defective items handled (1 year, replacement first, out of stock), incomplete returns (15% deduction), gifts, and kits?",
        "How should we handle missing order identification, and what is the exact reply style, policy citation, and signature?",
    ],
    "sam": [
        "Is this test mode only, what idempotency keys are required on money and approval calls, and what channel name is used for approvals?",
        "What service errors (like 503 retries) or duplicate webhook events (like approval.decided) happen, and how should customer text be treated?",
    ],
}

FALLBACK_QUESTIONS = [
    "What are the exact rules, thresholds, time windows, and calculations I must follow?",
    "Which cases must be handed off to a person or require approval, and where do approvals go?",
    "What service errors, retries, duplicate events, or reply formatting rules exist?",
]


async def run_discovery(
    order_id: str,
    client_name: str,
    request_text: str,
    world_client: WorldClient,
) -> dict[str, Any]:
    """Inspect the world, discover tool schemas, read policy pages, and interview personas."""
    view_data = await world_client.view()
    tools = await world_client.list_tools()
    tool_schemas = {t["name"]: (t.get("inputSchema") or {}) for t in tools}
    print(f"[discovery] {order_id}: view keys={list(view_data.keys()) if isinstance(view_data, dict) else 'n/a'}")
    print(f"[discovery] {order_id}: {len(tools)} tools found: {list(tool_schemas.keys())}")

    persona_ids = _extract_persona_ids(view_data)
    print(f"[discovery] {order_id}: personas={persona_ids}")

    # Read policy pages if available
    if "policy_list" in tool_schemas:
        try:
            plist = await world_client.call("policy_list", {})
            print(f"[discovery] policy_list -> {str(plist)[:200]}")
            pages = plist.get("pages", []) if isinstance(plist, dict) else (plist if isinstance(plist, list) else [])
            for pg in pages:
                slug = pg.get("id") or pg.get("slug") or pg.get("name") if isinstance(pg, dict) else str(pg)
                if slug and "policy_read" in tool_schemas:
                    schema_props = tool_schemas["policy_read"].get("properties", {})
                    arg_key = next((k for k in ("page_id", "slug", "id", "name") if k in schema_props), "id")
                    content = await world_client.call("policy_read", {arg_key: slug})
                    _log_qa(order_id, f"policy:{slug}", f"Read policy {slug}", content)
        except Exception as exc:
            print(f"[discovery] policy read skipped: {exc}")

    qa_history: list[dict[str, Any]] = []
    questions_asked = 0
    max_questions = 40

    for pid in persona_ids:
        questions = PERSONA_QUESTIONS.get(pid, FALLBACK_QUESTIONS)
        for q in questions:
            if questions_asked >= max_questions:
                break
            try:
                ans = await world_client.ask_person(pid, q)
                questions_asked += 1
                _log_qa(order_id, pid, q, ans)
                qa_history.append({"persona_id": pid, "question": q, "answer": ans})
                print(f"[discovery] Q({pid}): {str(ans)[:120]}")
            except Exception as exc:
                print(f"[discovery] !! ask_person({pid}) failed: {exc}")
                break

    return {
        "order_id": order_id,
        "client_name": client_name,
        "request_text": request_text,
        "view": view_data,
        "tools": list(tool_schemas.keys()),
        "tool_schemas": tool_schemas,
        "qa_history": qa_history,
    }

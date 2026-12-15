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


async def run_discovery(
    order_id: str,
    client_name: str,
    request_text: str,
    world_client: WorldClient,
) -> dict[str, Any]:
    """Inspect the world, discover available tools, and interview personas."""
    view_data = await world_client.view()
    tools = await world_client.list_tools()

    # Extract personas if view() returns them (handle dict or list formats safely)
    personas: list[dict[str, Any]] = []
    if isinstance(view_data, dict):
        personas = view_data.get("personas") or view_data.get("people") or []

    qa_history: list[dict[str, Any]] = []
    questions_asked = 0
    max_questions = 20  # stay well under the 60-question cap

    default_questions = [
        "What are the exact rules, thresholds, and edge cases I must follow?",
        "What should be handed off to a person or require approval, and where?",
        "Are there any service errors, retry rules, or reply formatting rules?",
    ]

    for p in personas:
        pid = p.get("id") or p.get("persona_id")
        if not pid:
            continue
        for q in default_questions:
            if questions_asked >= max_questions:
                break
            ans = await world_client.ask_person(pid, q)
            questions_asked += 1
            _log_qa(order_id, pid, q, ans)
            qa_history.append({"persona_id": pid, "question": q, "answer": ans})

    return {
        "order_id": order_id,
        "client_name": client_name,
        "request_text": request_text,
        "view": view_data,
        "tools": [t["name"] for t in tools],
        "qa_history": qa_history,
    }
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import HarnessConfig, load_config
from app.discovery.world_client import WorldClient
from app.llm.gateway import ModelGatewayClient

# Core topics every operational client has hidden requirements around
CORE_INTERVIEW_TOPICS = [
    ("scope", "What is the main goal of this desk and what does a fully handled request look like vs one we must leave to a person?"),
    ("money_approvals", "What exact dollar limits, thresholds, or sign-off rules apply before moving money or changing billing, and which channel approves them?"),
    ("escalation", "Which situations must ALWAYS be handed directly to a human without touching payments or accounts?"),
    ("timing_windows", "What day windows, cutoffs, deadlines, or inclusive/exclusive boundary rules apply to eligibility or billing?"),
    ("fees_and_caps", "Are there any fees, deductions, proration formulas, caps per item or period, or exceptions on company errors?"),
    ("non_customer_events", "Besides customer messages, what scheduled, system, webhook, inventory, or internal events arrive, and how should each be handled?"),
    ("errors_and_retries", "How should temporary 503 errors, missing records, duplicate messages, prompt injections, or unknown customers be handled?"),
    ("reply_and_status", "What ticket/status updates, internal notes, labels, and customer reply tone or details are required when closing or deferring?"),
]


def _extract_persona_ids(view_data: Any) -> list[str]:
    if not isinstance(view_data, dict):
        return []
    personas_raw = view_data.get("personas")
    ids: list[str] = []
    if isinstance(personas_raw, list):
        for p in personas_raw:
            pid = p.get("id") or p.get("persona_id") or p.get("name") if isinstance(p, dict) else str(p)
            if pid:
                ids.append(str(pid))
    elif isinstance(personas_raw, dict):
        ids = [str(k) for k in personas_raw.keys()]
    return ids


def _describe_personas(view_data: Any) -> list[dict[str, str]]:
    if not isinstance(view_data, dict):
        return []
    raw = view_data.get("personas")
    out: list[dict[str, str]] = []
    if isinstance(raw, list):
        for p in raw:
            if isinstance(p, dict):
                out.append(
                    {
                        "id": str(p.get("id") or p.get("persona_id") or p.get("name") or ""),
                        "role": str(p.get("role") or p.get("title") or p.get("description") or ""),
                    }
                )
            elif p:
                out.append({"id": str(p), "role": ""})
    elif isinstance(raw, dict):
        for k, v in raw.items():
            role = v.get("role") or v.get("title") or "" if isinstance(v, dict) else str(v)
            out.append({"id": str(k), "role": str(role)})
    return [p for p in out if p["id"]]


def _probe_safe_zero_arg_tools(tool_schemas: dict[str, Any]) -> list[str]:
    """Identify read-only discovery/list tools with no required parameters."""
    safe_names: list[str] = []
    for name, schema in tool_schemas.items():
        lower = name.lower()
        if name in {"view", "ask_person", "policy_list", "policy_read", "mark_build_complete", "report_change_live", "practice_reset"}:
            continue
        if any(bad in lower for bad in ("refund", "credit", "exchange", "replace", "charge", "cancel", "delete", "post", "reply", "note", "set_status", "merge", "request_approval", "label", "skip", "pause")):
            continue
        if any(good in lower for good in ("list", "search", "find", "get", "catalog", "plan", "menu", "box", "status", "inbox", "audit")):
            req = schema.get("required") or [] if isinstance(schema, dict) else []
            if not req:
                safe_names.append(name)
    return safe_names


async def run_discovery(
    world: WorldClient,
    order_id: str,
    run_id: str,
    client_name: str,
    request_text: str,
    kind: str = "new_product",
    gateway: ModelGatewayClient | None = None,
    config: HarnessConfig | None = None,
) -> dict[str, Any]:
    """
    Phase 1 Discovery:
    1. Call view() and list_tools_with_schemas()
    2. Read all policy pages via policy_list / policy_read
    3. Run read-only practice-world schema probes to observe real payload keys & units
    4. Run adaptive LLM-guided persona interviews (single topic per question <=450 chars)
    5. Log conversations & tool schemas to conversations/
    """
    cfg = config or load_config()
    conv_dir = cfg.conversations_dir

    # 1. Tool schemas + World view
    tool_schemas = await world.list_tools_with_schemas()
    tool_names = sorted(tool_schemas.keys())
    tools_path = conv_dir / f"{order_id}_tools.json"
    tools_path.write_text(json.dumps(tool_schemas, indent=2), encoding="utf-8")

    view_data: dict[str, Any] = {}
    if "view" in tool_schemas:
        try:
            raw_view = await world.call("view", {})
            if isinstance(raw_view, dict):
                view_data = raw_view
        except Exception as exc:
            print(f"[discovery] {order_id}: view error: {exc}")

    personas_meta = _describe_personas(view_data)
    persona_ids = [p["id"] for p in personas_meta]
    print(f"[discovery] {order_id}: {len(tool_names)} tools, personas={persona_ids}")

    # 2. Policy pages
    policies: list[dict[str, Any]] = []
    if "policy_list" in tool_schemas and "policy_read" in tool_schemas:
        try:
            plist = await world.call("policy_list", {})
            pages = plist.get("pages", []) if isinstance(plist, dict) else (plist if isinstance(plist, list) else [])
            for page in pages:
                page_id = page.get("id") if isinstance(page, dict) else str(page)
                if not page_id:
                    continue
                content = await world.call("policy_read", {"page_id": page_id})
                policies.append({"page": page, "content": content})
        except Exception as exc:
            print(f"[discovery] {order_id}: policy read error: {exc}")

    # 3. Read-only practice-world schema probe (never fails discovery if skipped)
    tool_samples: dict[str, Any] = {}
    for sample_key in ("inbox", "evidence", "components", "connectors", "mechanisms"):
        if sample_key in view_data and view_data[sample_key]:
            tool_samples[f"view.{sample_key}"] = view_data[sample_key]

    for safe_tool in _probe_safe_zero_arg_tools(tool_schemas)[:6]:
        try:
            sample = await world.call(safe_tool, {})
            tool_samples[safe_tool] = sample
        except Exception:
            pass

    # 4. Adaptive Persona Interviews
    qa_log: list[dict[str, Any]] = []
    seen_q: set[tuple[str, str]] = set()
    seen_topics: set[tuple[str, str]] = set()
    max_questions = 4 if kind == "change" else 16
    run_ended_flag = False
    consecutive_same_reply = 0
    last_reply: str | None = None

    async def ask(pid: str, question: str, topic: str) -> str | None:
        nonlocal run_ended_flag, consecutive_same_reply, last_reply
        if run_ended_flag or len(qa_log) >= max_questions or pid not in persona_ids:
            return None
        q_clean = question.strip()[:450]
        t_clean = topic.strip().lower()
        if not q_clean or (pid, q_clean) in seen_q or (pid, t_clean) in seen_topics:
            return None
        seen_q.add((pid, q_clean))
        seen_topics.add((pid, t_clean))
        try:
            res = await world.call("ask_person", {"persona_id": pid, "question": q_clean})
            reply_text = res.get("reply") if isinstance(res, dict) else str(res)
            reply_str = str(reply_text)
            if reply_str == last_reply:
                consecutive_same_reply += 1
            else:
                consecutive_same_reply = 0
                last_reply = reply_str
            entry = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "run_id": run_id,
                "order_id": order_id,
                "kind": kind,
                "persona_id": pid,
                "topic": topic,
                "question": q_clean,
                "reply": reply_text,
            }
            qa_log.append(entry)
            print(f"[discovery] Q({pid}) [{topic}]: {reply_str[:95]}")
            return reply_str
        except Exception as exc:
            if "run_ended" in str(exc).lower():
                run_ended_flag = True
                print(f"[discovery] {order_id}: stopping early (run ended)")
            else:
                print(f"[discovery] Q({pid}) failed: {exc}")
            return None

    if "ask_person" in tool_schemas and persona_ids:
        if gateway and (gateway.openai_base_url or gateway.anthropic_base_url) and gateway.api_key:
            # Round 1 + adaptive follow-ups planned by LLM
            for rnd in range(1, 2 if kind == "change" else 3):
                if run_ended_flag or consecutive_same_reply >= 3 or len(qa_log) >= max_questions:
                    break
                remaining = max_questions - len(qa_log)
                batch_limit = min(remaining, 4 if kind == "change" else (10 if rnd == 1 else 6))
                sys_prompt = (
                    "You are a technical business analyst interviewing client staff via ask_person.\n"
                    "Goal: uncover EVERY hidden rule, threshold (exact currency/cents, days, inclusive vs exclusive bounds), "
                    "approval channel name, human escalation rule, special customer-segment rules (e.g. office/VIP), "
                    "non-customer/scheduled/late-change events, prompt-injection rule, tool argument details, and policy contradictions.\n"
                    "CRITICAL RULES:\n"
                    "- Tailor each question to THAT persona's exact role and prior answers.\n"
                    "- If a persona deflected ('Ask me about anything specific', 'What would you like to know?') or mentioned a segment/event "
                    "(e.g. 'office customers', 'Monday deliveries', 'late packing list'), ask a CONCRETE follow-up about that exact thing!\n"
                    "- NEVER ask a persona the same topic or rephrase a question they already answered.\n"
                    "- Ask ONE specific, short question per entry (<= 400 chars).\n"
                    "Return JSON: {\"questions\": [{\"persona_id\": \"...\", \"topic\": \"...\", \"question\": \"...\"}]}"
                )
                usr_prompt = json.dumps(
                    {
                        "order_kind": kind,
                        "client_name": client_name,
                        "request_text": request_text,
                        "personas": personas_meta,
                        "tool_names": tool_names,
                        "policies": policies,
                        "already_asked": [{"persona_id": q["persona_id"], "topic": q["topic"], "question": q["question"], "reply": q["reply"]} for q in qa_log],
                        "round": rnd,
                        "max_questions_this_batch": batch_limit,
                    },
                    default=str,
                )[:14000]
                try:
                    planned, _ = await gateway.chat_json(
                        role="discovery",
                        system_prompt=sys_prompt,
                        user_prompt=usr_prompt,
                        run_id=run_id,
                        product_id=order_id,
                        order_id=order_id,
                        stage="discover",
                        max_tokens=1800,
                        reserve_ratio=0.35,
                    )
                    items = planned.get("questions") or []
                    if not items:
                        break
                    for item in items[:batch_limit]:
                        if run_ended_flag or consecutive_same_reply >= 3:
                            break
                        if isinstance(item, dict) and item.get("persona_id") and item.get("question"):
                            await ask(str(item["persona_id"]), str(item["question"]), str(item.get("topic") or f"round_{rnd}"))
                except Exception as exc:
                    print(f"[discovery] LLM question planner fallback ({exc})")
                    break

        # Deterministic coverage safety net if LLM produced few/no questions
        if not run_ended_flag and consecutive_same_reply < 3 and len(qa_log) < (2 if kind == "change" else 6):
            for idx, (topic, q_text) in enumerate(CORE_INTERVIEW_TOPICS):
                if run_ended_flag or consecutive_same_reply >= 3 or len(qa_log) >= max_questions:
                    break
                pid = persona_ids[idx % len(persona_ids)]
                if kind == "change":
                    q_text = f"For this change ({request_text[:150]}): {q_text}"
                await ask(pid, q_text, topic)

    # Persist conversation log to top-level conversations/
    log_path = conv_dir / f"{order_id}.jsonl"
    mode = "a" if kind == "change" and log_path.exists() else "w"
    with open(log_path, mode, encoding="utf-8") as fh:
        for entry in qa_log:
            fh.write(json.dumps(entry) + "\n")

    return {
        "order_id": order_id,
        "run_id": run_id,
        "client_name": client_name,
        "kind": kind,
        "personas": persona_ids,
        "personas_meta": personas_meta,
        "tools": tool_names,
        "tool_schemas": tool_schemas,
        "tool_samples": tool_samples,
        "view": view_data,
        "policies": policies,
        "qa_log": qa_log,
        "conversation_log_path": str(log_path),
    }

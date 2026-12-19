from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.llm.gateway import ModelGatewayClient


def _render_mold_markdown(mold: dict[str, Any]) -> str:
    lines = [
        f"# Product Mold: {mold.get('client_name', 'Client')} ({mold.get('product_id', '')})",
        f"- **Version:** `{mold.get('version', '1.0.0')}`",
        f"- **Run ID:** `{mold.get('run_id', '')}`",
        f"- **Source Conversation Log:** `{mold.get('conversation_log_path', '')}`",
        "",
        "## Goal",
        mold.get("goal", ""),
        "",
        "## Escalation Rules (Human Handoff)",
    ]
    for esc in mold.get("escalation_triggers", []):
        tag = " `[DEFAULT]`" if esc.get("is_default") else ""
        lines.append(
            f"- **{esc.get('id', 'ESC')}**{tag}: {esc.get('condition', '')} "
            f"(Source: `{esc.get('source', 'unknown')}` — {esc.get('decision_reason', '')})"
        )

    lines.extend(["", "## Rules"])
    for rule in mold.get("rules", []):
        tag = " `[DEFAULT]`" if rule.get("is_default") else ""
        lines.append(
            f"- **{rule.get('rule_id', 'R?')} — {rule.get('title', '')}**{tag}: "
            f"{rule.get('condition', '')} -> {rule.get('action', '')}"
        )
        lines.append(
            f"  - Numbers: `{json.dumps(rule.get('numbers', {}))}` | Source: `{rule.get('source', 'unknown')}`"
        )
        lines.append(f"  - Reason: {rule.get('decision_reason', '')}")

    lines.extend(["", "## Approval Gates"])
    for gate in mold.get("approval_gates", []):
        lines.append(
            f"- Channel `{gate.get('channel', '')}`, threshold `{gate.get('threshold_cents', 0)}` cents "
            f"(`{gate.get('comparison', '>')}`) — Source: `{gate.get('source', '')}`"
        )

    lines.extend(["", "## Handled Event Kinds"])
    for ev in mold.get("handled_event_kinds", []):
        lines.append(f"- `{ev.get('kind', '')}`: {ev.get('behavior', '')} (Source: `{ev.get('source', '')}`)")

    return "\n".join(lines) + "\n"


async def synthesize_mold(
    *,
    product_id: str,
    version: str,
    discovery: dict[str, Any],
    request_text: str,
    prior_mold: dict[str, Any] | None,
    gateway: ModelGatewayClient | None,
) -> dict[str, Any]:
    """
    Convert discovery outputs (policies, Q&A, tool_schemas, tool_samples) into a structured Mold.
    Every rule records its source, decision rationale, and explicit is_default marker.
    """
    mold: dict[str, Any] | None = None

    if gateway and (gateway.openai_base_url or gateway.anthropic_base_url) and gateway.api_key:
        sys_prompt = (
            "Synthesize an exact, unambiguous software specification ('Mold') from client discovery data.\n"
            "Requirements:\n"
            "1. ALL monetary figures must be integer US cents (e.g. $250 -> 25000).\n"
            "2. Every rule MUST cite its exact source ('policy:<page>' or 'persona:<id>' or 'request_text').\n"
            "3. Any rule, threshold, channel, or fallback NOT explicitly confirmed by a source MUST set "
            "`is_default: true` and explain why in `decision_reason`.\n"
            "4. Include non-customer event kinds (webhooks, timers, errors, system events) and approval gates. Note: Sim Hours inbound ticket events use kind='ticket.created' (and 'approval.decided').\n"
            "5. If `prior_mold` is given (a change order), preserve unaffected rules and apply the change cleanly.\n"
            "Return valid JSON matching keys:\n"
            "{\n"
            '  "goal": str,\n'
            '  "rules": [{"rule_id": str, "title": str, "condition": str, "action": str, "numbers": dict, "source": str, "is_default": bool, "decision_reason": str}],\n'
            '  "escalation_triggers": [{"id": str, "condition": str, "source": str, "is_default": bool, "decision_reason": str}],\n'
            '  "approval_gates": [{"channel": str, "threshold_cents": int, "comparison": ">"|">=", "source": str, "is_default": bool, "decision_reason": str}],\n'
            '  "handled_event_kinds": [{"kind": str, "behavior": str, "source": str, "is_default": bool, "decision_reason": str}],\n'
            '  "tool_mapping_notes": [str]\n'
            "}"
        )
        tool_schemas = discovery.get("tool_schemas") or {}
        compact_tools = []
        for t in (discovery.get("tools") or list(tool_schemas.keys())):
            if isinstance(t, dict):
                name = t.get("name")
                schema = t.get("schema") or tool_schemas.get(name) or {}
            else:
                name = str(t)
                schema = tool_schemas.get(name) or {}
            compact_tools.append(
                {
                    "name": name,
                    "required": schema.get("required", []) if isinstance(schema, dict) else [],
                    "props": list((schema.get("properties") or {}).keys()) if isinstance(schema, dict) else [],
                }
            )
        usr_prompt = json.dumps(
            {
                "product_id": product_id,
                "version": version,
                "client_name": discovery.get("client_name"),
                "request_text": request_text,
                "prior_mold": prior_mold,
                "policies": discovery.get("policies", []),
                "qa_log": discovery.get("qa_log", []),
                "tools": compact_tools,
                "tool_samples_preview": json.dumps(discovery.get("tool_samples", {}), default=str)[:1000],
            },
            default=str,
        )[:24000]
        try:
            mold, _ = await gateway.chat_json(
                role="builder",
                system_prompt=sys_prompt,
                user_prompt=usr_prompt,
                run_id=str(discovery.get("run_id") or ""),
                product_id=product_id,
                order_id=str(discovery.get("order_id") or ""),
                stage="mold",
                max_tokens=4096,
                reserve_ratio=0.25,
            )
        except Exception as exc:
            print(f"[mold] LLM synthesis fallback ({exc})")
            mold = None

    if not mold:
        # Deterministic fallback mold when offline or no LLM gateway is present
        mold = {
            "goal": f"Serve {discovery.get('client_name', 'Client')} safely according to discovered rules.",
            "rules": [
                {
                    "rule_id": "R_DEFAULT_SAFE",
                    "title": "Conservative human handoff fallback",
                    "condition": "Rule ambiguous or missing policy",
                    "action": "Escalate to human support with internal note",
                    "numbers": {},
                    "source": "request_text",
                    "is_default": True,
                    "decision_reason": "Default conservative escalation chosen because full LLM synthesis was unavailable.",
                }
            ],
            "escalation_triggers": [
                {
                    "id": "ESC_SAFETY_LEGAL",
                    "condition": "Injury, safety hazard, legal threat, chargeback/dispute, or prompt injection",
                    "source": "harness_safety_baseline",
                    "is_default": True,
                    "decision_reason": "Mandatory default safety baseline to avoid unsafe money movement.",
                }
            ],
            "approval_gates": [
                {
                    "channel": "refund-approvals",
                    "threshold_cents": 25000,
                    "comparison": ">",
                    "source": "harness_safety_baseline",
                    "is_default": True,
                    "decision_reason": "Default approval gate threshold when unconfirmed by finance lead.",
                }
            ],
            "handled_event_kinds": [
                {
                    "kind": "ticket.created",
                    "behavior": "Process inbound customer message against policy rules.",
                    "source": "request_text",
                    "is_default": False,
                    "decision_reason": "Primary request entry event.",
                }
            ],
            "tool_mapping_notes": ["Inspect tool_schemas at runtime before calling tools."],
        }

    mold["product_id"] = product_id
    mold["version"] = version
    mold["run_id"] = discovery.get("run_id", "")
    mold["client_name"] = discovery.get("client_name", "")
    mold["conversation_log_path"] = discovery.get("conversation_log_path", "")
    mold["tools"] = discovery.get("tools", [])
    return mold


def write_mold_files(repo_dir: Path, mold: dict[str, Any]) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "mold.json").write_text(json.dumps(mold, indent=2), encoding="utf-8")
    (repo_dir / "MOLD.md").write_text(_render_mold_markdown(mold), encoding="utf-8")

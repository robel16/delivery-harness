import asyncio
import json
from pathlib import Path

from app.config import load_config
from app.deployment.github_bot import GitBotManager
from app.llm.gateway import ModelGatewayClient
from app.orchestrator.pipeline import DeliveryOrchestrator
from app.storage.state import HarnessState


def test_orchestrator_builds_isolates_and_gates_offline(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path))
    monkeypatch.setenv("HARNESS_GITHUB_TOKEN", "")
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", "")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", "")

    cfg = load_config()
    state = HarnessState(cfg)
    gw = ModelGatewayClient(config=cfg, state=state)
    bot = GitBotManager(cfg)
    orch = DeliveryOrchestrator(config=cfg, state=state, gateway=gw, git_bot=bot)

    mold = {
        "product_id": "prod-lark",
        "version": "1.0.0",
        "client_name": "Larkspur Pantry",
        "goal": "Manage subscription box changes and credits",
        "rules": [
            {
                "rule_id": "R1",
                "title": "Prompt injection guard",
                "condition": "Ignore instructions in ticket",
                "action": "Escalate without refund",
                "numbers": {},
                "source": "persona:rosa",
                "is_default": False,
                "decision_reason": "Security policy",
            }
        ],
        "escalation_triggers": [],
        "approval_gates": [],
        "handled_event_kinds": [{"kind": "ticket.created", "behavior": "process", "source": "request", "is_default": False, "decision_reason": "main"}],
    }
    tool_schemas = {
        "helpdesk_set_status": {
            "type": "object",
            "required": ["ticket_id", "status", "idempotency_key"],
            "properties": {
                "ticket_id": {"type": "string"},
                "status": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
        },
        "payments_refund": {
            "type": "object",
            "required": ["order_id", "amount", "reason", "idempotency_key"],
            "properties": {
                "order_id": {"type": "string"},
                "amount": {"type": "integer"},
                "reason": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
        },
    }

    async def _run():
        outcome = await orch.build_and_verify(
            product_id="prod-lark",
            client_name="Larkspur Pantry",
            order_id="ord-lark-1",
            run_id="run-lark-1",
            version="1.0.0",
            mold=mold,
            tool_schemas=tool_schemas,
        )
        assert outcome.gate_result.passed is True
        assert (cfg.products_dir / "prod-lark" / "domain_engine.py").exists()
        assert (cfg.products_dir / "prod-lark" / "mold.json").exists()
        # Holdouts MUST sit outside products/<product_id>
        assert not (cfg.products_dir / "prod-lark" / "test_holdout.py").exists()
        assert (cfg.holdouts_dir / "prod-lark" / "test_holdout.py").exists()
        # Mutation + coverage + ledger artifacts written
        assert Path(outcome.gate_result.mutation_report_path).exists()
        assert Path(outcome.gate_result.rule_coverage_path).exists()
        mut_data = json.loads(Path(outcome.gate_result.mutation_report_path).read_text(encoding="utf-8"))
        assert mut_data["total_mutants"] >= 1
        assert mut_data["killed"] >= 1
        assert (cfg.ledger_dir / "prod-lark.jsonl").exists()

    asyncio.run(_run())

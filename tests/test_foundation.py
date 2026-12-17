import asyncio
import base64
import hashlib
import hmac
import time

from app.agents.app_shell import extract_cents_from_record
from app.config import load_config
from app.factory.auth import verify_standard_webhooks
from app.llm.gateway import ModelGatewayClient, _strip_fences_and_parse
from app.storage.state import HarnessState, OrderRecord


def test_app_shell_and_json_helpers():
    assert extract_cents_from_record({"amount_cents": 1250}) == 1250
    assert extract_cents_from_record({"amount": "12.50"}) == 1250
    parsed = _strip_fences_and_parse('Here is JSON:\n```json\n{"ok": true}\n```\nTrailing {ignored}')
    assert parsed == {"ok": True}


def test_standard_webhooks_whsec_verification():
    raw_secret = b"0123456789abcdef0123456789abcdef"
    whsec = "whsec_" + base64.b64encode(raw_secret).decode("ascii")
    body = b'{"tool":"describe"}'
    ts = str(int(time.time()))
    wh_id = "msg_test_123"
    signed = f"{wh_id}.{ts}.".encode("utf-8") + body
    sig_b64 = base64.b64encode(hmac.new(raw_secret, signed, hashlib.sha256).digest()).decode("ascii")

    ok, _ = verify_standard_webhooks(wh_id, ts, f"v1,{sig_b64}", body, whsec)
    assert ok is True

    bad, _ = verify_standard_webhooks(wh_id, ts, "v1,AAAA", body, whsec)
    assert bad is False

    stale_ts = str(int(time.time()) - 600)
    stale_signed = f"{wh_id}.{stale_ts}.".encode("utf-8") + body
    stale_sig = base64.b64encode(hmac.new(raw_secret, stale_signed, hashlib.sha256).digest()).decode("ascii")
    stale_ok, _ = verify_standard_webhooks(wh_id, stale_ts, f"v1,{stale_sig}", body, whsec)
    assert stale_ok is False


def test_sqlite_state_persists_across_restarts(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path))
    cfg = load_config()
    s1 = HarnessState(cfg)

    async def _seed():
        rec = OrderRecord(
            order_id="ord-1",
            run_id="run-1",
            kind="new_product",
            product_id="prod-1",
            client_name="Larkspur Pantry",
            request_text="Build subscription desk",
            world={"mcp_url": "https://world.example/mcp"},
            virtual_now="2026-12-18T09:00:00Z",
        )
        _, is_new = await s1.register_order(rec)
        assert is_new is True
        s1.save_order(rec, {"accepted": True, "product_id": "prod-1", "message": "ok"})
        s1.save_delivery("req-99", "prod-1", {"request_id": "req-99", "status": "handled"})
        s1.save_active_version("prod-1", "1.0.0", repo_url="https://github.com/bot/repo", commit_sha="a" * 40)
        s1.record_ledger(
            run_id="run-1",
            product_id="prod-1",
            order_id="ord-1",
            stage="implement",
            model="test-model",
            prompt_tokens=100,
            completion_tokens=50,
            cost_usd=0.0125,
            duration_ms=250,
            commit_sha="a" * 40,
            issue_number=1,
        )

    asyncio.run(_seed())

    # Simulate container restart with a fresh HarnessState instance
    s2 = HarnessState(cfg)
    assert "ord-1" in s2.orders
    assert s2.deliveries["req-99"]["status"] == "handled"
    assert s2.active_versions["prod-1"] == "1.0.0"
    assert abs(s2.spend_usd - 0.0125) < 1e-9
    assert (cfg.ledger_dir / "prod-1.jsonl").exists()

    # Same order_id with SAME run_id must be idempotent, while DIFFERENT run_id must start fresh
    async def _check_runs():
        same_rec, is_new_same = await s2.register_order(
            OrderRecord(
                order_id="ord-1",
                run_id="run-1",
                kind="new_product",
                product_id="prod-ignored",
                client_name="Larkspur Pantry",
                request_text="dup",
                world={},
                virtual_now="2026-12-18T09:00:00Z",
            )
        )
        assert is_new_same is False
        assert same_rec.product_id == "prod-1"

        new_rec, is_new_diff = await s2.register_order(
            OrderRecord(
                order_id="ord-1",
                run_id="run-2",
                kind="new_product",
                product_id="prod-2",
                client_name="Larkspur Pantry",
                request_text="second attempt",
                world={},
                virtual_now="2026-12-18T09:00:00Z",
            )
        )
        assert is_new_diff is True
        assert new_rec.run_id == "run-2"
        assert "ord-1" not in s2.order_responses

    asyncio.run(_check_runs())


def test_gateway_selects_distinct_builder_and_examiner(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path))
    cfg = load_config()
    state = HarnessState(cfg)
    gw = ModelGatewayClient(
        config=cfg,
        state=state,
        order_gateway={"models": ["claude-sonnet-4-5", "gpt-4.1", "gemini-2.5-flash"], "budget_usd": 1.0},
    )

    async def _check():
        b = await gw.select_model("builder")
        e = await gw.select_model("examiner")
        x = await gw.select_model("extractor")
        assert b != e
        assert x == "gemini-2.5-flash"
        assert gw.can_spend() is True

    asyncio.run(_check())

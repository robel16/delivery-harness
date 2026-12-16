import asyncio
import json

from app.config import load_config
from app.deployment.manager import DeploymentManager, LiveSlot
from app.storage.state import HarnessState
from app.traffic.channel import TrafficChannel


class _FakeSlotApp:
    def __init__(self, version: str, delay_s: float = 0.0) -> None:
        self.version = version
        self.delay_s = delay_s
        self.calls: list[str] = []

    async def handle_delivery(self, kind: str, virtual_now: str, payload: dict) -> dict:
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        self.calls.append(kind)
        return {"status": "handled", "summary": f"served by {self.version}"}


def test_blue_green_zero_drop_and_idempotent_deliver(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path))
    cfg = load_config()
    state = HarnessState(cfg)
    deployer = DeploymentManager(state=state, config=cfg)
    traffic = TrafficChannel(state=state, deployer=deployer, config=cfg, delivery_timeout_s=1.0)

    async def _run():
        app_v1 = _FakeSlotApp("1.0.0", delay_s=0.15)
        app_v2 = _FakeSlotApp("1.1.0", delay_s=0.01)

        await deployer._activate_slot(LiveSlot(product_id="p1", version="1.0.0", app=app_v1))

        # Start an in-flight v1 call
        t_v1 = asyncio.create_task(
            traffic.handle_deliver(
                product_id="p1",
                request_id="req-1",
                kind="ticket.created",
                virtual_now="2026-12-18T10:00:00Z",
                payload={"a": 1},
            )
        )
        await asyncio.sleep(0.03)

        # Hot-swap to v2 while req-1 is mid-flight
        await deployer._activate_slot(LiveSlot(product_id="p1", version="1.1.0", app=app_v2))

        res1 = await t_v1
        res2 = await traffic.handle_deliver(
            product_id="p1",
            request_id="req-2",
            kind="ticket.created",
            virtual_now="2026-12-18T10:00:05Z",
            payload={"a": 2},
        )
        # Re-deliver req-1 -> must return cached v1 result without calling v2
        res1_dup = await traffic.handle_deliver(
            product_id="p1",
            request_id="req-1",
            kind="ticket.created",
            virtual_now="2026-12-18T10:00:06Z",
            payload={"a": 1},
        )

        assert res1["served_by_version"] == "1.0.0"
        assert res2["served_by_version"] == "1.1.0"
        assert res1_dup == res1
        assert len(app_v1.calls) == 1
        assert len(app_v2.calls) == 1

        log_file = cfg.deliveries_dir / "unknown-run_p1.jsonl"
        lines = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        assert len(lines) == 2

    asyncio.run(_run())


def test_slow_delivery_returns_deferred_within_deadline(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path))
    cfg = load_config()
    state = HarnessState(cfg)
    deployer = DeploymentManager(state=state, config=cfg)
    traffic = TrafficChannel(state=state, deployer=deployer, config=cfg, delivery_timeout_s=0.1)

    async def _run():
        slow_app = _FakeSlotApp("1.0.0", delay_s=0.5)
        await deployer._activate_slot(LiveSlot(product_id="p-slow", version="1.0.0", app=slow_app))
        res = await traffic.handle_deliver(
            product_id="p-slow",
            request_id="req-slow-1",
            kind="ticket.created",
            virtual_now="2026-12-18T10:00:00Z",
            payload={},
        )
        assert res["status"] == "deferred"
        assert res["served_by_version"] == "1.0.0"
        await asyncio.sleep(0.55)  # allow bg completion before tmp cleanup

    asyncio.run(_run())

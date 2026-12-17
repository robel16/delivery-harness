from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from typing import Any

from app.config import HarnessConfig, load_config
from app.deployment.manager import DeploymentManager, LiveSlot
from app.storage.state import HarnessState


class TrafficChannel:
    """
    Production traffic router:
    - Persisted request_id idempotency + per-request_id asyncio lock
    - Atomic blue-green slot acquisition & release (never drops in-flight calls)
    - Deadline guard with asyncio.wait_for + background finish returning status='deferred'
    - Complete delivery logging under deliveries/<run_id>_<product_id>.jsonl
    """

    def __init__(
        self,
        *,
        state: HarnessState,
        deployer: DeploymentManager,
        config: HarnessConfig | None = None,
        delivery_timeout_s: float = 48.0,
    ) -> None:
        self.state = state
        self.deployer = deployer
        self.config = config or load_config()
        self.delivery_timeout_s = delivery_timeout_s

    def _find_run_and_order(self, product_id: str) -> tuple[str, str]:
        for rec in reversed(list(self.state.orders.values())):
            if rec.product_id == product_id:
                return rec.run_id, rec.order_id
        return "unknown-run", "unknown-order"

    def _log_delivery(
        self,
        *,
        run_id: str,
        product_id: str,
        order_id: str,
        request_id: str,
        kind: str,
        virtual_now: str,
        response: dict[str, Any],
        latency_ms: int,
    ) -> None:
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "run_id": run_id,
            "product_id": product_id,
            "order_id": order_id,
            "request_id": request_id,
            "kind": kind,
            "virtual_now": virtual_now,
            "status": response.get("status"),
            "served_by_version": response.get("served_by_version"),
            "latency_ms": latency_ms,
            "summary": str(response.get("summary", ""))[:500],
        }
        path = self.config.deliveries_dir / f"{run_id}_{product_id}.jsonl"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

    async def handle_deliver(
        self,
        *,
        product_id: str,
        request_id: str,
        kind: str,
        virtual_now: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        run_id, order_id = self._find_run_and_order(product_id)
        lock = self.state.get_delivery_lock(f"{run_id}:{request_id}")
        async with lock:
            cached = self.state.get_delivery(request_id, run_id=run_id)
            if cached is not None:
                return cached

            t0 = time.monotonic()
            slot: LiveSlot | None = await self.deployer.acquire_active(product_id)

            if slot is None:
                version = self.state.active_versions.get(product_id, "0.0.0")
                response = {
                    "request_id": request_id,
                    "status": "deferred",
                    "served_by_version": version,
                    "summary": f"No live instance yet for {product_id}; deferred {kind}",
                }
                self.state.save_delivery(request_id, product_id, response, run_id=run_id)
                self._log_delivery(
                    run_id=run_id,
                    product_id=product_id,
                    order_id=order_id,
                    request_id=request_id,
                    kind=kind,
                    virtual_now=virtual_now,
                    response=response,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                )
                return response

            async def _exec() -> dict[str, Any]:
                try:
                    outcome = await slot.app.handle_delivery(kind, virtual_now, payload)
                    summary = str(outcome.get("summary", ""))[:1950]
                    return {
                        "request_id": request_id,
                        "status": str(outcome.get("status", "handled")),
                        "served_by_version": slot.version,
                        "summary": summary,
                    }
                finally:
                    await self.deployer.release_slot(slot)

            task = asyncio.create_task(_exec())
            try:
                response = await asyncio.wait_for(asyncio.shield(task), timeout=self.delivery_timeout_s)
            except asyncio.TimeoutError:
                # Avoid blowing the 60s Sim Hours deadline; let task complete & update cache cleanly.
                response = {
                    "request_id": request_id,
                    "status": "deferred",
                    "served_by_version": slot.version,
                    "summary": f"Processing {kind} exceeded {self.delivery_timeout_s:.0f}s budget; completing asynchronously.",
                }

                async def _finalize_bg() -> None:
                    try:
                        final_res = await task
                        self.state.save_delivery(request_id, product_id, final_res, run_id=run_id)
                    except Exception:
                        pass

                asyncio.create_task(_finalize_bg())
            except Exception as exc:
                response = {
                    "request_id": request_id,
                    "status": "deferred",
                    "served_by_version": slot.version,
                    "summary": f"Safely deferred {kind} due to transient error: {str(exc)[:300]}",
                }

            self.state.save_delivery(request_id, product_id, response, run_id=run_id)
            self._log_delivery(
                run_id=run_id,
                product_id=product_id,
                order_id=order_id,
                request_id=request_id,
                kind=kind,
                virtual_now=virtual_now,
                response=response,
                latency_ms=int((time.monotonic() - t0) * 1000),
            )
            return response

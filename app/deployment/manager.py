from __future__ import annotations

import asyncio
import importlib.util
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.agents.app_shell import ProductContext, ProductRuntimeState
from app.agents.halden_trail import HaldenTrailApp
from app.config import HarnessConfig, load_config
from app.discovery.world_client import WorldClient
from app.llm.gateway import ModelGatewayClient
from app.storage.state import HarnessState


class DynamicProductRunner:
    """Runs any Builder-generated domain_engine.py wrapped inside ProductContext + ProductRuntimeState."""

    def __init__(
        self,
        *,
        product_id: str,
        version: str,
        engine_path: Path,
        app_world: WorldClient,
        tool_schemas: dict[str, Any],
        mold: dict[str, Any],
        state_db_path: Path,
        llm_client: ModelGatewayClient | None = None,
    ) -> None:
        self.product_id = product_id
        self.version = version
        self.app_world = app_world
        self.engine_path = engine_path
        self.runtime_state = ProductRuntimeState(state_db_path)
        self.ctx = ProductContext(
            product_id=product_id,
            version=version,
            world=app_world,
            tool_schemas=tool_schemas,
            mold=mold,
            state=self.runtime_state,
            llm_client=llm_client,
        )
        self._engine_mod = self._load_engine()

    def _load_engine(self) -> Any:
        parent = str(self.engine_path.parent)
        if parent not in sys.path:
            sys.path.insert(0, parent)
        mod_name = f"prod_{self.product_id.replace('-', '_')}_{self.version.replace('.', '_')}"
        spec = importlib.util.spec_from_file_location(mod_name, str(self.engine_path))
        if not spec or not spec.loader:
            raise RuntimeError(f"Failed to load {self.engine_path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod

    async def health_check(self) -> bool:
        return hasattr(self._engine_mod, "handle_event")

    async def handle_delivery(self, kind: str, virtual_now: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._engine_mod.handle_event(self.ctx, kind, virtual_now, payload)


@dataclass
class LiveSlot:
    product_id: str
    version: str
    app: Any
    repo_url: str | None = None
    commit_sha: str | None = None
    in_flight: int = 0
    healthy: bool = True


class DeploymentManager:
    """Manages zero-downtime blue-green product versions with atomic route flipping & in-flight draining."""

    def __init__(self, state: HarnessState | None = None, config: HarnessConfig | None = None) -> None:
        self.config = config or load_config()
        self.state = state
        self._switch_lock = asyncio.Lock()
        self.slots: dict[str, dict[str, LiveSlot]] = {}  # product_id -> {version -> LiveSlot}
        self.active_version: dict[str, str] = {}
        self.live_apps: dict[str, Any] = {}  # compatibility view: product_id -> current active app

    async def deploy_halden_trail(
        self,
        product_id: str,
        version: str,
        app_mcp_url: str,
        app_token: str,
        tool_schemas: dict[str, Any] | None = None,
        holiday_mode: bool = False,
        repo_url: str | None = None,
        commit_sha: str | None = None,
    ) -> LiveSlot:
        existing_app = self.live_apps.get(product_id)
        prior_pending = dict(existing_app.pending_approvals) if isinstance(existing_app, HaldenTrailApp) else None
        prior_executed = set(existing_app.executed_approvals) if isinstance(existing_app, HaldenTrailApp) else None
        existing_schemas = dict(existing_app.tool_schemas) if isinstance(existing_app, HaldenTrailApp) else None

        app_client = WorldClient(app_mcp_url, app_token)
        app_instance = HaldenTrailApp(
            product_id=product_id,
            version=version,
            app_client=app_client,
            tool_schemas=tool_schemas or existing_schemas,
            holiday_mode=holiday_mode,
            pending_approvals=prior_pending,
            executed_approvals=prior_executed,
        )
        return await self._activate_slot(
            LiveSlot(
                product_id=product_id,
                version=version,
                app=app_instance,
                repo_url=repo_url,
                commit_sha=commit_sha,
            )
        )

    async def deploy_generated_product(
        self,
        *,
        product_id: str,
        version: str,
        engine_path: Path,
        app_mcp_url: str,
        app_token: str,
        tool_schemas: dict[str, Any],
        mold: dict[str, Any],
        llm_client: ModelGatewayClient | None = None,
        repo_url: str | None = None,
        commit_sha: str | None = None,
    ) -> LiveSlot:
        app_world = WorldClient(app_mcp_url, app_token)
        state_db = self.config.products_dir / product_id / "product_state.db"
        runner = DynamicProductRunner(
            product_id=product_id,
            version=version,
            engine_path=engine_path,
            app_world=app_world,
            tool_schemas=tool_schemas,
            mold=mold,
            state_db_path=state_db,
            llm_client=llm_client,
        )
        if not await runner.health_check():
            raise RuntimeError(f"Health check failed for {product_id}@{version}")
        return await self._activate_slot(
            LiveSlot(
                product_id=product_id,
                version=version,
                app=runner,
                repo_url=repo_url,
                commit_sha=commit_sha,
            )
        )

    async def _activate_slot(self, new_slot: LiveSlot) -> LiveSlot:
        old_slot: LiveSlot | None = None
        async with self._switch_lock:
            pid = new_slot.product_id
            prev_ver = self.active_version.get(pid)
            if prev_ver and pid in self.slots:
                old_slot = self.slots[pid].get(prev_ver)
            self.slots.setdefault(pid, {})[new_slot.version] = new_slot
            self.active_version[pid] = new_slot.version
            self.live_apps[pid] = new_slot.app
            if self.state:
                self.state.save_active_version(
                    pid,
                    new_slot.version,
                    repo_url=new_slot.repo_url,
                    commit_sha=new_slot.commit_sha,
                )

        if old_slot and old_slot.version != new_slot.version:
            asyncio.create_task(self._drain_old_slot(old_slot))
        return new_slot

    async def _drain_old_slot(self, old_slot: LiveSlot, max_wait_s: float = 30.0) -> None:
        elapsed = 0.0
        while old_slot.in_flight > 0 and elapsed < max_wait_s:
            await asyncio.sleep(0.25)
            elapsed += 0.25
        # Keep slot reference briefly for rollback visibility; close world pool only after idle
        world = getattr(old_slot.app, "app_world", None) or getattr(old_slot.app, "app", None)
        if isinstance(world, WorldClient):
            await world.close()

    async def acquire_active(self, product_id: str) -> LiveSlot | None:
        async with self._switch_lock:
            ver = self.active_version.get(product_id)
            if ver and product_id in self.slots and ver in self.slots[product_id]:
                slot = self.slots[product_id][ver]
                slot.in_flight += 1
                return slot
            return None

    async def release_slot(self, slot: LiveSlot | None) -> None:
        if slot is None:
            return
        async with self._switch_lock:
            slot.in_flight = max(0, slot.in_flight - 1)

    async def rollback(self, product_id: str, target_version: str | None) -> bool:
        if not target_version:
            return False
        async with self._switch_lock:
            slot = (self.slots.get(product_id) or {}).get(target_version)
            if not slot:
                return False
            self.active_version[product_id] = target_version
            self.live_apps[product_id] = slot.app
            if self.state:
                self.state.save_active_version(
                    product_id,
                    target_version,
                    repo_url=slot.repo_url,
                    commit_sha=slot.commit_sha,
                )
            return True

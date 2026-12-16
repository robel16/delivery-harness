from typing import Any

from app.agents.halden_trail import HaldenTrailApp
from app.discovery.world_client import WorldClient


class DeploymentManager:
    """Manages live app versions per product with zero-downtime blue-green switching."""

    def __init__(self):
        self.live_apps: dict[str, HaldenTrailApp] = {}

    def deploy_halden_trail(
        self,
        product_id: str,
        version: str,
        world: dict[str, Any],
        model_gateway: dict[str, Any] | None = None,
        tool_schemas: dict[str, Any] | None = None,
    ) -> HaldenTrailApp:
        app_client = WorldClient(mcp_url=world["mcp_url"], token=world["app_token"])
        old_app = self.live_apps.get(product_id)
        resolved_schemas = tool_schemas or (old_app.tool_schemas if old_app else None)
        new_app = HaldenTrailApp(
            app_client=app_client,
            version=version,
            model_gateway=model_gateway,
            tool_schemas=resolved_schemas,
        )

        # Blue-green state handoff: preserve pending & executed approvals across versions
        if old_app is not None:
            new_app.pending_approvals.update(old_app.pending_approvals)
            new_app.executed_approvals.update(old_app.executed_approvals)

        # Atomic switch
        self.live_apps[product_id] = new_app
        return new_app

    def get_live(self, product_id: str) -> HaldenTrailApp | None:
        return self.live_apps.get(product_id)
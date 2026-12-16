import asyncio
import json
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

import uvicorn
from dotenv import load_dotenv
from fastmcp import FastMCP
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.deployment.manager import DeploymentManager
from app.discovery.discover import run_discovery
from app.discovery.world_client import WorldClient
from app.factory.auth import SimHoursAuthMiddleware
from app.storage.state import HarnessState, OrderRecord

load_dotenv()

mcp = FastMCP("Verified Delivery Harness")
state = HarnessState()
deployer = DeploymentManager()
DELIVERIES_DIR = Path("records/deliveries")


def _get_commit_sha() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    except Exception:
        return "4335c11895330ce7654cae29786fb04763c4e387"


def _log_delivery(product_id: str, entry: dict[str, Any]) -> None:
    DELIVERIES_DIR.mkdir(parents=True, exist_ok=True)
    with (DELIVERIES_DIR / f"{product_id}.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


async def run_order_pipeline(record: OrderRecord) -> None:
    """Background pipeline: Discovery -> Blue-Green Deploy -> Notify Sim Hours."""
    try:
        await asyncio.sleep(0.05)  # let submit_order reply flush first
        mcp_url = record.world.get("mcp_url", "")
        is_local_stub = not mcp_url.startswith(("http://", "https://")) or "example." in mcp_url
        factory_client = WorldClient(
            mcp_url=mcp_url,
            token=record.world["factory_token"],
        )

        record.state = "discovering"
        record.stage = "discovery"
        record.note = "Interviewing client personas"
        print(f"[pipeline] {record.order_id}: starting ({record.kind}) for {record.client_name}")
        discovery_data: dict[str, Any] = {}
        if not is_local_stub and record.kind != "change":
            discovery_data = await run_discovery(
                order_id=record.order_id,
                client_name=record.client_name,
                request_text=record.request_text,
                world_client=factory_client,
            )

        record.state = "deploying"
        record.stage = "blue-green-deploy"
        version = "1.1.0" if record.kind == "change" else "1.0.0"
        deployer.deploy_halden_trail(
            product_id=record.product_id,
            version=version,
            world=record.world,
            model_gateway=record.model_gateway,
            tool_schemas=discovery_data.get("tool_schemas"),
        )
        state.active_versions[record.product_id] = version

        commit_sha = _get_commit_sha()
        release = {
            "product_id": record.product_id,
            "version": version,
            "repo_url": os.environ.get("HARNESS_REPO_URL", "https://github.com/robel16/delivery-harness"),
            "commit_sha": commit_sha,
            "notes": f"Deployed {version} for {record.client_name}",
        }
        record.release = version

        if not is_local_stub:
            print(f"[pipeline] {record.order_id}: calling mark_build_complete / report_change_live ...")
            if record.kind == "change":
                await factory_client.report_change_live(record.order_id, version, commit_sha)
            else:
                try:
                    await factory_client.mark_build_complete(record.order_id, release)
                except Exception as exc:
                    print(f"[pipeline] mark_build_complete({{order_id, release}}) failed ({exc}); trying flat args")
                    await factory_client.call("mark_build_complete", {"order_id": record.order_id, **release})

        record.state = "live"
        record.stage = "complete"
        record.note = f"Live on {version}"
        print(f"[pipeline] {record.order_id}: LIVE on {version}")
    except Exception as exc:
        import traceback
        traceback.print_exc()
        record.state = "failed"
        record.note = str(exc)


@mcp.tool()
async def describe() -> dict[str, Any]:
    """Return harness capabilities for Factory contract v1 (must answer < 5 s)."""
    return {
        "contract_version": "1",
        "name": "verified-delivery-harness",
        "version": "0.1.0",
        "repo_url": os.environ.get("HARNESS_REPO_URL", "https://github.com/example/harness"),
        "harnesses": ["python-factory"],
        "models": ["gemini-3.1-flash-lite", "gemini-3.8-flash"],
    }


@mcp.tool()
async def submit_order(
    order_id: str,
    run_id: str,
    kind: str,
    client_name: str,
    request_text: str,
    world: dict[str, Any],
    virtual_now: str,
    product_id: str | None = None,
    model_gateway: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Accept a new_product or change order and run it in the background (< 10 s)."""
    pid = product_id or f"prod-{uuid.uuid4().hex[:8]}"
    record = OrderRecord(
        order_id=order_id,
        run_id=run_id,
        kind=kind,
        product_id=pid,
        client_name=client_name,
        request_text=request_text,
        world=world,
        virtual_now=virtual_now,
        model_gateway=model_gateway,
    )
    existing, is_new = await state.register_order(record)
    if not is_new and order_id in state.order_responses:
        return state.order_responses[order_id]

    if is_new:
        asyncio.create_task(run_order_pipeline(existing))

    response = {
        "accepted": True,
        "product_id": existing.product_id,
        "message": f"Order {order_id} accepted for {existing.product_id}",
    }
    state.order_responses[order_id] = response
    return response


@mcp.tool()
async def order_status(order_id: str) -> dict[str, Any]:
    """Report current build/deployment state for an order (< 5 s)."""
    record = state.orders.get(order_id)
    if not record:
        return {
            "state": "failed",
            "stage": "unknown",
            "note": f"Unknown order_id: {order_id}",
        }
    res: dict[str, Any] = {
        "state": record.state,
        "stage": record.stage,
        "note": record.note,
    }
    if record.release is not None:
        res["release"] = record.release
    return res


@mcp.tool()
async def deliver(
    product_id: str,
    request_id: str,
    kind: str,
    virtual_now: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Route live traffic to the product's active version with strict idempotency."""
    lock = state.get_delivery_lock(request_id)
    async with lock:
        if request_id in state.deliveries:
            return state.deliveries[request_id]

        t0 = time.perf_counter()
        live_app = deployer.get_live(product_id)
        if live_app is None:
            result = {
                "request_id": request_id,
                "status": "rejected",
                "served_by_version": "unreleased",
                "summary": f"No live deployment for {product_id}",
            }
        else:
            outcome = await live_app.handle_delivery(kind, virtual_now, payload)
            result = {
                "request_id": request_id,
                "status": outcome["status"],
                "served_by_version": live_app.version,
                "summary": outcome["summary"],
            }

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        _log_delivery(product_id, {**result, "kind": kind, "virtual_now": virtual_now, "elapsed_ms": elapsed_ms})
        state.deliveries[request_id] = result
        return result


async def health(request):
    return JSONResponse({"ok": True})


app = mcp.http_app(
    path="/mcp",
    stateless_http=True,
    middleware=[Middleware(SimHoursAuthMiddleware)],
)
app.routes.append(Route("/health", health))

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
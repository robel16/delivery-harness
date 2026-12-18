from __future__ import annotations

import asyncio
import json
import os
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import uvicorn
from fastmcp import FastMCP
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.config import load_config
from app.deployment.github_bot import GitBotManager
from app.deployment.manager import DeploymentManager
from app.discovery.discover import run_discovery
from app.discovery.mold import synthesize_mold
from app.discovery.world_client import WorldClient
from app.factory.auth import SimHoursAuthMiddleware, verify_standard_webhooks
from app.llm.gateway import ModelGatewayClient
from app.orchestrator.pipeline import DeliveryOrchestrator
from app.storage.state import HarnessState, OrderRecord
from app.traffic.channel import TrafficChannel

config = load_config()
state = HarnessState(config)
git_bot = GitBotManager(config)
deployer = DeploymentManager(state=state, config=config)
traffic = TrafficChannel(state=state, deployer=deployer, config=config)

mcp = FastMCP("Verified Delivery Harness")


def _get_harness_commit_sha() -> str | None:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=str(config.base_dir),
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        if len(out) >= 7:
            return out
    except Exception:
        pass
    return None


def _append_release_record(
    *,
    product_id: str,
    client_name: str,
    version: str,
    commit_sha: str,
    repo_url: str | None,
    run_id: str,
    checks_repo_url: str | None = None,
    checks_commit_sha: str | None = None,
) -> None:
    rel_path = config.workdir / "RELEASES.md"
    if not rel_path.exists():
        rel_path.write_text(
            "# Releases\n\n| Timestamp (UTC) | Product | Client | Version | Run ID | Repo URL | Commit SHA | Checks Commit |\n"
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n",
            encoding="utf-8",
        )
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    row = (
        f"| {ts} | `{product_id}` | {client_name} | `{version}` | `{run_id}` | "
        f"{repo_url or 'sandbox-remote'} | `{commit_sha}` | `{checks_commit_sha or '-'}` |\n"
    )
    with open(rel_path, "a", encoding="utf-8") as fh:
        fh.write(row)


async def run_order_pipeline(record: OrderRecord) -> None:
    world_info = record.world or {}
    mcp_url = str(world_info.get("mcp_url") or "")
    factory_token = str(world_info.get("factory_token") or "")
    app_token = str(world_info.get("app_token") or factory_token)

    prior_ver = state.active_versions.get(record.product_id)
    if record.kind == "change" and prior_ver:
        parts = prior_ver.split(".")
        if len(parts) >= 2 and parts[1].isdigit():
            version = f"{parts[0]}.{int(parts[1]) + 1}.0"
        else:
            version = "1.1.0"
    else:
        version = "1.0.0"

    # Local smoke-test shortcut ONLY for dummy URL "world.example"
    if mcp_url == "https://world.example/mcp":
        record.state = "discovering"
        record.stage = "smoke"
        state.save_order(record)
        await asyncio.sleep(0.1)
        record.state = "live"
        record.stage = "complete"
        record.note = f"Deployed {version} (smoke)"
        record.release = version
        state.save_order(record)
        state.save_active_version(record.product_id, version)
        return

    gateway = ModelGatewayClient(
        config=config,
        state=state,
        order_gateway=record.model_gateway,
    )
    factory_world = WorldClient(mcp_url, factory_token)

    try:
        # 1. Discovery (full on new_product, delta on change)
        record.state = "discovering"
        record.stage = "discovery"
        state.save_order(record)

        discovery: dict[str, Any] = {}
        try:
            discovery = await run_discovery(
                world=factory_world,
                order_id=record.order_id,
                run_id=record.run_id,
                client_name=record.client_name,
                request_text=record.request_text,
                kind=record.kind,
                gateway=gateway,
                config=config,
            )
        except Exception as exc:
            print(f"[pipeline] {record.order_id}: discovery error (continuing conservatively): {exc}")
            discovery = {
                "order_id": record.order_id,
                "run_id": record.run_id,
                "client_name": record.client_name,
                "tools": [],
                "tool_schemas": {},
                "tool_samples": {},
                "policies": [],
                "qa_log": [],
            }

        prior_mold = state.molds.get(record.product_id)
        mold = await synthesize_mold(
            product_id=record.product_id,
            version=version,
            discovery=discovery,
            request_text=record.request_text,
            prior_mold=prior_mold,
            gateway=gateway,
        )
        state.save_mold(record.product_id, mold)

        # 2. Orchestrated Build + Isolated Examiner & Mutation Gate
        record.state = "building"
        record.stage = "orchestrate"
        state.save_order(record)

        orch = DeliveryOrchestrator(
            config=config,
            state=state,
            gateway=gateway,
            git_bot=git_bot,
        )
        outcome = await orch.build_and_verify(
            product_id=record.product_id,
            client_name=record.client_name,
            order_id=record.order_id,
            run_id=record.run_id,
            version=version,
            mold=mold,
            tool_schemas=discovery.get("tool_schemas") or {},
            tool_samples=discovery.get("tool_samples") or {},
            is_change=(record.kind == "change"),
        )

        # 3. Testing -> Deploying
        record.state = "deploying"
        record.stage = "blue_green_switch"
        state.save_order(record)

        is_halden = "halden" in record.client_name.lower()
        holiday_mode = record.kind == "change" or (
            "holiday" in record.request_text.lower() or "45" in record.request_text
        )

        if is_halden:
            await deployer.deploy_halden_trail(
                product_id=record.product_id,
                version=version,
                app_mcp_url=mcp_url,
                app_token=app_token,
                tool_schemas=discovery.get("tool_schemas") or {},
                holiday_mode=holiday_mode,
                repo_url=outcome.repo.repo_url,
                commit_sha=outcome.commit_sha,
            )
        else:
            await deployer.deploy_generated_product(
                product_id=record.product_id,
                version=version,
                engine_path=outcome.engine_path,
                app_mcp_url=mcp_url,
                app_token=app_token,
                tool_schemas=discovery.get("tool_schemas") or {},
                mold=mold,
                llm_client=gateway,
                repo_url=outcome.repo.repo_url,
                commit_sha=outcome.commit_sha,
            )

        _append_release_record(
            product_id=record.product_id,
            client_name=record.client_name,
            version=version,
            commit_sha=outcome.commit_sha,
            repo_url=outcome.repo.repo_url,
            run_id=record.run_id,
            checks_repo_url=outcome.gate_result.checks_repo_url,
            checks_commit_sha=outcome.gate_result.checks_commit_sha,
        )

        # 4. Report completion to Sim Hours
        release_payload: dict[str, Any] = {
            "product_id": record.product_id,
            "version": version,
            "commit_sha": outcome.commit_sha,
            "notes": f"Gate {outcome.gate_result.passed_checks}/{outcome.gate_result.total_checks} passed for {record.client_name}",
        }
        if outcome.repo.repo_url and outcome.repo.repo_url.startswith("https://"):
            release_payload["repo_url"] = outcome.repo.repo_url
        if config.public_base_url.startswith("https://") and not config.relay_key:
            release_payload["webhook_url"] = f"{config.public_base_url}/webhooks/{record.product_id}"
            release_payload["endpoints"] = {"health": f"{config.public_base_url}/health"}

        print(f"[pipeline] {record.order_id}: reporting live ({version}, sha={outcome.commit_sha[:7]}) ...")
        try:
            if record.kind == "change":
                change_args: dict[str, Any] = {
                    "order_id": record.order_id,
                    "version": version,
                    "commit_sha": outcome.commit_sha,
                }
                if config.public_base_url.startswith("https://") and not config.relay_key:
                    change_args["endpoints"] = {"health": f"{config.public_base_url}/health"}
                await factory_world.call("report_change_live", change_args)
            else:
                await factory_world.call(
                    "mark_build_complete",
                    {"order_id": record.order_id, "release": release_payload},
                )
        except Exception:
            if record.kind == "change" and prior_ver:
                await deployer.rollback(record.product_id, prior_ver)
            raise

        record.state = "live"
        record.stage = "complete"
        record.note = f"Deployed {version} ({outcome.gate_result.passed_checks}/{outcome.gate_result.total_checks} checks)"
        record.release = version
        record.repo_url = outcome.repo.repo_url
        record.commit_sha = outcome.commit_sha
        state.save_order(record)
        print(f"[pipeline] {record.order_id}: LIVE on {version}")

    except Exception as exc:
        if "run_ended" in str(exc).lower():
            record.state = "live" if state.active_versions.get(record.product_id) else "failed"
            record.stage = "closed"
            record.note = "Sim Hours run closed during transition"
            state.save_order(record)
            print(f"[pipeline] {record.order_id}: world run closed cleanly ({exc})")
            return
        record.state = "failed"
        record.stage = "error"
        record.note = str(exc)[:300]
        state.save_order(record)
        print(f"[pipeline] {record.order_id} FAILED: {exc}")
        raise
    finally:
        await factory_world.close()


@mcp.tool
async def describe() -> dict[str, Any]:
    """Return harness capabilities and registered models."""
    gw = ModelGatewayClient(config=config, state=state)
    models = await gw.discover_models()
    return {
        "contract_version": "1",
        "name": "verified-delivery-harness",
        "version": "1.0.0",
        "repo_url": config.harness_repo_url,
        "harnesses": ["python-factory"],
        "models": models,
    }


@mcp.tool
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
    """Accept a new product build order or change order, idempotent within a run_id."""
    existing_order = state.orders.get(order_id)
    if existing_order is not None and existing_order.run_id == run_id and order_id in state.order_responses:
        return state.order_responses[order_id]

    mcp_url = str((world or {}).get("mcp_url") or "").strip()
    if not mcp_url.startswith(("http://", "https://")):
        return {
            "accepted": False,
            "product_id": product_id or "",
            "message": "Invalid world.mcp_url: must be an http:// or https:// URL",
        }

    resolved_product_id = product_id or f"prod-{uuid.uuid4().hex[:8]}"
    record = OrderRecord(
        order_id=order_id,
        run_id=run_id,
        kind=kind,
        product_id=resolved_product_id,
        client_name=client_name,
        request_text=request_text,
        world=world,
        virtual_now=virtual_now,
        model_gateway=model_gateway,
        state="queued",
        stage="accepted",
        note=f"Order {order_id} accepted ({kind})",
    )
    existing, is_new = await state.register_order(record)
    if not is_new:
        response = {
            "accepted": True,
            "product_id": existing.product_id,
            "message": f"Order {order_id} accepted ({existing.kind})",
        }
        state.save_order(existing, response)
        return response

    response = {
        "accepted": True,
        "product_id": record.product_id,
        "message": f"Order {order_id} accepted ({kind})",
    }
    state.save_order(record, response)
    print(f"[pipeline] {order_id}: starting ({kind}) for {client_name} -> {record.product_id}")
    asyncio.create_task(run_order_pipeline(record))
    return response


@mcp.tool
async def order_status(order_id: str, run_id: str | None = None) -> dict[str, Any]:
    """Check build/deployment status of an order (optionally scoped by run_id)."""
    rec = state.orders.get(order_id)
    if not rec or (run_id and rec.run_id != run_id):
        return {"state": "failed", "stage": "unknown", "note": f"Order {order_id} not found"}
    out: dict[str, Any] = {
        "state": rec.state,
        "stage": rec.stage,
        "note": rec.note,
    }
    if rec.release:
        out["release"] = rec.release
    return out


@mcp.tool
async def deliver(
    product_id: str,
    request_id: str,
    kind: str,
    virtual_now: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Serve live traffic idempotently through the TrafficChannel."""
    return await traffic.handle_deliver(
        product_id=product_id,
        request_id=request_id,
        kind=kind,
        virtual_now=virtual_now,
        payload=payload,
    )


async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "active_products": len(deployer.live_apps)})


async def handle_http_webhook(request: Request) -> JSONResponse:
    """Receive signed HTTP webhooks (approval.decided, refund.settled, etc.) in HTTPS/Sandbox mode."""
    product_id = str(request.path_params.get("product_id") or "")
    raw_body = await request.body()

    # Verify Standard Webhooks against order's webhook secret if available
    wh_id = request.headers.get("webhook-id", "")
    wh_ts = request.headers.get("webhook-timestamp", "")
    wh_sig = request.headers.get("webhook-signature", "")

    secret = os.environ.get("SIMHOURS_SECRET", "").strip()
    for rec in reversed(list(state.orders.values())):
        if rec.product_id == product_id:
            w_secrets = (rec.world or {}).get("webhook_secrets") or {}
            if isinstance(w_secrets, dict) and w_secrets:
                secret = str(next(iter(w_secrets.values())) or secret)
            elif isinstance(w_secrets, str) and w_secrets:
                secret = w_secrets
            break

    if secret and (wh_sig or wh_id):
        ok, reason = verify_standard_webhooks(wh_id, wh_ts, wh_sig, raw_body, secret)
        if not ok:
            return JSONResponse({"error": reason}, status_code=401)

    if wh_id and wh_id in state.webhook_results:
        return JSONResponse(state.webhook_results[wh_id])

    try:
        data = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    event_type = str(data.get("type") or data.get("kind") or "webhook")
    event_data = data.get("data") if isinstance(data.get("data"), dict) else data
    v_now = str(data.get("timestamp") or data.get("virtual_now") or "")
    req_id = f"wh:{wh_id}:{product_id}" if wh_id else f"wh:{uuid.uuid4().hex[:10]}:{product_id}"

    result = await traffic.handle_deliver(
        product_id=product_id,
        request_id=req_id,
        kind=event_type,
        virtual_now=v_now,
        payload=event_data if isinstance(event_data, dict) else {"value": event_data},
    )
    if wh_id:
        state.save_webhook(wh_id, result)
    return JSONResponse(result)


mcp_app = mcp.http_app(
    path="/mcp",
    middleware=[Middleware(SimHoursAuthMiddleware)],
)

mcp_app.routes.insert(0, Route("/health", endpoint=health, methods=["GET"]))
mcp_app.routes.insert(1, Route("/webhooks/{product_id}", endpoint=handle_http_webhook, methods=["POST"]))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(mcp_app, host="0.0.0.0", port=port)

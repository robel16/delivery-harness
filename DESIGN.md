# Verified Delivery Harness — Architecture & Design

## 1. Front Door & Transport ([`app/factory/`](app/factory/server.py))
- Exposes the 4 `factory@1.0.0` MCP tools over Streamable HTTP (`/mcp`) and outbound Relay ([`relay.py`](app/factory/relay.py)):
  - `describe`: returns contract version `"1"`, harness list (`["python-factory"]`), and discovered gateway models.
  - `submit_order`: idempotent on `order_id` (backed by SQLite WAL in [`state.py`](app/storage/state.py)), spawns `run_order_pipeline` asynchronously and answers `< 10s`.
  - `order_status`: reports live lifecycle state (`queued -> discovering -> building -> testing -> deploying -> live`).
  - `deliver`: routes live requests through [`TrafficChannel`](app/traffic/channel.py).
- **Auth ([`auth.py`](app/factory/auth.py)):** verifies Standard Webhooks (`webhook-id`, `webhook-timestamp`, `webhook-signature: v1,<b64>` with `whsec_` decoding and 300s skew check) as well as legacy Bearer + HMAC for smoke tests.
- **Webhooks:** `/webhooks/{product_id}` verifies Standard Webhooks signatures and routes events into `TrafficChannel` with the same deduplication and logging as `deliver`.

## 2. Discovery & The Mold ([`app/discovery/`](app/discovery/discover.py))
- **Pooled World Client ([`world_client.py`](app/discovery/world_client.py)):** reuses a single authenticated MCP session (reducing per-call overhead), isolates concurrent failures via `_reset_session(failed_client)`, and selectively retries only transient failures (503/network), never retrying `invalid_args`/`unknown_tool`/`run_ended`/`run_diverged`.
- **Adaptive Interview + Read-Only Schema Probe (`discover.py`):** calls `view()`, `list_tools_with_schemas()`, reads all `policy_list`/`policy_read` pages, probes safe read-only tools to observe real payload keys/units before codegen, and conducts single-topic, topic-deduplicated interviews logged per `order_id` in `conversations/`.
- **Mold Synthesis ([`mold.py`](app/discovery/mold.py)):** compiles policies, Q&A, and observed tool schemas into `mold.json` + `MOLD.md` (saved in both `products/<product_id>/` and tracked [`molds/`](molds/)). Every rule carries its `source` (`policy:...` or `persona:...`), `decision_reason`, and an explicit `is_default` marker.

## 3. Orchestrated Stages & Model Routing ([`app/orchestrator/`](app/orchestrator/pipeline.py), [`app/llm/`](app/llm/gateway.py))
- Stages: `analyse` → `plan` → `implement` → `evaluate` (with up to 2 sanitized `repair` loops).
- Every stage opens an issue and makes a commit citing `#<issue>` and `run:<run_id>` via [`GitBotManager`](app/deployment/github_bot.py), recording token counts, cost, duration, and commit SHAs in SQLite + `ledger/<product_id>.jsonl`.
- **Routing:** lightweight model (`openai/gpt-4o-mini` / `flash` / `mini`) for `discovery`/`extractor`; primary coding model (`openai/gpt-4.1-mini` / `sonnet` / `gpt-4.1`) for `builder`; an intentionally distinct model/family (`anthropic/claude-haiku-5.5`) for `examiner` so builder blind spots are not echoed by the gate.
- **Deterministic Shell vs Narrow Extractor ([`app_shell.py`](app/agents/app_shell.py)):** arithmetic uses integer US cents (`Decimal`-parsed), `ProductContext.fetch_order` + `ProductContext.order_cents` handle heterogeneous tool/line schemas deterministically, dates use ISO deltas, and prompt-injection checks run before any payment call.

## 4. Isolated Checks & Gate ([`app/verification/`](app/verification/examiner.py))
- **Where Checks Live:** Holdout suites (`test_holdout.py`, `scenarios.json`, `scenarios_<version>.json`) are generated and executed in `$SIMHOURS_WORKDIR/holdouts/<product_id>` (physically separated from `products/<product_id>`) and pushed by `robel-delivery-bot` to dedicated public **`-checks`** repositories separate from the product code repos (named in [`RELEASES.md`](RELEASES.md)):
  - `https://github.com/robel-delivery-bot/contract-check-shop-prod-15715151-01a282bc-dfe-checks`
  - `https://github.com/robel-delivery-bot/contract-check-shop-prod-0b554751-01a282e9-34f-checks`
  - `https://github.com/robel-delivery-bot/larkspur-pantry-prod-eaf00f44-01a28d29-f05-checks`
  - `https://github.com/robel-delivery-bot/larkspur-pantry-prod-e232b8b2-01a28e83-5ad-checks`
  - `https://github.com/robel-delivery-bot/larkspur-pantry-prod-f1cc38b0-01a28f25-2cd-checks`
  - `https://github.com/robel-delivery-bot/larkspur-pantry-prod-e0dd378c-01a28f67-388-checks`
  - `https://github.com/robel-delivery-bot/larkspur-pantry-prod-f000f112-01a2915d-176-checks`
  - `https://github.com/robel-delivery-bot/larkspur-pantry-prod-25939f56-01a2918e-b8b-checks`
- **Examiner (`IsolatedExaminer`):** reads ONLY `mold.json` + `tool_schemas` (never `domain_engine.py`), caches scenarios per `(product_id, version)`, tests every rule and safety trigger (running money-moving cases `k=3` times for determinism), and evaluates 5 syntactic mutants via [`mutants.py`](app/verification/mutants.py), saving coverage and mutation audits under [`verification/`](verification/).
- Only sanitized `{failed_case_ids, sanitized_summary}` feeds back to `repair`.

## 5. Deployment, Traffic & Change-Over ([`app/deployment/manager.py`](app/deployment/manager.py), [`app/traffic/channel.py`](app/traffic/channel.py))
- Shared SQLite WAL (`product_state.db`) persists `pending_approvals` and `executed_approvals` across versions; `executed_approvals` is written **only after** `call_tool` succeeds.
- On change orders (`kind="change"`), delta discovery updates the Mold, builds & gates the new version, verifies slot health, atomically flips `active_version[product_id]` under `_switch_lock`, drains in-flight requests on the old slot cleanly, and calls `report_change_live`.
- `TrafficChannel` enforces per-`request_id` locks + SQLite persistence, enforces a `48s` `asyncio.wait_for` deadline returning `status="deferred"` (with async completion) rather than timing out, and logs every delivery under `deliveries/`.

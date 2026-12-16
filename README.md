# Verified Delivery Harness

A contract-compliant software delivery harness built for **Sim Hours** (`factory@1.0.0`). It receives build and change orders over MCP (HTTPS or Relay), interviews client personas and probes read-only schemas during discovery, synthesizes a traceable `Mold`, generates a deterministic product engine under an isolated Examiner + Mutation Gate, commits/pushes code under the harness's bot GitHub identity, and serves live traffic with zero-downtime blue-green switching.

## Quick Start

### 1. Local Virtualenv
```bash
python -m venv .venv
./.venv/Scripts/python.exe -m pip install -r requirements.txt
```

### 2. Run Unit & Contract Tests
```bash
./.venv/Scripts/pytest.exe -v
```

### 3. Run Front Door
- **HTTPS / Sandbox HTTP Server** (listens on `0.0.0.0:$PORT`):
  ```bash
  ./.venv/Scripts/python.exe -m app.factory.server
  ```
- **Local Relay Worker** (connects outbound to Sim Hours via `SIMHOURS_RELAY_KEY`):
  ```bash
  ./.venv/Scripts/python.exe -m app.factory.relay
  ```

### 4. Build & Run OCI Container (`linux/amd64`)
```bash
docker build --platform linux/amd64 -t delivery-harness:latest .
docker run --rm -p 8000:8000 -e PORT=8000 -e SANDBOX_NO_AUTH=1 delivery-harness:latest
```

## Registered Harnesses & Models
- **Harness:** `python-factory` (`app/orchestrator/pipeline.py`, `app/agents/app_shell.py`, `app/deployment/manager.py`)
- **Models:** Dynamically discovered from `model_gateway` / `SIMHOURS_MODEL_OPENAI_BASE_URL` / `OPENAI_BASE_URL` via `ModelGatewayClient.discover_models()` (default local fallback: `EXTRACTOR_MODEL=gemini-2.5-flash`). Distinct models are routed to `builder` vs `examiner` whenever multiple models are available.

## Attribution & Ownership
- All harness modules under `app/` (`factory/`, `discovery/`, `llm/`, `orchestrator/`, `verification/`, `deployment/`, `traffic/`, `storage/`, `agents/`) were written for this Week 2 harness using FastMCP, FastAPI, Starlette, Pydantic, httpx, Tenacity, and the OpenAI Python SDK.
- Client product repositories are created and pushed autonomously by the harness under its dedicated bot identity (`HARNESS_GITHUB_OWNER=robel-delivery-bot`) or `SIMHOURS_GIT_REMOTE` inside the sandbox.

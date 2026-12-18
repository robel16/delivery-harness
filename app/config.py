from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def get_workdir() -> Path:
    raw = os.environ.get("SIMHOURS_WORKDIR", "").strip()
    path = Path(raw) if raw else BASE_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


@dataclass
class HarnessConfig:
    base_dir: Path
    workdir: Path
    port: int
    simhours_secret: str
    relay_url: str
    relay_key: str
    public_base_url: str
    harness_repo_url: str
    github_token: str
    github_owner: str
    github_email: str
    git_remote: str
    model_openai_base_url: str
    model_anthropic_base_url: str
    model_api_key: str
    budget_usd: float | None
    per_run_budget_usd: float | None
    budget_window_start: str
    fallback_openai_base_url: str
    fallback_openai_api_key: str
    extractor_model: str

    @property
    def is_sandbox(self) -> bool:
        return bool(self.git_remote or os.environ.get("SIMHOURS_WORKDIR"))

    @property
    def products_dir(self) -> Path:
        d = self.workdir / "products"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def holdouts_dir(self) -> Path:
        d = self.workdir / "holdouts"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def conversations_dir(self) -> Path:
        d = self.workdir / "conversations"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def deliveries_dir(self) -> Path:
        d = self.workdir / "deliveries"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def ledger_dir(self) -> Path:
        d = self.workdir / "ledger"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def verification_dir(self) -> Path:
        d = self.workdir / "verification"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def state_db_path(self) -> Path:
        return self.workdir / "harness_state.db"


def load_config() -> HarnessConfig:
    workdir = get_workdir()
    budget_raw = os.environ.get("SIMHOURS_BUDGET_USD", "").strip() or os.environ.get("TOTAL_BUDGET_USD", "").strip()
    budget_usd: float | None = None
    if budget_raw:
        try:
            budget_usd = float(budget_raw)
        except ValueError:
            budget_usd = None

    per_run_raw = os.environ.get("PER_RUN_BUDGET_USD", "").strip()
    per_run_budget_usd: float | None = None
    if per_run_raw:
        try:
            per_run_budget_usd = float(per_run_raw)
        except ValueError:
            per_run_budget_usd = None

    return HarnessConfig(
        base_dir=BASE_DIR,
        workdir=workdir,
        port=int(os.environ.get("PORT", "8000")),
        simhours_secret=os.environ.get("SIMHOURS_SECRET", "").strip(),
        relay_url=os.environ.get("SIMHOURS_RELAY_URL", "https://simhours.10academy.org/api/mcp/relay").strip(),
        relay_key=os.environ.get("SIMHOURS_RELAY_KEY", "").strip(),
        public_base_url=os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/"),
        harness_repo_url=os.environ.get("HARNESS_REPO_URL", "https://github.com/robel16/delivery-harness").strip(),
        github_token=os.environ.get("HARNESS_GITHUB_TOKEN", "").strip(),
        github_owner=os.environ.get("HARNESS_GITHUB_OWNER", "").strip(),
        github_email=os.environ.get("HARNESS_GITHUB_EMAIL", "").strip(),
        git_remote=os.environ.get("SIMHOURS_GIT_REMOTE", "").strip(),
        model_openai_base_url=os.environ.get("SIMHOURS_MODEL_OPENAI_BASE_URL", "").strip(),
        model_anthropic_base_url=os.environ.get("SIMHOURS_MODEL_ANTHROPIC_BASE_URL", "").strip(),
        model_api_key=os.environ.get("SIMHOURS_MODEL_API_KEY", "").strip(),
        budget_usd=budget_usd,
        per_run_budget_usd=per_run_budget_usd,
        budget_window_start=os.environ.get("BUDGET_WINDOW_START", "").strip(),
        fallback_openai_base_url=os.environ.get("OPENAI_BASE_URL", "").strip(),
        fallback_openai_api_key=os.environ.get("OPENAI_API_KEY", "").strip(),
        extractor_model=os.environ.get("EXTRACTOR_MODEL", "gemini-2.5-flash").strip(),
    )

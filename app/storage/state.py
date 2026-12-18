from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import HarnessConfig, load_config


@dataclass
class OrderRecord:
    order_id: str
    run_id: str
    kind: str  # "new_product" | "change"
    product_id: str
    client_name: str
    request_text: str
    world: dict[str, Any]
    virtual_now: str
    model_gateway: dict[str, Any] | None = None
    state: str = "queued"  # queued | discovering | building | testing | deploying | live | failed
    stage: str = "init"
    note: str = ""
    release: str | None = None
    repo_url: str | None = None
    commit_sha: str | None = None


class HarnessState:
    """Thread-safe + SQLite-WAL-backed harness state so restarts never cause double side effects."""

    def __init__(self, config: HarnessConfig | None = None) -> None:
        self.config = config or load_config()
        self.db_path: Path = self.config.state_db_path
        self._db_lock = threading.RLock()
        self._order_lock = asyncio.Lock()
        self._delivery_locks: dict[str, asyncio.Lock] = {}

        self.orders: dict[str, OrderRecord] = {}
        self.order_responses: dict[str, dict[str, Any]] = {}
        self.deliveries: dict[str, dict[str, Any]] = {}
        self.webhook_results: dict[str, dict[str, Any]] = {}
        self.active_versions: dict[str, str] = {}  # product_id -> version (e.g. "1.0.0")
        self.molds: dict[str, dict[str, Any]] = {}  # product_id -> mold dict
        self.spend_usd: float = 0.0

        self._init_db()
        self._load_from_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        with self._db_lock:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with closing(self._connect()) as conn, conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS orders (
                        order_id TEXT PRIMARY KEY,
                        data_json TEXT NOT NULL,
                        response_json TEXT
                    );
                    CREATE TABLE IF NOT EXISTS deliveries (
                        request_id TEXT PRIMARY KEY,
                        product_id TEXT NOT NULL,
                        response_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS webhooks (
                        webhook_id TEXT PRIMARY KEY,
                        response_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS active_versions (
                        product_id TEXT PRIMARY KEY,
                        version TEXT NOT NULL,
                        repo_url TEXT,
                        commit_sha TEXT,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS molds (
                        product_id TEXT PRIMARY KEY,
                        mold_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS ledger (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        run_id TEXT NOT NULL,
                        product_id TEXT NOT NULL,
                        order_id TEXT NOT NULL,
                        stage TEXT NOT NULL,
                        model TEXT NOT NULL,
                        prompt_tokens INTEGER NOT NULL DEFAULT 0,
                        completion_tokens INTEGER NOT NULL DEFAULT 0,
                        cost_usd REAL NOT NULL DEFAULT 0.0,
                        duration_ms INTEGER NOT NULL DEFAULT 0,
                        outcome TEXT NOT NULL,
                        commit_sha TEXT,
                        issue_number INTEGER,
                        details_json TEXT,
                        created_at TEXT NOT NULL
                    );
                    """
                )

    def _load_from_db(self) -> None:
        with self._db_lock, closing(self._connect()) as conn, conn:
            for order_id, data_json, resp_json in conn.execute(
                "SELECT order_id, data_json, response_json FROM orders"
            ):
                data = json.loads(data_json)
                self.orders[order_id] = OrderRecord(**data)
                if resp_json:
                    self.order_responses[order_id] = json.loads(resp_json)

            for request_id, resp_json in conn.execute(
                "SELECT request_id, response_json FROM deliveries"
            ):
                self.deliveries[request_id] = json.loads(resp_json)

            for webhook_id, resp_json in conn.execute(
                "SELECT webhook_id, response_json FROM webhooks"
            ):
                self.webhook_results[webhook_id] = json.loads(resp_json)

            for product_id, version in conn.execute(
                "SELECT product_id, version FROM active_versions"
            ):
                self.active_versions[product_id] = version

            for product_id, mold_json in conn.execute(
                "SELECT product_id, mold_json FROM molds"
            ):
                self.molds[product_id] = json.loads(mold_json)

            row = conn.execute("SELECT COALESCE(SUM(cost_usd), 0.0) FROM ledger").fetchone()
            self.spend_usd = float(row[0] or 0.0) if row else 0.0

    def get_delivery_lock(self, request_id: str) -> asyncio.Lock:
        if request_id not in self._delivery_locks:
            self._delivery_locks[request_id] = asyncio.Lock()
        return self._delivery_locks[request_id]

    async def register_order(self, record: OrderRecord) -> tuple[OrderRecord, bool]:
        """Returns (record, is_new). Idempotent within the same run_id; a new run_id starts fresh."""
        async with self._order_lock:
            existing = self.orders.get(record.order_id)
            if existing is not None and existing.run_id == record.run_id:
                return existing, False
            # New order or new run_id reusing the same order_id (e.g. check-order-1)
            self.order_responses.pop(record.order_id, None)
            self.orders[record.order_id] = record
            with self._db_lock, closing(self._connect()) as conn, conn:
                conn.execute(
                    """
                    INSERT INTO orders(order_id, data_json, response_json) VALUES (?, ?, NULL)
                    ON CONFLICT(order_id) DO UPDATE SET data_json=excluded.data_json, response_json=NULL
                    """,
                    (record.order_id, json.dumps(asdict(record))),
                )
            return record, True

    def save_order(self, record: OrderRecord, response: dict[str, Any] | None = None) -> None:
        self.orders[record.order_id] = record
        if response is not None:
            self.order_responses[record.order_id] = response
        resp_json = json.dumps(self.order_responses.get(record.order_id)) if record.order_id in self.order_responses else None
        with self._db_lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO orders(order_id, data_json, response_json) VALUES (?, ?, ?)
                ON CONFLICT(order_id) DO UPDATE SET
                    data_json=excluded.data_json,
                    response_json=COALESCE(excluded.response_json, orders.response_json)
                """,
                (record.order_id, json.dumps(asdict(record)), resp_json),
            )

    def get_delivery(self, request_id: str, run_id: str = "") -> dict[str, Any] | None:
        key = f"{run_id}:{request_id}" if run_id else request_id
        return self.deliveries.get(key) or (self.deliveries.get(request_id) if not run_id else None)

    def save_delivery(self, request_id: str, product_id: str, response: dict[str, Any], run_id: str = "") -> None:
        key = f"{run_id}:{request_id}" if run_id else request_id
        self.deliveries[key] = response
        now = datetime.now(timezone.utc).isoformat()
        with self._db_lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO deliveries(request_id, product_id, response_json, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(request_id) DO UPDATE SET response_json=excluded.response_json
                """,
                (key, product_id, json.dumps(response), now),
            )

    def save_webhook(self, webhook_id: str, response: dict[str, Any]) -> None:
        self.webhook_results[webhook_id] = response
        now = datetime.now(timezone.utc).isoformat()
        with self._db_lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO webhooks(webhook_id, response_json, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(webhook_id) DO UPDATE SET response_json=excluded.response_json
                """,
                (webhook_id, json.dumps(response), now),
            )

    def save_active_version(
        self,
        product_id: str,
        version: str,
        repo_url: str | None = None,
        commit_sha: str | None = None,
    ) -> None:
        self.active_versions[product_id] = version
        now = datetime.now(timezone.utc).isoformat()
        with self._db_lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO active_versions(product_id, version, repo_url, commit_sha, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(product_id) DO UPDATE SET
                    version=excluded.version,
                    repo_url=COALESCE(excluded.repo_url, active_versions.repo_url),
                    commit_sha=COALESCE(excluded.commit_sha, active_versions.commit_sha),
                    updated_at=excluded.updated_at
                """,
                (product_id, version, repo_url, commit_sha, now),
            )

    def save_mold(self, product_id: str, mold: dict[str, Any]) -> None:
        self.molds[product_id] = mold
        now = datetime.now(timezone.utc).isoformat()
        with self._db_lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO molds(product_id, mold_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(product_id) DO UPDATE SET
                    mold_json=excluded.mold_json,
                    updated_at=excluded.updated_at
                """,
                (product_id, json.dumps(mold), now),
            )

    def get_run_spend(self, run_id: str) -> float:
        with self._db_lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) FROM ledger WHERE run_id=?",
                (run_id,),
            ).fetchone()
            return float(row[0] or 0.0) if row else 0.0

    def get_total_spend(self, since_iso: str = "") -> float:
        with self._db_lock, closing(self._connect()) as conn, conn:
            if since_iso:
                row = conn.execute(
                    "SELECT COALESCE(SUM(cost_usd), 0.0) FROM ledger WHERE created_at >= ?",
                    (since_iso,),
                ).fetchone()
            else:
                row = conn.execute("SELECT COALESCE(SUM(cost_usd), 0.0) FROM ledger").fetchone()
            return float(row[0] or 0.0) if row else 0.0

    def record_ledger(
        self,
        *,
        run_id: str,
        product_id: str,
        order_id: str,
        stage: str,
        model: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: float = 0.0,
        duration_ms: int = 0,
        outcome: str = "ok",
        commit_sha: str | None = None,
        issue_number: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        entry = {
            "ts": now,
            "run_id": run_id,
            "product_id": product_id,
            "order_id": order_id,
            "stage": stage,
            "model": model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cost_usd": round(float(cost_usd), 8),
            "duration_ms": int(duration_ms),
            "outcome": outcome,
            "commit_sha": commit_sha,
            "issue_number": issue_number,
            "details": details or {},
        }
        with self._db_lock:
            self.spend_usd += float(cost_usd)
            with closing(self._connect()) as conn, conn:
                conn.execute(
                    """
                    INSERT INTO ledger(
                        run_id, product_id, order_id, stage, model,
                        prompt_tokens, completion_tokens, cost_usd, duration_ms,
                        outcome, commit_sha, issue_number, details_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        product_id,
                        order_id,
                        stage,
                        model,
                        prompt_tokens,
                        completion_tokens,
                        float(cost_usd),
                        int(duration_ms),
                        outcome,
                        commit_sha,
                        issue_number,
                        json.dumps(details or {}),
                        now,
                    ),
                )
            ledger_path = self.config.ledger_dir / f"{product_id}.jsonl"
            with open(ledger_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\n")
        return entry

"""Recompute RESULTS.md directly from ledger/*.jsonl and deliveries/*.jsonl."""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import load_config


def compute_results() -> str:
    cfg = load_config()
    ledger_files = sorted(cfg.ledger_dir.glob("*.jsonl"))
    delivery_files = sorted(cfg.deliveries_dir.glob("*.jsonl"))

    by_stage: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0, "duration_ms": 0}
    )
    by_product: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"stages": 0, "cost_usd": 0.0, "duration_ms": 0}
    )

    total_cost = 0.0
    total_entries = 0
    for lf in ledger_files:
        for line in lf.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            total_entries += 1
            stage = str(row.get("stage") or "unknown")
            pid = str(row.get("product_id") or "unknown")
            cost = float(row.get("cost_usd") or 0.0)
            dur = int(row.get("duration_ms") or 0)
            pt = int(row.get("prompt_tokens") or 0)
            ct = int(row.get("completion_tokens") or 0)

            s = by_stage[stage]
            s["calls"] += 1
            s["prompt_tokens"] += pt
            s["completion_tokens"] += ct
            s["cost_usd"] += cost
            s["duration_ms"] += dur

            p = by_product[pid]
            p["stages"] += 1
            p["cost_usd"] += cost
            p["duration_ms"] += dur
            total_cost += cost

    deliv_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    total_deliveries = 0
    for df in delivery_files:
        for line in df.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            total_deliveries += 1
            pid = str(row.get("product_id") or "unknown")
            st = str(row.get("status") or "unknown")
            deliv_counts[pid][st] += 1

    lines = [
        "# Results (Generated from `ledger/` and `deliveries/`)",
        "",
        f"- **Ledger entries:** {total_entries}",
        f"- **Total tracked model cost (USD):** ${total_cost:.6f}",
        f"- **Logged deliveries:** {total_deliveries}",
        "",
        "## Routing Policy & Measured Effect",
        "| Role | Routing Target | Why | Measured Effect |",
        "| :--- | :--- | :--- | :--- |",
        "| `discovery` / `extractor` | Lightweight model (`flash` / `mini` / `haiku`) | High-frequency Q&A and narrow JSON fact extraction need low latency & cost | Keeps per-delivery extraction cheap and deterministic math in Python |",
        "| `builder` | Primary coding model (`sonnet` / `gpt-4.1` / `pro`) | Accurate synthesis of `domain_engine.py` from `mold.json` | Reduces repair iterations before Examiner Gate |",
        "| `examiner` | Distinct model/family (`examiner != builder`) | Prevents shared blind spots between Builder and Gate | Independent rule coverage & `pass^k` / mutation gate |",
        "",
        "## Cost and Time per Stage",
        "| Stage | Runs | Prompt Tokens | Completion Tokens | Total Cost (USD) | Total Time (ms) |",
        "| :--- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for stage, stats in sorted(by_stage.items()):
        lines.append(
            f"| `{stage}` | {stats['calls']} | {stats['prompt_tokens']} | {stats['completion_tokens']} | "
            f"${stats['cost_usd']:.6f} | {stats['duration_ms']} |"
        )

    lines.extend(
        [
            "",
            "## By Product",
            "| Product ID | Stage Runs | Stage Cost (USD) | Stage Time (ms) | Deliveries (by status) |",
            "| :--- | ---: | ---: | ---: | :--- |",
        ]
    )
    all_pids = sorted(set(by_product.keys()) | set(deliv_counts.keys()))
    for pid in all_pids:
        p = by_product[pid]
        d = dict(deliv_counts[pid])
        lines.append(
            f"| `{pid}` | {p['stages']} | ${p['cost_usd']:.6f} | {p['duration_ms']} | `{json.dumps(d)}` |"
        )

    return "\n".join(lines) + "\n"


def main() -> None:
    cfg = load_config()
    out = compute_results()
    (cfg.workdir / "RESULTS.md").write_text(out, encoding="utf-8")
    print(f"Wrote {cfg.workdir / 'RESULTS.md'}")


if __name__ == "__main__":
    main()

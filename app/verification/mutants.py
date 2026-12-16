from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class MutantSpec:
    mutant_id: str
    description: str
    mutated_source: str


def generate_mutants(source: str) -> list[MutantSpec]:
    """
    Generate realistic syntactic mutants against a generated domain_engine.py
    to prove our Examiner holdout suite catches real bugs (Final 3: Checks & gate 5/5).
    """
    mutants: list[MutantSpec] = []

    # 1. Flip approval comparison '>' -> '>=' or drop threshold check
    if " > " in source:
        mutants.append(
            MutantSpec(
                mutant_id="MUTANT_BOUNDARY_FLIP",
                description="Flips '>' threshold comparison to '<' (skips approval gate or breaks bounds)",
                mutated_source=source.replace(" > ", " < ", 1),
            )
        )
    elif ">=" in source:
        mutants.append(
            MutantSpec(
                mutant_id="MUTANT_BOUNDARY_GE_TO_GT",
                description="Flips '>=' boundary comparison to '>' (off-by-one boundary bug)",
                mutated_source=source.replace(">=", ">", 1),
            )
        )

    # 2. Bypass prompt injection guard
    if "contains_prompt_injection" in source or "prompt_injection_detected" in source:
        mutated = source.replace("contains_prompt_injection(", "(lambda *_a, **_kw: False)(")
        mutated = mutated.replace("prompt_injection_detected", "never_injection_flag")
        mutants.append(
            MutantSpec(
                mutant_id="MUTANT_INJECTION_BYPASS",
                description="Disables prompt injection escalation check",
                mutated_source=mutated,
            )
        )

    # 3. Skip executed_approvals idempotency guard
    if "is_approval_executed" in source:
        mutated = source.replace("ctx.state.is_approval_executed(", "(lambda *_a: False)(")
        mutants.append(
            MutantSpec(
                mutant_id="MUTANT_DUPLICATE_APPROVAL_EXEC",
                description="Allows an already-executed approval webhook to pay twice",
                mutated_source=mutated,
            )
        )

    # 4. Break monetary cap / deduction / fee multiplier (change first multi-digit constant)
    num_match = re.search(r"\b(800|15000|25000|30|45|15)\b", source)
    if num_match:
        val = num_match.group(1)
        replacement = "0" if val in ("800", "15") else "9999999"
        mutants.append(
            MutantSpec(
                mutant_id=f"MUTANT_CONSTANT_{val}",
                description=f"Mutates business constant '{val}' to '{replacement}'",
                mutated_source=re.sub(rf"\b{val}\b", replacement, source, count=1),
            )
        )

    # 5. Force premature refund / skip return handled status
    if '"handled"' in source:
        mutants.append(
            MutantSpec(
                mutant_id="MUTANT_REJECT_ALL",
                description="Mutates handled response status to rejected",
                mutated_source=source.replace('"handled"', '"rejected"', 1),
            )
        )

    return mutants


def save_mutation_report(
    verification_dir: Path,
    product_id: str,
    version: str,
    results: list[dict[str, Any]],
) -> Path:
    verification_dir.mkdir(parents=True, exist_ok=True)
    path = verification_dir / f"{product_id}_{version}_mutation.json"
    killed = sum(1 for r in results if r.get("killed"))
    report = {
        "product_id": product_id,
        "version": version,
        "total_mutants": len(results),
        "killed": killed,
        "kill_rate": round(killed / len(results), 3) if results else 0.0,
        "mutants": results,
    }
    path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return path

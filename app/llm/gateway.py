from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

import httpx
from openai import AsyncOpenAI

from app.config import HarnessConfig, load_config
from app.storage.state import HarnessState


# Fallback per-1M-token USD pricing when gateway does not return exact USD cost
DEFAULT_PRICE_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-pro": (1.25, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1": (2.00, 8.00),
    "claude-haiku-4-5": (0.80, 4.00),
    "claude-sonnet-4-5": (3.00, 15.00),
}


@dataclass
class LLMCallResult:
    text: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    duration_ms: int


def _estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    lower = model.lower()
    in_rate, out_rate = (0.50, 2.00)
    for key, rates in DEFAULT_PRICE_PER_1M.items():
        if key in lower:
            in_rate, out_rate = rates
            break
    return (prompt_tokens * in_rate + completion_tokens * out_rate) / 1_000_000.0


class ModelGatewayClient:
    """Routes LLM calls through Sim Hours gateway (or .env fallback) with role routing & budget tracking."""

    def __init__(
        self,
        config: HarnessConfig | None = None,
        state: HarnessState | None = None,
        order_gateway: dict[str, Any] | None = None,
    ) -> None:
        self.config = config or load_config()
        self.state = state
        self.order_gateway = order_gateway or {}
        self._available_models: list[str] | None = None

    @property
    def openai_base_url(self) -> str:
        return (
            str(self.order_gateway.get("openai_base_url") or "")
            or self.config.model_openai_base_url
            or self.config.fallback_openai_base_url
        ).rstrip("/")

    @property
    def anthropic_base_url(self) -> str:
        return (
            str(self.order_gateway.get("anthropic_base_url") or "")
            or self.config.model_anthropic_base_url
        ).rstrip("/")

    @property
    def api_key(self) -> str:
        return (
            str(self.order_gateway.get("api_key") or "")
            or self.config.model_api_key
            or self.config.fallback_openai_api_key
        )

    @property
    def budget_usd(self) -> float | None:
        raw = self.order_gateway.get("budget_usd")
        if raw is not None:
            try:
                return float(raw)
            except (TypeError, ValueError):
                pass
        return self.config.budget_usd

    def remaining_budget_usd(self) -> float | None:
        if self.budget_usd is None or self.state is None:
            return self.budget_usd
        return max(0.0, self.budget_usd - self.state.spend_usd)

    def can_spend(self, reserve_ratio: float = 0.0) -> bool:
        if self.budget_usd is None or self.state is None:
            return True
        return self.state.spend_usd < (self.budget_usd * (1.0 - reserve_ratio))

    async def discover_models(self) -> list[str]:
        if self._available_models is not None:
            return self._available_models

        explicit = self.order_gateway.get("models")
        if isinstance(explicit, list) and explicit:
            self._available_models = [str(m) for m in explicit]
            return self._available_models

        if self.openai_base_url and self.api_key:
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.get(
                        f"{self.openai_base_url}/models",
                        headers={"Authorization": f"Bearer {self.api_key}"},
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        items = data.get("data") or []
                        names = [str(m["id"]) for m in items if isinstance(m, dict) and m.get("id")]
                        if names:
                            self._available_models = names
                            return names
            except Exception:
                pass

        self._available_models = [self.config.extractor_model]
        return self._available_models

    async def select_model(self, role: str) -> str:
        """
        Role routing policy:
        - discovery / extractor: fast, cheap model
        - builder: capable coding model
        - examiner: MUST pick a distinct model from builder when multiple exist
        """
        models = await self.discover_models()
        if not models:
            return self.config.extractor_model

        def pick(keywords: list[str], exclude: set[str] | None = None) -> str | None:
            ex = exclude or set()
            for kw in keywords:
                for m in models:
                    if m not in ex and kw in m.lower():
                        return m
            for m in models:
                if m not in ex:
                    return m
            return None

        builder_model = (
            pick(["sonnet", "gpt-4.1", "gpt-4o", "2.5-pro", "pro"])
            or models[0]
        )
        if role == "builder":
            return builder_model
        if role == "examiner":
            builder_family = builder_model.split("-")[0].lower()
            diff_family = [m for m in models if not m.lower().startswith(builder_family)]
            if diff_family:
                return diff_family[0]
            return pick(["gpt-4.1", "2.5-pro", "flash", "mini"], exclude={builder_model}) or builder_model
        # discovery / extractor
        return pick(["flash-lite", "flash", "mini", "haiku"]) or models[0]

    async def chat_json(
        self,
        *,
        role: str,
        system_prompt: str,
        user_prompt: str,
        run_id: str = "harness",
        product_id: str = "harness",
        order_id: str = "harness",
        stage: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        reserve_ratio: float = 0.0,
    ) -> tuple[dict[str, Any], LLMCallResult]:
        if not self.can_spend(reserve_ratio=reserve_ratio):
            raise RuntimeError(
                f"Budget guard triggered (spend={self.state.spend_usd:.4f}, budget={self.budget_usd})"
            )

        model = await self.select_model(role)
        t0 = time.monotonic()

        if self.openai_base_url and self.api_key:
            client = AsyncOpenAI(base_url=self.openai_base_url, api_key=self.api_key)
            resp = await client.chat.completions.create(
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            )
            text = (resp.choices[0].message.content or "").strip()
            usage = getattr(resp, "usage", None)
            pt = int(getattr(usage, "prompt_tokens", 0) or 0)
            ct = int(getattr(usage, "completion_tokens", 0) or 0)
            explicit_cost = getattr(usage, "cost", None) if usage else None
            cost = float(explicit_cost) if explicit_cost is not None else _estimate_cost(model, pt, ct)
        elif self.anthropic_base_url and self.api_key:
            async with httpx.AsyncClient(timeout=60.0) as client:
                r = await client.post(
                    f"{self.anthropic_base_url}/v1/messages",
                    headers={
                        "x-api-key": self.api_key,
                        "anthropic-version": "2023-06-01",
                        "content-type": "application/json",
                    },
                    json={
                        "model": model,
                        "max_tokens": max_tokens,
                        "temperature": temperature,
                        "system": system_prompt,
                        "messages": [{"role": "user", "content": user_prompt}],
                    },
                )
                r.raise_for_status()
                body = r.json()
                text = "".join(
                    b.get("text", "") for b in body.get("content", []) if isinstance(b, dict)
                ).strip()
                usage = body.get("usage", {})
                pt = int(usage.get("input_tokens", 0) or 0)
                ct = int(usage.get("output_tokens", 0) or 0)
                cost = _estimate_cost(model, pt, ct)
        else:
            raise RuntimeError("No LLM gateway URL/API key configured.")

        duration_ms = int((time.monotonic() - t0) * 1000)

        # Strip markdown fences if model wrapped JSON
        cleaned = text
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip().startswith("```"):
                lines = lines[:-1]
            cleaned = "\n".join(lines).strip()

        parsed = json.loads(cleaned)
        if not isinstance(parsed, dict):
            raise ValueError(f"Expected JSON object from LLM, got {type(parsed).__name__}")

        res = LLMCallResult(
            text=text,
            model=model,
            prompt_tokens=pt,
            completion_tokens=ct,
            cost_usd=cost,
            duration_ms=duration_ms,
        )
        if self.state is not None:
            self.state.record_ledger(
                run_id=run_id,
                product_id=product_id,
                order_id=order_id,
                stage=stage or role,
                model=model,
                prompt_tokens=pt,
                completion_tokens=ct,
                cost_usd=cost,
                duration_ms=duration_ms,
                outcome="ok",
            )
        return parsed, res

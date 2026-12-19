from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any

import httpx
from openai import AsyncOpenAI

from app.config import HarnessConfig, load_config
from app.storage.state import HarnessState


DEFAULT_PRICE_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-pro": (1.25, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1": (2.00, 8.00),
    "claude-haiku-4-5": (0.80, 4.00),
    "claude-sonnet-4-5": (3.00, 15.00),
}

NON_TEXT_CHAT_TOKENS = (
    "tts",
    "image",
    "live",
    "transcribe",
    "embedding",
    "audio",
    "lyria",
    "genie",
    "nano-banana",
    "robotics",
    "aqa",
    "computer-use",
    "deep-research",
    "decision",
    "customtools",
    "-latest",
)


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


def _is_chat_model(model_id: str) -> bool:
    lower = model_id.lower()
    if lower.startswith("~") or ":batch" in lower:
        return False
    if any(tok in lower for tok in NON_TEXT_CHAT_TOKENS):
        return False
    bare = lower.removeprefix("models/")
    if "/" in bare:
        bare = bare.split("/", 1)[1]
    return bare.startswith(("gemini-", "gpt-", "claude-", "o1", "o3", "o4"))


def _strip_fences_and_parse(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    start = cleaned.find("{")
    if start != -1:
        parsed, _ = json.JSONDecoder().raw_decode(cleaned[start:])
    else:
        parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object from LLM, got {type(parsed).__name__}")
    return parsed


class ModelGatewayClient:
    """Routes LLM calls through Sim Hours gateway (or .env fallback) with role routing, retries & budget tracking."""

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
        raw = (
            str(self.order_gateway.get("openai_base_url") or "")
            or self.config.model_openai_base_url
            or self.config.fallback_openai_base_url
        ).strip().rstrip("/")
        if raw.endswith("v1."):
            raw = raw[:-1]
        return raw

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

    @property
    def per_run_budget_usd(self) -> float | None:
        return self.config.per_run_budget_usd

    def remaining_budget_usd(self, run_id: str = "") -> float | None:
        if self.budget_usd is None or self.state is None:
            return self.budget_usd
        total_used = self.state.get_total_spend(self.config.budget_window_start)
        rem_total = max(0.0, self.budget_usd - total_used)
        if run_id and self.per_run_budget_usd is not None:
            rem_run = max(0.0, self.per_run_budget_usd - self.state.get_run_spend(run_id))
            return min(rem_total, rem_run)
        return rem_total

    def can_spend(self, reserve_ratio: float = 0.0, run_id: str = "") -> bool:
        if self.state is None:
            return True
        if self.budget_usd is not None:
            total_used = self.state.get_total_spend(self.config.budget_window_start)
            if total_used >= (self.budget_usd * (1.0 - reserve_ratio)):
                return False
        if run_id and self.per_run_budget_usd is not None:
            run_used = self.state.get_run_spend(run_id)
            if run_used >= (self.per_run_budget_usd * (1.0 - reserve_ratio)):
                return False
        return True

    async def discover_models(self) -> list[str]:
        if self._available_models is not None:
            return self._available_models

        explicit = self.order_gateway.get("models")
        if isinstance(explicit, list) and explicit:
            filtered = [str(m) for m in explicit if _is_chat_model(str(m))]
            self._available_models = filtered or [str(m) for m in explicit]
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
                        names = [
                            str(m["id"])
                            for m in items
                            if isinstance(m, dict) and m.get("id") and _is_chat_model(str(m["id"]))
                        ]
                        if names:
                            # Keep preferred stable models ordered first so /models isn't dominated by experimental IDs
                            preferred_order = [
                                "claude-sonnet",
                                "gpt-4.1",
                                "gpt-4o",
                                "gemini-2.5-flash",
                                "gemini-2.5-pro",
                                "gemini-3-flash",
                                "gemini-2.5-flash-lite",
                                "claude-haiku",
                                "gpt-4o-mini",
                            ]
                            ordered: list[str] = []
                            for pref in preferred_order:
                                for n in names:
                                    if pref in n.lower() and n not in ordered:
                                        ordered.append(n)
                            for n in names:
                                if n not in ordered:
                                    ordered.append(n)
                            self._available_models = ordered
                            return self._available_models
            except Exception:
                pass

        self._available_models = [self.config.extractor_model]
        return self._available_models

    async def select_model(self, role: str) -> str:
        """
        Role routing policy:
        - discovery / extractor: fast, high-quota chat model
        - builder: strong reliable coding chat model
        - examiner: MUST pick a distinct valid chat model from builder when >=2 exist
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

        # Prefer high-reliability, budget-friendly coding models first
        builder_model = (
            pick(["openai/gpt-4.1-mini", "gpt-4.1-mini", "openai/gpt-4o-mini", "gpt-4o-mini", "claude-sonnet", "gpt-4.1", "gpt-4o", "gemini-2.5-flash", "gemini-3.8-flash"])
            or models[0]
        )
        if role == "builder":
            return builder_model
        if role == "examiner":
            b_bare = builder_model.replace("models/", "").split("/")[-1].lower()
            builder_family = b_bare.split("-")[0]
            diff_family = [
                m for m in models
                if m.replace("models/", "").split("/")[-1].lower().startswith(("claude-", "gpt-", "o1", "o3", "o4", "gemini-"))
                and not m.replace("models/", "").split("/")[-1].lower().startswith(builder_family)
            ]
            # Prefer fast/cheap distinct-family models for examiner to stay well under $3 budget
            for pref in ("anthropic/claude-haiku", "claude-haiku", "google/gemini-3.8-flash", "gemini-3-flash-preview", "google/gemini-2.5-flash"):
                for m in diff_family:
                    if pref in m.lower():
                        return m
            if diff_family:
                return diff_family[0]
            return (
                pick(["gpt-4.1", "claude-haiku", "gemini-3-flash-preview", "gemini-2.5-pro", "gemini-2.5-flash"], exclude={builder_model})
                or builder_model
            )
        # discovery / extractor
        return (
            pick(["openai/gpt-4o-mini", "gpt-4o-mini", "anthropic/claude-haiku", "claude-haiku", "gemini-2.5-flash", "google/gemini-3.8-flash"])
            or models[0]
        )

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
        if not self.can_spend(reserve_ratio=reserve_ratio, run_id=run_id):
            raise RuntimeError(
                f"Budget guard triggered (run={run_id}, total_budget={self.budget_usd}, per_run={self.per_run_budget_usd})"
            )

        model = await self.select_model(role)
        # Reasoning/thinking models (e.g. gemini-2.5-pro / gemini-3-*) consume tokens before JSON output
        effective_max_tokens = max(max_tokens, 1024) if ("2.5-pro" in model or "gemini-3" in model) else max_tokens
        fallback_models = [self.config.extractor_model]
        for cand in await self.discover_models():
            if cand != model and cand not in fallback_models:
                fallback_models.append(cand)
        last_exc: Exception | None = None
        use_response_format = True

        for attempt in range(4):
            t0 = time.monotonic()
            try:
                if self.openai_base_url and self.api_key:
                    client = AsyncOpenAI(base_url=self.openai_base_url, api_key=self.api_key, timeout=45.0)
                    kwargs: dict[str, Any] = {
                        "model": model,
                        "temperature": temperature,
                        "max_tokens": effective_max_tokens,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                    }
                    if use_response_format:
                        kwargs["response_format"] = {"type": "json_object"}
                    resp = await client.chat.completions.create(**kwargs)
                    text = (resp.choices[0].message.content or "").strip()
                    usage = getattr(resp, "usage", None)
                    pt = int(getattr(usage, "prompt_tokens", 0) or 0)
                    ct = int(getattr(usage, "completion_tokens", 0) or 0)
                    explicit_cost = getattr(usage, "cost", None) if usage else None
                    cost = float(explicit_cost) if explicit_cost is not None else _estimate_cost(model, pt, ct)
                elif self.anthropic_base_url and self.api_key:
                    async with httpx.AsyncClient(timeout=45.0) as client:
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

                parsed = _strip_fences_and_parse(text)
                duration_ms = int((time.monotonic() - t0) * 1000)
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
            except Exception as exc:
                last_exc = exc
                msg = str(exc).lower()
                if "response_format" in msg or "json_object" in msg:
                    use_response_format = False
                if any(tok in msg for tok in ("404", "not found", "400", "unsupported")) and fallback_models:
                    model = fallback_models.pop(0)
                    effective_max_tokens = max(max_tokens, 1024) if ("2.5-pro" in model or "gemini-3" in model) else max_tokens
                    continue
                if isinstance(exc, json.JSONDecodeError) or any(
                    tok in msg for tok in ("429", "503", "502", "rate", "timeout", "expecting value", "empty", "extra data", "unterminated")
                ):
                    if isinstance(exc, json.JSONDecodeError) and fallback_models:
                        model = fallback_models.pop(0)
                        effective_max_tokens = max(max_tokens, 1024) if ("2.5-pro" in model or "gemini-3" in model) else max_tokens
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                raise

        assert last_exc is not None
        raise last_exc

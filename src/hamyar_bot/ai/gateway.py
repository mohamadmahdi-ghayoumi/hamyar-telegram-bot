"""Shared LLM routing with Z.ai primary models and an OpenAI fallback.

Only already-pseudonymized text should be passed to this module. Privacy
filtering and restoration remain the responsibility of each caller.
"""

import logging
import os
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from hamyar_bot.storage.sqlite import (
    get_provider_usage_since,
    record_api_usage,
    record_openai_response_usage,
)


logger = logging.getLogger(__name__)

_COOLDOWN_LOCK = threading.Lock()
_MODEL_COOLDOWNS = {}
_INITIAL_COOLDOWNS_LOADED = False
_BUDGET_LOCK = threading.Lock()
_PENDING_OPENAI_REQUESTS = 0
_PENDING_OPENAI_COST = 0.0


class AIQuotaExceededError(RuntimeError):
    """Raised before a paid OpenAI call would exceed the configured budget."""


class AIProvidersUnavailableError(RuntimeError):
    """Raised when every configured provider/model route has failed."""


@dataclass(frozen=True)
class GenerationResult:
    text: str
    provider: str
    model: str


@dataclass(frozen=True)
class UsageDetails:
    provider: str
    model: str
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    cost_usd: float


_USAGE_CAPTURE: ContextVar[list[UsageDetails] | None] = ContextVar(
    "ai_usage_capture", default=None
)


@contextmanager
def capture_usage():
    """Collect successful model-call usage in the current command context."""
    records: list[UsageDetails] = []
    token = _USAGE_CAPTURE.set(records)
    try:
        yield records
    finally:
        _USAGE_CAPTURE.reset(token)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _timeout(provider: str) -> float:
    if provider == "zai":
        value = _env_float("ZAI_TIMEOUT_SECONDS", 60)
    elif provider == "openrouter":
        value = _env_float("OPENROUTER_TIMEOUT_SECONDS", 90)
    else:
        value = _env_float("OPENAI_TIMEOUT_SECONDS", 45)
    return min(120.0, max(10.0, value))


def _max_retries(provider: str) -> int:
    """Free Z.ai overloads should fall back quickly instead of retrying slowly."""
    if provider == "zai":
        variable, default = "ZAI_MAX_RETRIES", 0
    elif provider == "openrouter":
        variable, default = "OPENROUTER_MAX_RETRIES", 1
    else:
        variable, default = "OPENAI_MAX_RETRIES", 1
    try:
        return min(3, max(0, int(os.getenv(variable, str(default)))))
    except (TypeError, ValueError):
        return default


def _zai_generation_options(model: str, reasoning_effort: str | None = None) -> dict:
    """Return model-compatible Z.ai thinking options."""
    if model.startswith("glm-5.3"):
        effort = (reasoning_effort or os.getenv("ZAI_DEEP_REASONING_EFFORT", "low")).strip().lower()
        if effort not in {"low", "high", "max"}:
            effort = "low"
        return {
            "thinking": {"type": "enabled", "clear_thinking": False},
            "reasoning_effort": effort,
        }
    return {"thinking": {"type": "disabled"}}


def _openrouter_generation_options(model: str, reasoning_effort: str | None = None) -> dict:
    """Keep reasoning from consuming the entire completion before final text."""
    if not model.startswith(("z-ai/", "qwen/", "moonshotai/")):
        return {}
    effort = (reasoning_effort or os.getenv("OPENROUTER_REASONING_EFFORT", "low")).strip().lower()
    if effort not in {"none", "minimal", "low", "medium", "high", "xhigh"}:
        effort = "low"
    return {"reasoning": {"effort": effort}}


def _provider_config(provider: str, tier: str) -> tuple[str, str, str | None]:
    provider = provider.strip().lower()
    if provider == "zai":
        model_var = "ZAI_LIGHT_MODEL" if tier == "light" else "ZAI_DEEP_MODEL"
        default_model = "glm-4.7-flash" if tier == "light" else "glm-5.3-flash"
        return (
            os.getenv("ZAI_API_KEY", "").strip(),
            os.getenv(model_var, default_model).strip(),
            os.getenv("ZAI_BASE_URL", "https://api.z.ai/api/paas/v4/").strip(),
        )
    if provider == "openai":
        model_var = "OPENAI_LIGHT_MODEL" if tier == "light" else "OPENAI_DEEP_MODEL"
        return (
            os.getenv("OPENAI_API_KEY", "").strip(),
            os.getenv(model_var, os.getenv("OPENAI_MODEL", "gpt-6-sol")).strip(),
            None,
        )
    if provider == "openrouter":
        return (
            os.getenv("OPENROUTER_API_KEY", "").strip(),
            os.getenv("OPENROUTER_MODEL", "google/gemini-3.1-flash-lite").strip(),
            os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").strip(),
        )
    raise ValueError(f"Unsupported AI provider: {provider}")


def _provider_chain(tier: str) -> list[str]:
    primary_var = "AI_LIGHT_PROVIDER" if tier == "light" else "AI_DEEP_PROVIDER"
    primary = os.getenv(primary_var, "zai").strip().lower()
    fallback_var = "AI_LIGHT_FALLBACK_PROVIDER" if tier == "light" else "AI_DEEP_FALLBACK_PROVIDER"
    fallback = os.getenv(fallback_var, os.getenv("AI_FALLBACK_PROVIDER", "openai")).strip().lower()
    chain = []
    for provider in (primary, fallback):
        if provider and provider != "none" and provider not in chain:
            chain.append(provider)
    return chain


def _models_for_provider(provider: str, tier: str, default_model: str) -> list[str]:
    if provider != "zai":
        return [default_model]
    variable = "ZAI_LIGHT_MODELS" if tier == "light" else "ZAI_DEEP_MODELS"
    raw = os.getenv(variable, "").strip()
    models = [item.strip() for item in raw.split(",") if item.strip()]
    return list(dict.fromkeys(models or [default_model]))


def _load_initial_cooldowns() -> None:
    global _INITIAL_COOLDOWNS_LOADED
    with _COOLDOWN_LOCK:
        if _INITIAL_COOLDOWNS_LOADED:
            return
        seconds = max(0, _env_int("ZAI_MODEL_RETRY_SECONDS", 10800))
        for model in os.getenv("ZAI_INITIAL_SKIP_MODELS", "").split(","):
            model = model.strip()
            if model and seconds:
                _MODEL_COOLDOWNS[("zai", model)] = time.monotonic() + seconds
        _INITIAL_COOLDOWNS_LOADED = True


def _model_in_cooldown(provider: str, model: str) -> bool:
    _load_initial_cooldowns()
    with _COOLDOWN_LOCK:
        until = _MODEL_COOLDOWNS.get((provider, model), 0.0)
        if until <= time.monotonic():
            _MODEL_COOLDOWNS.pop((provider, model), None)
            return False
        return True


def _cooldown_remaining(provider: str, model: str) -> int:
    _load_initial_cooldowns()
    with _COOLDOWN_LOCK:
        until = _MODEL_COOLDOWNS.get((provider, model), 0.0)
        return max(0, int(until - time.monotonic()))


def _cool_down_model(provider: str, model: str, model_index: int) -> None:
    if provider != "zai":
        return
    variable = (
        "ZAI_MODEL_RETRY_SECONDS"
        if model_index == 0
        else "ZAI_FALLBACK_MODEL_RETRY_SECONDS"
    )
    default = 10800 if model_index == 0 else 300
    seconds = max(0, _env_int(variable, default))
    if not seconds:
        return
    with _COOLDOWN_LOCK:
        _MODEL_COOLDOWNS[(provider, model)] = time.monotonic() + seconds


def _usage_period_starts() -> tuple[str, str]:
    offset_minutes = _env_int("LOCAL_UTC_OFFSET_MINUTES", 210)
    local_now = datetime.now(timezone(timedelta(minutes=offset_minutes)))
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = day_start.replace(day=1)
    return (
        day_start.astimezone(timezone.utc).isoformat(),
        month_start.astimezone(timezone.utc).isoformat(),
    )


def _openai_reasoning_effort(model: str, reasoning_effort: str | None = None) -> str:
    light_model = os.getenv("OPENAI_LIGHT_MODEL", "gpt-6-luna").strip()
    deep_model = os.getenv("OPENAI_DEEP_MODEL", os.getenv("OPENAI_MODEL", "gpt-6.1-sol")).strip()
    light = model == light_model and model != deep_model
    variable = "OPENAI_LIGHT_REASONING_EFFORT" if light else "OPENAI_DEEP_REASONING_EFFORT"
    effort = (reasoning_effort or os.getenv(variable, "none" if light else "medium")).strip().lower()
    if effort not in {"none", "low", "medium", "high", "xhigh", "max"}:
        raise ValueError("Invalid OpenAI reasoning effort")
    if model.startswith("gpt-6.1-sol") and effort == "none":
        raise ValueError("GPT-6.1 Sol does not support reasoning effort none")
    return effort


def _openai_prices(model: str) -> tuple[float, float, float]:
    """Standard short-context input, cached input, and output prices per million."""
    if model == "gpt-6-luna":
        return (0.10, 0.01, 0.50)
    if model == "gpt-6-sol":
        return (2.0, 0.2, 10.0)
    if model == "gpt-6.1-sol":
        return (2.0, 0.1, 10.0)
    return (
        _env_float("OPENAI_INPUT_COST_PER_MILLION", 2.0),
        _env_float("OPENAI_CACHED_INPUT_COST_PER_MILLION", 0.2),
        _env_float("OPENAI_OUTPUT_COST_PER_MILLION", 10.0),
    )


def _estimate_openai_call_cost(content: str, max_output_tokens: int, model: str) -> float:
    # Conservative reservation for concurrent requests; the final accounting
    # still uses the exact token counts returned by the API.
    estimated_input_tokens = max(1, len(content) // 2)
    input_price, _, output_price = _openai_prices(model)
    return (
        estimated_input_tokens * input_price
        + max_output_tokens * output_price
    ) / 1_000_000


def _reserve_openai_budget(content: str, max_output_tokens: int, model: str) -> float:
    global _PENDING_OPENAI_REQUESTS, _PENDING_OPENAI_COST
    daily_limit = max(0, _env_int("OPENAI_DAILY_REQUEST_LIMIT", 20))
    monthly_limit = max(0.0, _env_float("OPENAI_MONTHLY_COST_LIMIT_USD", 1.0))
    day_start, month_start = _usage_period_starts()
    estimated_cost = _estimate_openai_call_cost(content, max_output_tokens, model)

    with _BUDGET_LOCK:
        daily = get_provider_usage_since("openai", day_start)
        monthly = get_provider_usage_since("openai", month_start)
        if daily_limit and daily["requests"] + _PENDING_OPENAI_REQUESTS >= daily_limit:
            raise AIQuotaExceededError(
                "سقف روزانه مصرف OpenAI رسیده است؛ سرویس رایگان موقتاً در دسترس نیست."
            )
        if (
            monthly_limit
            and monthly["estimated_cost_usd"]
            + _PENDING_OPENAI_COST
            + estimated_cost
            > monthly_limit
        ):
            raise AIQuotaExceededError(
                "سقف ماهانه هزینه OpenAI رسیده است؛ سرویس رایگان موقتاً در دسترس نیست."
            )
        _PENDING_OPENAI_REQUESTS += 1
        _PENDING_OPENAI_COST += estimated_cost
    return estimated_cost


def _release_openai_budget(estimated_cost: float) -> None:
    global _PENDING_OPENAI_REQUESTS, _PENDING_OPENAI_COST
    with _BUDGET_LOCK:
        _PENDING_OPENAI_REQUESTS = max(0, _PENDING_OPENAI_REQUESTS - 1)
        _PENDING_OPENAI_COST = max(0.0, _PENDING_OPENAI_COST - estimated_cost)


def get_ai_runtime_status() -> dict:
    """Return non-secret routing, cooldown, and paid-usage status."""
    routes = {}
    for tier in ("light", "deep"):
        tier_routes = []
        for provider in _provider_chain(tier):
            try:
                api_key, default_model, _ = _provider_config(provider, tier)
                models = _models_for_provider(provider, tier, default_model)
            except Exception:
                continue
            for model in models:
                remaining = _cooldown_remaining(provider, model)
                tier_routes.append(
                    {
                        "provider": provider,
                        "model": model,
                        "reasoning_effort": _openai_reasoning_effort(model) if provider == "openai" else None,
                        "configured": bool(api_key),
                        "cooldown_seconds": remaining,
                        "available_for_attempt": bool(api_key) and remaining == 0,
                    }
                )
        routes[tier] = tier_routes

    day_start, month_start = _usage_period_starts()
    provider_usage = {}
    for provider in ("openrouter", "zai", "openai"):
        daily = get_provider_usage_since(provider, day_start)
        monthly = get_provider_usage_since(provider, month_start)
        provider_usage[provider] = {
            "today_requests": daily["requests"],
            "month_requests": monthly["requests"],
            "month_cost_usd": monthly["estimated_cost_usd"],
        }

    daily = provider_usage["openai"]
    monthly = provider_usage["openai"]
    daily_limit = max(0, _env_int("OPENAI_DAILY_REQUEST_LIMIT", 20))
    monthly_limit = max(0.0, _env_float("OPENAI_MONTHLY_COST_LIMIT_USD", 1.0))
    openai_usage = {
        **provider_usage["openai"],
        "daily_limit": daily_limit,
        "daily_remaining": (
            max(0, daily_limit - daily["today_requests"]) if daily_limit else None
        ),
        "monthly_limit_usd": monthly_limit,
        "monthly_remaining_usd": (
            max(0.0, monthly_limit - monthly["month_cost_usd"])
            if monthly_limit
            else None
        ),
    }
    provider_usage["openai"] = openai_usage
    return {
        "routes": routes,
        "usage": provider_usage,
        # Kept for callers that still consume the original status shape.
        "openai": openai_usage,
    }


def _record_zai_usage(response, *, model: str, operation: str, chat_id: int):
    usage = getattr(response, "usage", None)
    if usage is None:
        return
    input_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
    prompt_details = getattr(usage, "prompt_tokens_details", None)
    cached_tokens = int(getattr(prompt_details, "cached_tokens", 0) or 0)

    normalized_model = model.lower()
    if normalized_model in {"glm-4.7-flash", "glm-4.5-flash"}:
        input_price = cached_price = output_price = 0.0
    elif normalized_model == "glm-5.3-flash":
        input_price, cached_price, output_price = 0.15, 0.03, 0.50
    else:
        input_price = _env_float("ZAI_INPUT_COST_PER_MILLION", 0.0)
        cached_price = _env_float("ZAI_CACHED_INPUT_COST_PER_MILLION", input_price)
        output_price = _env_float("ZAI_OUTPUT_COST_PER_MILLION", 0.0)

    regular_tokens = max(0, input_tokens - cached_tokens)
    estimated_cost = (
        regular_tokens * input_price
        + cached_tokens * cached_price
        + output_tokens * output_price
    ) / 1_000_000
    record_api_usage(
        provider="zai",
        model=model,
        operation=operation,
        chat_id=chat_id,
        input_tokens=input_tokens,
        cached_input_tokens=cached_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=0,
        estimated_cost_usd=estimated_cost,
        response_id=getattr(response, "id", None),
    )
    return UsageDetails(
        "zai", model, input_tokens, cached_tokens, output_tokens, 0, estimated_cost
    )


def _record_openai_usage(response, *, model: str, operation: str, chat_id: int):
    input_price, cached_input_price, output_price = _openai_prices(model)
    record_openai_response_usage(
        response,
        model=model,
        operation=operation,
        chat_id=chat_id,
        input_cost_per_million=input_price,
        cached_input_cost_per_million=cached_input_price,
        output_cost_per_million=output_price,
    )
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
    input_details = getattr(usage, "input_tokens_details", None)
    output_details = getattr(usage, "output_tokens_details", None)
    cached_tokens = int(getattr(input_details, "cached_tokens", 0) or 0)
    reasoning_tokens = int(getattr(output_details, "reasoning_tokens", 0) or 0)
    regular_tokens = max(0, input_tokens - cached_tokens)
    cost = (
        regular_tokens * input_price
        + cached_tokens * cached_input_price
        + output_tokens * output_price
    ) / 1_000_000
    return UsageDetails(
        "openai", model, input_tokens, cached_tokens, output_tokens,
        reasoning_tokens, cost,
    )


def _record_openrouter_usage(response, *, model: str, operation: str, chat_id: int):
    usage = getattr(response, "usage", None)
    if usage is None:
        return
    prompt_details = getattr(usage, "prompt_tokens_details", None)
    completion_details = getattr(usage, "completion_tokens_details", None)
    input_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
    cached_tokens = int(getattr(prompt_details, "cached_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
    reasoning_tokens = int(getattr(completion_details, "reasoning_tokens", 0) or 0)
    cost = float(getattr(usage, "cost", 0) or 0)
    record_api_usage(
        provider="openrouter",
        model=model,
        operation=operation,
        chat_id=chat_id,
        input_tokens=input_tokens,
        cached_input_tokens=cached_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
        estimated_cost_usd=cost,
        response_id=getattr(response, "id", None),
    )
    return UsageDetails(
        "openrouter", model, input_tokens, cached_tokens, output_tokens,
        reasoning_tokens, cost,
    )


def _safe_record_usage(
    provider: str,
    response,
    *,
    model: str,
    operation: str,
    chat_id: int,
) -> None:
    """Usage accounting must never repeat an otherwise successful AI call."""
    try:
        if provider == "zai":
            details = _record_zai_usage(
                response, model=model, operation=operation, chat_id=chat_id
            )
        elif provider == "openrouter":
            details = _record_openrouter_usage(
                response, model=model, operation=operation, chat_id=chat_id
            )
        else:
            details = _record_openai_usage(
                response, model=model, operation=operation, chat_id=chat_id
            )
        collector = _USAGE_CAPTURE.get()
        if collector is not None and details is not None:
            collector.append(details)
    except Exception:
        logger.exception(
            "Could not record AI usage provider=%s model=%s operation=%s",
            provider,
            model,
            operation,
        )


def _call_provider_sync(
    provider: str,
    *,
    model: str,
    api_key: str,
    base_url: str | None,
    instructions: str,
    content: str,
    max_output_tokens: int,
    operation: str,
    chat_id: int,
    reasoning_effort: str | None = None,
) -> GenerationResult:
    from openai import OpenAI

    if provider in {"zai", "openrouter"}:
        with OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=_timeout(provider),
            max_retries=_max_retries(provider),
            default_headers=(
                {
                    "HTTP-Referer": os.getenv("OPENROUTER_HTTP_REFERER", "https://openrouter.ai").strip(),
                    "X-Title": os.getenv("OPENROUTER_APP_NAME", "botTelegram").strip(),
                }
                if provider == "openrouter" else None
            ),
        ) as client:
            request_kwargs = dict(
                model=model,
                messages=[
                    {"role": "system", "content": instructions},
                    {"role": "user", "content": content},
                ],
                temperature=0.2,
                max_tokens=max_output_tokens,
            )
            if provider == "zai":
                request_kwargs["extra_body"] = _zai_generation_options(model, reasoning_effort)
            elif provider == "openrouter":
                options = _openrouter_generation_options(model, reasoning_effort)
                if options:
                    request_kwargs["extra_body"] = options
            response = client.chat.completions.create(**request_kwargs)
        _safe_record_usage(
            provider,
            response,
            model=model,
            operation=operation,
            chat_id=chat_id,
        )
        text = (response.choices[0].message.content or "").strip()
    else:
        reserved_cost = _reserve_openai_budget(content, max_output_tokens, model)
        try:
            with OpenAI(
                api_key=api_key,
                timeout=_timeout(provider),
                max_retries=_max_retries(provider),
            ) as client:
                response = client.responses.create(
                    model=model,
                    instructions=instructions,
                    input=content,
                    reasoning={"effort": _openai_reasoning_effort(model, reasoning_effort)},
                    max_output_tokens=max_output_tokens,
                    store=False,
                )
            _safe_record_usage(
                provider,
                response,
                model=model,
                operation=operation,
                chat_id=chat_id,
            )
            text = response.output_text.strip()
        finally:
            _release_openai_budget(reserved_cost)

    if not text:
        raise RuntimeError(f"{provider}/{model} returned an empty response")
    return GenerationResult(text=text, provider=provider, model=model)


async def _call_provider_async(
    provider: str,
    *,
    model: str,
    api_key: str,
    base_url: str | None,
    instructions: str,
    content: str,
    max_output_tokens: int,
    operation: str,
    chat_id: int,
    reasoning_effort: str | None = None,
) -> GenerationResult:
    from openai import AsyncOpenAI

    client = AsyncOpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=_timeout(provider),
        max_retries=_max_retries(provider),
        default_headers=(
            {
                "HTTP-Referer": os.getenv("OPENROUTER_HTTP_REFERER", "https://openrouter.ai").strip(),
                "X-Title": os.getenv("OPENROUTER_APP_NAME", "botTelegram").strip(),
            }
            if provider == "openrouter" else None
        ),
    )
    try:
        if provider in {"zai", "openrouter"}:
            request_kwargs = dict(
                model=model,
                messages=[
                    {"role": "system", "content": instructions},
                    {"role": "user", "content": content},
                ],
                temperature=0.2,
                max_tokens=max_output_tokens,
            )
            if provider == "zai":
                request_kwargs["extra_body"] = _zai_generation_options(model, reasoning_effort)
            elif provider == "openrouter":
                options = _openrouter_generation_options(model, reasoning_effort)
                if options:
                    request_kwargs["extra_body"] = options
            response = await client.chat.completions.create(**request_kwargs)
            _safe_record_usage(
                provider,
                response,
                model=model,
                operation=operation,
                chat_id=chat_id,
            )
            text = (response.choices[0].message.content or "").strip()
        else:
            reserved_cost = _reserve_openai_budget(content, max_output_tokens, model)
            try:
                response = await client.responses.create(
                    model=model,
                    instructions=instructions,
                    input=content,
                    reasoning={"effort": _openai_reasoning_effort(model, reasoning_effort)},
                    max_output_tokens=max_output_tokens,
                    store=False,
                )
                _safe_record_usage(
                    provider,
                    response,
                    model=model,
                    operation=operation,
                    chat_id=chat_id,
                )
                text = response.output_text.strip()
            finally:
                _release_openai_budget(reserved_cost)
    finally:
        await client.close()

    if not text:
        raise RuntimeError(f"{provider}/{model} returned an empty response")
    return GenerationResult(text=text, provider=provider, model=model)


def generate_text(
    content: str,
    *,
    instructions: str,
    tier: str,
    operation: str,
    chat_id: int,
    max_output_tokens: int = 4096,
    providers: tuple[str, ...] | None = None,
    model_override: str | None = None,
    reasoning_effort: str | None = None,
) -> GenerationResult:
    """Generate text with a configured primary provider and automatic fallback."""
    errors = []
    quota_error = None
    provider_chain = list(providers) if providers is not None else _provider_chain(tier)
    for provider in provider_chain:
        try:
            api_key, default_model, base_url = _provider_config(provider, tier)
            if not api_key:
                raise RuntimeError(f"{provider} API key is missing")
            models = (
                [model_override]
                if model_override
                else _models_for_provider(provider, tier, default_model)
            )
        except Exception as exc:
            errors.append(f"{provider}: {exc}")
            logger.warning(
                "AI provider configuration failed provider=%s tier=%s operation=%s error=%s",
                provider,
                tier,
                operation,
                exc,
            )
            continue

        for model_index, model in enumerate(models):
            if _model_in_cooldown(provider, model):
                logger.info(
                    "Skipping cooling-down AI model provider=%s model=%s",
                    provider,
                    model,
                )
                continue
            try:
                result = _call_provider_sync(
                    provider,
                    model=model,
                    api_key=api_key,
                    base_url=base_url,
                    instructions=instructions,
                    content=content,
                    max_output_tokens=max_output_tokens,
                    operation=operation,
                    chat_id=chat_id,
                    reasoning_effort=reasoning_effort,
                )
                logger.info(
                    "AI request completed provider=%s model=%s tier=%s operation=%s",
                    result.provider,
                    result.model,
                    tier,
                    operation,
                )
                return result
            except AIQuotaExceededError as exc:
                quota_error = exc
                errors.append(f"{provider}/{model}: budget limit")
                logger.warning("OpenAI budget blocked operation=%s", operation)
                break
            except Exception as exc:
                errors.append(f"{provider}/{model}: {exc}")
                _cool_down_model(provider, model, model_index)
                logger.warning(
                    "AI route failed; trying next route provider=%s model=%s tier=%s operation=%s error=%s",
                    provider,
                    model,
                    tier,
                    operation,
                    exc,
                )
    if quota_error is not None:
        raise quota_error
    raise AIProvidersUnavailableError(
        "سرویس‌های هوش مصنوعی موقتاً در دسترس نیستند؛ لطفاً کمی بعد دوباره امتحان کنید."
    )


async def generate_text_async(
    content: str,
    *,
    instructions: str,
    tier: str,
    operation: str,
    chat_id: int,
    max_output_tokens: int = 4096,
    providers: tuple[str, ...] | None = None,
    model_override: str | None = None,
    reasoning_effort: str | None = None,
) -> GenerationResult:
    """Async equivalent used by the voice processing path."""
    errors = []
    quota_error = None
    provider_chain = list(providers) if providers is not None else _provider_chain(tier)
    for provider in provider_chain:
        try:
            api_key, default_model, base_url = _provider_config(provider, tier)
            if not api_key:
                raise RuntimeError(f"{provider} API key is missing")
            models = (
                [model_override]
                if model_override
                else _models_for_provider(provider, tier, default_model)
            )
        except Exception as exc:
            errors.append(f"{provider}: {exc}")
            logger.warning(
                "AI provider configuration failed provider=%s tier=%s operation=%s error=%s",
                provider,
                tier,
                operation,
                exc,
            )
            continue

        for model_index, model in enumerate(models):
            if _model_in_cooldown(provider, model):
                logger.info(
                    "Skipping cooling-down AI model provider=%s model=%s",
                    provider,
                    model,
                )
                continue
            try:
                result = await _call_provider_async(
                    provider,
                    model=model,
                    api_key=api_key,
                    base_url=base_url,
                    instructions=instructions,
                    content=content,
                    max_output_tokens=max_output_tokens,
                    operation=operation,
                    chat_id=chat_id,
                    reasoning_effort=reasoning_effort,
                )
                logger.info(
                    "AI request completed provider=%s model=%s tier=%s operation=%s",
                    result.provider,
                    result.model,
                    tier,
                    operation,
                )
                return result
            except AIQuotaExceededError as exc:
                quota_error = exc
                errors.append(f"{provider}/{model}: budget limit")
                logger.warning("OpenAI budget blocked operation=%s", operation)
                break
            except Exception as exc:
                errors.append(f"{provider}/{model}: {exc}")
                _cool_down_model(provider, model, model_index)
                logger.warning(
                    "AI route failed; trying next route provider=%s model=%s tier=%s operation=%s error=%s",
                    provider,
                    model,
                    tier,
                    operation,
                    exc,
                )
    if quota_error is not None:
        raise quota_error
    raise AIProvidersUnavailableError(
        "سرویس‌های هوش مصنوعی موقتاً در دسترس نیستند؛ لطفاً کمی بعد دوباره امتحان کنید."
    )

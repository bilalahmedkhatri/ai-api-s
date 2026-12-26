"""DB-backed asynchronous chat routing; the separate vision helper stays compatible."""

import logging
import time
from collections import deque
from dataclasses import dataclass
from types import SimpleNamespace

import httpx
import litellm
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.db_models import AIModel, ModelEndpoint
from app.services.key_manager import (
    cool_rejected_key,
    get_next_available_key,
    mark_key_used,
    provider_status,
)
from app.services.model_endpoints import chat_options
from app.services.query_telemetry import record_call
from app.services.replicate_chat import HOSTED_GPT, complete_hosted_gpt

logger = logging.getLogger(__name__)
LLM_TIMEOUT = 15
MAX_MODEL_ATTEMPTS = 4
# Payment Required rejects submission. Replicate polling errors still stop
# before this set is consulted because a prediction may already be running.
EXPLICIT_PROVIDER_FAILURES = {401, 402, 403, 404, 413, 429, 503}
_SECOND_CHAT_MODEL = HOSTED_GPT
_PRIMARY_VISION = "gemini/gemini-flash-latest"
_VISION_FALLBACKS = ["openrouter/google/gemma-4-31b-it:free", "openrouter/free"]


@dataclass
class LLMResult:
    answer: str
    model_used: str
    prompt_tokens: int | None
    completion_tokens: int | None
    cost_usd: float | None
    elapsed_ms: float
    attempts: list[dict]


class ModelRoutingError(RuntimeError):
    def __init__(self, attempts):
        super().__init__("No available chat model completed the request")
        self.attempts = attempts


def _model_name(model):
    prefix = model.provider.strip().lower() + "/"
    return model.name if model.name.startswith(prefix) else prefix + model.name


def chat_model_info(model):
    name = _model_name(model)
    info = litellm.model_cost.get(name)
    if name == _SECOND_CHAT_MODEL:
        # Replicate's published example forwards to gpt-4o-mini itself. Its
        # exact hosted metadata, when present, takes precedence over the base.
        return {**litellm.model_cost.get("gpt-4o-mini", {}), **(info or {})}
    return (
        info
        or litellm.model_cost.get(model.name)
        or litellm.model_cost.get(name.split("/", 1)[1], {})
    )


async def complete_chat(*, model, api_key, messages, max_tokens, timeout, **options):
    if model == HOSTED_GPT:
        return await complete_hosted_gpt(
            api_key=api_key, messages=messages, max_tokens=max_tokens, timeout=timeout, **options
        )
    params = {
        "model": model,
        "api_key": api_key,
        "messages": messages,
        "max_tokens": max_tokens,
        "timeout": timeout,
        "num_retries": 0,
        "max_retries": 0,
        "fallbacks": [],
        "no-log": True,
        **options,
    }
    if model.startswith("gemini/"):
        # LiteLLM's Gemini adapter accepts this client type. Its default HTTP
        # handler may silently repeat a POST after a protocol/connection error.
        handler = SingleSubmissionHTTPHandler(timeout=timeout)
        try:
            return await litellm.acompletion(client=handler, **params)
        finally:
            await handler.close()
    return await litellm.acompletion(**params)


class SingleSubmissionHTTPHandler(AsyncHTTPHandler):
    async def post(
        self, url, *, headers=None, data=None, json=None, stream=False, logging_obj=None
    ):
        request = self.client.build_request("POST", url, headers=headers, content=data, json=json)
        response = await self.client.send(request, stream=stream, follow_redirects=False)
        response.raise_for_status()
        return response


def ambiguous_replicate_failure(name, error):
    """A polling failure is not proof that the already posted prediction failed."""
    if not name.startswith("replicate/"):
        return False
    # LiteLLM can wrap HTTP failures. Only an actual rejected POST lets us
    # distinguish submission from polling for an asynchronous prediction.
    while error is not None:
        if isinstance(error, httpx.HTTPStatusError):
            return error.request.method != "POST"
        error = error.__cause__ or error.__context__
    return True


class ChatCandidates:
    """Allow one early rotation and one retry per rejected model."""

    def __init__(self, models):
        self.models = deque(models)
        self.rejected_keys = set()
        self.retried_models = set()
        self.early_rotation = False

    def __iter__(self):
        while self.models:
            yield self.models.popleft()

    def reject(self, model, key_id):
        self.rejected_keys.add(key_id)
        if model.id not in self.retried_models:
            self.retried_models.add(model.id)
            if not self.early_rotation:
                self.early_rotation = True
                self.models.appendleft(model)
            else:
                self.models.append(model)


async def _pick_models(db, preferred):
    rows = (
        (
            await db.execute(
                select(AIModel).where(
                    AIModel.is_active.is_(True),
                    AIModel.provider != "openrouter",
                    (~AIModel.endpoints.any())
                    | AIModel.endpoints.any(
                        (ModelEndpoint.model_type == "chat")
                        & ModelEndpoint.is_active.is_(True)
                        & (ModelEndpoint.adapter == "litellm")
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    compatible = []
    for model in rows:
        if model.provider.strip().lower() == "openrouter":
            continue
        info = chat_model_info(model)
        endpoints = info.get("supported_endpoints")
        if (
            info.get("mode") == "chat"
            and (
                not endpoints or "/v1/chat/completions" in endpoints or "/v1/responses" in endpoints
            )
            and not info.get("gemini_native_audio")
        ):
            compatible.append(model)
    compatible.sort(
        key=lambda m: (
            _model_name(m) != preferred,
            not m.is_free,
            m.prompt_price_per_1k + m.completion_price_per_1k,
            m.id,
        )
    )
    second = next((m for m in compatible if _model_name(m) == _SECOND_CHAT_MODEL), None)
    if second is not None and compatible[0] is not second:
        compatible.remove(second)
        compatible.insert(1, second)
    # Give Gemini text a chance inside the call cap without demoting the
    # existing preferred/hosted pair or deleting any other configured model.
    leading_count = 2 if len(compatible) > 1 and compatible[1] is second else 1
    leading = compatible[:leading_count]
    alternatives = compatible[leading_count:]
    alternatives.sort(key=lambda m: m.provider.strip().lower() != "gemini")
    # Bound actual provider calls later; unavailable keys must not hide fallbacks.
    # A failed bookkeeping transaction may expire the underlying ORM rows.
    return [
        SimpleNamespace(id=m.id, name=m.name, provider=m.provider, is_free=m.is_free)
        for m in leading + alternatives
    ]


async def call_llm(
    prompt: str,
    intent: str,
    *,
    db: AsyncSession,
    force_model: str = "openai/gpt-4o-mini",
    max_tokens: int = 1024,
) -> LLMResult:
    """Try active DB chat models with provider-scoped DB keys and sanitized telemetry."""
    started = time.monotonic()
    attempts = []
    provider_calls = 0
    candidates = ChatCandidates(await _pick_models(db, force_model))
    for model in candidates:
        if provider_calls >= MAX_MODEL_ATTEMPTS:
            break
        name = _model_name(model)
        attempt = {"model": name, "provider": model.provider, "status": "skipped"}
        attempts.append(attempt)
        try:
            options = await chat_options(db, model)
        except ValueError:
            attempt.update(error_type="IncompatibleEndpoint", elapsed_ms=0)
            continue
        key = await get_next_available_key(
            db, model.provider, reserve=True, exclude_ids=candidates.rejected_keys
        )
        if not key:
            attempt.update(error_type="NoEligibleKey", elapsed_ms=0)
            continue
        key_id, secret = key
        provider_calls += 1
        attempt_start = time.monotonic()
        response = None
        try:
            response = await complete_chat(
                model=name,
                api_key=secret,
                messages=[{"role": "user", "content": prompt}],
                timeout=LLM_TIMEOUT,
                max_tokens=max_tokens,
                **options,
            )
            if getattr(response.choices[0], "finish_reason", None) == "content_filter" or getattr(
                response.choices[0].message, "refusal", None
            ):
                raise ModelRoutingError(attempts)
            answer = (response.choices[0].message.content or "").strip()
            if not answer:
                raise ValueError("Empty provider answer")
        except Exception as exc:
            telemetry = record_call(
                "chat", name, attempt_start, response=response, error=exc, provider=model.provider
            )
            attempt.update(
                {key: telemetry[key] for key in ("prompt_tokens", "completion_tokens", "cost_usd")}
            )
            attempt.update(
                status="failed",
                error_type=type(exc).__name__,
                status_code=provider_status(exc),
                elapsed_ms=round((time.monotonic() - attempt_start) * 1000, 1),
            )
            logger.warning(
                "Chat model attempt failed model=%s error_type=%s status=%s elapsed_ms=%s",
                name,
                attempt["error_type"],
                attempt["status_code"],
                attempt["elapsed_ms"],
            )
            if isinstance(
                exc,
                (
                    TimeoutError,
                    litellm.Timeout,
                    litellm.APIConnectionError,
                    httpx.TransportError,
                    litellm.ContentPolicyViolationError,
                    ModelRoutingError,
                ),
            ) or ambiguous_replicate_failure(name, exc):
                raise ModelRoutingError(attempts) from None
            if response is None and provider_status(exc) not in EXPLICIT_PROVIDER_FAILURES:
                raise ModelRoutingError(attempts) from None
            if await cool_rejected_key(db, key_id, exc):
                candidates.reject(model, key_id)
            continue
        telemetry = record_call(
            "chat", name, attempt_start, response=response, provider=model.provider
        )
        prompt_tokens, completion_tokens, cost = (
            telemetry[k] for k in ("prompt_tokens", "completion_tokens", "cost_usd")
        )
        actual_model = getattr(response, "model", None) or name
        attempt.update(
            status="completed",
            actual_model=actual_model,
            catalog_name=model.name,
            is_free=model.is_free,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost,
            elapsed_ms=round((time.monotonic() - attempt_start) * 1000, 1),
        )
        try:
            await mark_key_used(db, key_id, reserved=True)
        except Exception as exc:
            await db.rollback()
            attempt["key_bookkeeping_error_type"] = type(exc).__name__
            logger.warning(
                "Key last-use bookkeeping failed model=%s error_type=%s", name, type(exc).__name__
            )
        logger.info(
            "Chat model completed model=%s intent=%s elapsed_ms=%s",
            name,
            intent,
            attempt["elapsed_ms"],
        )
        return LLMResult(
            answer,
            actual_model,
            prompt_tokens,
            completion_tokens,
            cost,
            round((time.monotonic() - started) * 1000, 1),
            attempts,
        )
    raise ModelRoutingError(attempts)


def call_vision_llm(messages: list[dict], max_tokens: int = 512) -> tuple[str, str]:
    """Call the primary vision model with fallbacks, returning (description, model_used)."""
    # 1. Try primary gemini/gemini-flash-latest
    try:
        resp = litellm.completion(
            model=_PRIMARY_VISION,
            messages=messages,
            max_tokens=max_tokens,
        )
        if resp.choices and resp.choices[0].message.content:
            return resp.choices[0].message.content.strip(), _PRIMARY_VISION
    except Exception as e:
        logger.warning(
            "Primary vision model %s failed: %s. Trying fallbacks...", _PRIMARY_VISION, e
        )

    # 2. Try fallbacks sequentially
    for m in _VISION_FALLBACKS:
        try:
            resp = litellm.completion(
                model=m,
                messages=messages,
                max_tokens=max_tokens,
            )
            if resp.choices and resp.choices[0].message.content:
                return resp.choices[0].message.content.strip(), m
        except Exception as e:
            logger.warning("Fallback vision model %s failed: %s", m, e)

    raise RuntimeError("All vision model attempts failed.")

import asyncio
import json
import math
from collections.abc import Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import TypedDict

import httpx
import httpx2
from langchain.chat_models import init_chat_model
from langchain_core.exceptions import (
    ModelRateLimitError,
    ModelTimeoutError,
    OutputParserException,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, SecretStr, ValidationError

from app.config import LLMSettings
from app.domain.ingredients import IngredientIdentity
from app.domain.json_data import decode_json
from app.llm.base import FailureKind, LLMProvider, ProviderError, ProviderResult

_HTTP_FAILURES: dict[int, FailureKind] = {
    408: "timeout",
    429: "rate_limit",
    503: "service_unavailable",
    504: "timeout",
}
_MAX_RETRY_AFTER = 24 * 60 * 60


class _ProviderOptions(TypedDict, total=False):
    api_key: SecretStr
    vertexai: bool


def _retry_after(value: str | None) -> int:
    """Accept delay seconds or an HTTP date. Ignore malformed provider headers."""
    if not value:
        return 0
    value = value.strip()
    if value.isascii() and value.isdecimal():
        digits = value.lstrip("0") or "0"
        if len(digits) > len(str(_MAX_RETRY_AFTER)):
            return _MAX_RETRY_AFTER
        return min(int(digits), _MAX_RETRY_AFTER)
    try:
        deadline = parsedate_to_datetime(value)
        seconds = (deadline - datetime.now(UTC)).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return 0
    return min(_MAX_RETRY_AFTER, max(0, math.ceil(seconds)))


def _provider_failure(exc: Exception) -> ProviderError:
    # Gemini sometimes wraps its HTTP response in the direct cause. Never
    # copy exception text, response bodies or arbitrary headers into the job.
    for error in (exc, exc.__cause__):
        response = getattr(error, "response", None)
        status = getattr(response, "status_code", None)
        if status is None:
            status = getattr(error, "status_code", None) or getattr(error, "code", None)
        if not isinstance(status, int) or not 400 <= status < 600:
            continue
        if status in {400, 401, 402, 403, 404, 405, 413, 415, 422}:
            return ProviderError("request_rejected", http_status=status)
        headers = getattr(response, "headers", None) or {}
        return ProviderError(
            _HTTP_FAILURES.get(status, "provider_error"),
            http_status=status,
            retry_after_seconds=_retry_after(headers.get("retry-after")),
        )
    if isinstance(exc, ModelRateLimitError):
        return ProviderError("rate_limit", http_status=429)
    return ProviderError("provider_error")


class LangChainProvider[Output: BaseModel]:
    """Bind a worker's schema once and dispatch one asynchronous call per batch."""

    def __init__(
        self,
        chat: BaseChatModel,
        schema: type[Output],
        model: str,
        timeout: float,
        *,
        truncation_errors: tuple[type[Exception], ...] = (),
        strict_output: bool = False,
    ) -> None:
        options = {"strict": True} if strict_output else {}
        self._chain = chat.with_structured_output(
            schema.model_json_schema(),
            method="json_schema",
            include_raw=True,
            **options,
        )
        self._schema = schema
        self._model = model
        self._timeout = timeout
        self._truncation_errors = truncation_errors

    async def analyse(
        self,
        instructions: str,
        ingredients: Sequence[IngredientIdentity],
        *,
        product_ingredients: Sequence[IngredientIdentity] | None = None,
    ) -> ProviderResult[Output]:
        if not ingredients:
            raise ValueError("An ingredient batch cannot be empty.")
        # Preserve label order. Only due ingredients receive a key for analysis.
        requested = {item.key for item in ingredients}
        data = [
            {"input_key": item.key, "name": item.name}
            if item.key in requested
            else {"name": item.name}
            for item in (product_ingredients or ingredients)
        ]
        messages = [
            SystemMessage(content=instructions),
            HumanMessage(content=json.dumps(data, ensure_ascii=False)),
        ]
        try:
            async with asyncio.timeout(self._timeout):
                response = await self._chain.ainvoke(messages)
        except (
            TimeoutError,
            ModelTimeoutError,
            httpx.TimeoutException,
            httpx2.TimeoutException,
        ):
            raise ProviderError("timeout") from None
        except self._truncation_errors:
            raise ProviderError("truncation") from None
        except (OutputParserException, ValidationError):
            raise ProviderError("invalid_output") from None
        except Exception as exc:  # noqa: BLE001 - sanitize vendor failures
            raise _provider_failure(exc) from None

        if not isinstance(response, dict) or not isinstance(
            raw := response.get("raw"), AIMessage
        ):
            raise ProviderError("invalid_output")
        metadata = raw.response_metadata
        reason = metadata.get("normalized_finish_reason") or metadata.get(
            "finish_reason"
        )
        if not isinstance(reason, str) and reason is not None:
            raise ProviderError("invalid_output")
        if reason and reason.lower() in {"length", "max_tokens"}:
            raise ProviderError("truncation")
        if (reason and reason.lower() != "stop") or response.get(
            "parsing_error"
        ) is not None:
            raise ProviderError("invalid_output")
        try:
            # LangChain's streaming parser repairs truncated JSON. Validate the
            # complete wire text so an unfinished response cannot look successful.
            parsed = self._schema.model_validate(decode_json(raw.text), strict=True)
        except (ValueError, RecursionError):
            raise ProviderError("invalid_output") from None
        usage = raw.usage_metadata
        return ProviderResult(
            parsed=parsed,
            model=metadata.get("model_name") or self._model,
            stop_reason=reason,
            input_tokens=usage["input_tokens"] if usage else None,
            output_tokens=usage["output_tokens"] if usage else None,
        )


def build_provider[Output: BaseModel](
    settings: LLMSettings, schema: type[Output]
) -> LLMProvider[Output]:
    # Google counts the initial attempt. OpenAI counts retries after that attempt.
    truncation_errors: tuple[type[Exception], ...] = ()
    # Pass only the selected provider's credentials, without exporting secrets
    # into the environment of this process or any child processes.
    options: _ProviderOptions = {}
    if settings.provider == "openai":
        # This SDK raises before LangChain can return finish metadata.
        from openai import LengthFinishReasonError

        truncation_errors = (LengthFinishReasonError,)
        if settings.openai_api_key:
            options["api_key"] = settings.openai_api_key
    else:
        if settings.google_genai_use_vertexai is not None:
            options["vertexai"] = settings.google_genai_use_vertexai
        if settings.google_api_key:
            options["api_key"] = settings.google_api_key
        elif settings.google_genai_use_vertexai is False:
            raise RuntimeError(
                "Set GOOGLE_API_KEY in the selected profile or process environment."
            )
    chat = init_chat_model(
        settings.model,
        model_provider=settings.provider,
        timeout=settings.timeout_seconds,
        max_retries=1 if settings.provider == "google_genai" else 0,
        **options,
    )
    return LangChainProvider(
        chat,
        schema,
        settings.model,
        settings.timeout_seconds,
        truncation_errors=truncation_errors,
        strict_output=settings.provider == "openai",
    )

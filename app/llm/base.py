from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic import BaseModel

from app.domain.ingredients import IngredientIdentity

type FailureKind = Literal[
    "rate_limit",
    "timeout",
    "truncation",
    "invalid_output",
    "service_unavailable",
    "request_rejected",
    "provider_error",
]


class ProviderError(Exception):
    """Safe failure for the worker. Never include a vendor response or prompt."""

    def __init__(
        self,
        kind: FailureKind,
        *,
        http_status: int | None = None,
        retry_after_seconds: int = 0,
    ) -> None:
        self.kind = kind
        self.http_status = http_status
        self.retry_after_seconds = retry_after_seconds
        super().__init__(kind)

    @property
    def diagnostic(self) -> str:
        """Only the internal category and HTTP status can enter job records."""
        return (
            f"provider_failure={self.kind} http_status={self.http_status or 'unknown'}"
        )


@dataclass(frozen=True, slots=True)
class ProviderResult[Output: BaseModel]:
    parsed: Output
    model: str
    stop_reason: str | None
    input_tokens: int | None
    output_tokens: int | None


class LLMProvider[Output: BaseModel](Protocol):
    async def analyse(
        self,
        instructions: str,
        ingredients: Sequence[IngredientIdentity],
        *,
        product_ingredients: Sequence[IngredientIdentity] | None = None,
    ) -> ProviderResult[Output]: ...

"""Public results built from one authorized submission and shared ingredient data."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, WithJsonSchema
from pydantic.alias_generators import to_camel

from app.domain.nutrition import Measurement
from app.domain.submission import RequestLabel
from app.domain.text import display_name

ProductProcessingCategory = Literal[
    "NOVA 1 - Unprocessed or Minimally Processed Foods",
    "NOVA 2 - Processed Culinary Ingredients",
    "NOVA 3 - Processed Foods",
    "NOVA 4 - Ultra-Processed Foods (UPFs)",
]
type Nutrition = dict[str, list[Measurement]]
type DisplayName = Annotated[str, AfterValidator(display_name)]
type PendingStatus = Literal["queued", "running"]
type TerminalStatus = Literal["complete", "partial", "failed"]
VALIDATED_STATUSES = frozenset({"analysed", "insufficient_evidence"})


class PublicModel(BaseModel):
    model_config = ConfigDict(
        serialize_by_alias=True, alias_generator=to_camel, validate_by_name=True
    )


class IngredientResult(PublicModel):
    ing_id: int
    ing_standard_name: DisplayName | None
    ing_canonical_name_list: list[str]
    ing_type: str | None
    ing_health_score: None = None
    ing_health_category: str | None
    ing_usage: str | None
    ing_risks: str | None
    is_ing_analysed: bool
    last_analysis_date: datetime | None
    disease_linked_to_ing: str | None
    study_links: list[str]
    analysis_status: Literal["pending", "analysed", "insufficient_evidence", "failed"]
    processing_category: str | None
    label_text: str | None
    source: Literal["ai_estimate"] | None


class AnalysisResult(PublicModel):
    request_id: UUID
    job_id: UUID | None
    status: TerminalStatus
    reason: str | None
    prd_id: int
    prd_name: DisplayName
    prd_type: str | None
    prd_processing_category: ProductProcessingCategory | None
    prd_image: str | None
    price: Annotated[Decimal, WithJsonSchema({"type": "number"})] | None
    country: str
    fssai_license: str | None = Field(serialization_alias="fssai_license")
    ingredients_name_list: list[str] = Field(
        serialization_alias="ingredients_name_list"
    )
    ingredients_table_id_list: list[int] = Field(
        serialization_alias="ingredients_table_id_list"
    )
    prd_features: str | None
    nutrition: Nutrition
    seller: str | None
    size: str | None
    serve_size: str | None
    shelf_life: str | None
    prd_health_score: None = None
    contaminant_study: None = None
    is_prd_analysed: bool
    last_analysis_date: datetime | None
    prd_flags: list[str]
    ingredients: list[IngredientResult]
    warnings: list[str]
    disclaimer: str = (
        "AI-generated information. Claims and links have not been independently "
        "verified. Informational only, not medical advice."
    )


class Accepted(PublicModel):
    request_id: UUID
    job_id: UUID
    status: PendingStatus
    previous_result: AnalysisResult | None = Field(
        default=None, exclude_if=lambda v: v is None
    )


@dataclass(frozen=True, slots=True)
class Snapshot:
    """The first occurrence of a resolved ingredient on the submitted label."""

    name: str
    result: IngredientResult
    current: bool


def render(
    *,
    request_id: UUID,
    job_id: UUID | None,
    pending: PendingStatus | None,
    product_id: int,
    product_name: str,
    product_category: ProductProcessingCategory | None,
    last_complete: datetime | None,
    label: RequestLabel,
    nutrition: Nutrition,
    flags: list[str],
    warnings: list[str],
    items: list[Snapshot],
) -> Accepted | AnalysisResult:
    available = [
        item for item in items if item.result.analysis_status in VALIDATED_STATUSES
    ]
    stale = any(not item.current for item in available)
    if pending and job_id is not None and not stale:
        return Accepted(request_id=request_id, job_id=job_id, status=pending)

    status: TerminalStatus
    reason: str | None = None
    if not available:
        status, reason = "failed", "No ingredient analysis is available."
    elif stale:
        status, reason = "partial", "Some ingredient information is out of date."
        warnings = [*warnings, "STALE_ANALYSIS"]
    elif len(available) < len(items):
        status, reason = "partial", "Some ingredient analyses are unavailable."
    elif any(not item.result.is_ing_analysed for item in items):
        status, reason = "partial", "Insufficient evidence for one or more ingredients."
    else:
        status = "complete"

    result = AnalysisResult(
        request_id=request_id,
        job_id=job_id,
        status=status,
        reason=reason,
        prd_id=product_id,
        prd_name=product_name,
        prd_type=label.product_type,
        prd_processing_category=product_category,
        prd_image=label.image,
        price=label.price,
        country=label.country,
        fssai_license=label.license,
        ingredients_name_list=[item.name for item in items],
        ingredients_table_id_list=[item.result.ing_id for item in items],
        prd_features=label.features,
        nutrition=nutrition,
        seller=label.seller,
        size=label.size,
        serve_size=label.serve_size,
        shelf_life=label.shelf_life,
        is_prd_analysed=status == "complete",
        last_analysis_date=last_complete,
        prd_flags=flags,
        ingredients=[item.result for item in items],
        warnings=warnings,
    )
    if pending and job_id is not None:
        return Accepted(
            request_id=request_id, job_id=job_id, status=pending, previous_result=result
        )
    return result

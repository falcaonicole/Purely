"""The provider sees a strict schema. Validate each returned item independently."""

from typing import Annotated, Literal, Self, get_args

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    WithJsonSchema,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

from app.domain.analysis import ProductProcessingCategory
from app.domain.ingredients import additive_name, ingredient_key
from app.domain.text import clean_text
from app.domain.urls import https_url


def _clean(value: object) -> object:
    return clean_text(value) if isinstance(value, str) else value


# Keep text limits in local validation and send a portable string schema.
type Name = Annotated[
    str,
    Field(min_length=1, max_length=256),
    BeforeValidator(_clean),
    WithJsonSchema({"type": "string"}),
]
type Description = Annotated[
    str,
    Field(min_length=1, max_length=4096),
    BeforeValidator(_clean),
    WithJsonSchema({"type": "string"}),
]
type Category = Literal[
    "Worst",
    "Very Bad",
    "Bad",
    "Neutral",
    "Fair",
    "Good",
    "Very Good",
    "Excellent",
    "Insufficient Evidence",
]


class IngredientAnalysis(BaseModel):
    model_config = ConfigDict(
        strict=True,
        alias_generator=to_camel,
        serialize_by_alias=True,
        json_schema_extra={"additionalProperties": False},
    )

    input_key: str = Field(alias="input_key")
    analysis_status: Literal["analysed", "insufficient_evidence"]
    ing_standard_name: Name | None
    ing_canonical_name_list: list[Name] = Field(max_length=32)
    ing_type: Name | None
    ing_usage: Description | None
    ing_health_category: Category
    ing_risks: Description | None
    disease_linked_to_ing: Description | None
    study_links: list[str] = Field(max_length=20)
    processing_category: (
        Literal["culinary", "processed", "ultra_processed_marker"] | None
    )

    @field_validator("study_links", mode="before")
    @classmethod
    def valid_links(cls, links: object) -> object:
        if not isinstance(links, list):
            return links
        return list(dict.fromkeys(url for link in links if (url := https_url(link))))

    @model_validator(mode="after")
    def check_analysis(self) -> Self:
        if self.analysis_status == "insufficient_evidence":
            self.ing_health_category = "Insufficient Evidence"
        elif self.ing_health_category == "Insufficient Evidence" or not all(
            (self.ing_standard_name, self.ing_type, self.ing_usage, self.ing_risks)
        ):
            raise ValueError("Incomplete substantive analysis.")

        if self.ing_standard_name and self.input_key.startswith("ins:"):
            self.ing_standard_name = additive_name(
                self.ing_standard_name, self.input_key[4:]
            )
        keys = {ingredient_key(name) for name in self.ing_canonical_name_list}
        if self.ing_standard_name:
            keys.add(ingredient_key(self.ing_standard_name))
        keys.add(self.input_key)
        if sum(key.startswith("ins:") for key in keys) > 1:
            raise ValueError("Inconsistent additive codes.")
        return self


class AnalysisBatch(BaseModel):
    model_config = ConfigDict(
        strict=True, json_schema_extra={"additionalProperties": False}
    )
    items: list[IngredientAnalysis]
    prd_processing_category: ProductProcessingCategory | None = Field(
        alias="prdProcessingCategory"
    )

    @model_validator(mode="before")
    @classmethod
    def validate_product_category(cls, data: object) -> object:
        # The wire schema requires the key. Missing or unsupported estimates
        # must not discard independently valid ingredient results.
        if isinstance(data, dict) and data.get("prdProcessingCategory") not in get_args(
            ProductProcessingCategory
        ):
            return {**data, "prdProcessingCategory": None}
        return data

    @field_validator("items", mode="before")
    @classmethod
    def unique_valid_items(cls, items: object) -> object:
        if not isinstance(items, list):
            return items
        # Remember even malformed entries. A duplicate makes the key ambiguous
        # regardless of which item came first or whether it was already parsed.
        unique: dict[str, IngredientAnalysis | None] = {}
        for item in items:
            if isinstance(item, IngredientAnalysis):
                key = item.input_key
            elif isinstance(item, dict) and isinstance(item.get("input_key"), str):
                key = item["input_key"]
            else:
                continue
            if key in unique:
                unique[key] = None
                continue
            try:
                unique[key] = IngredientAnalysis.model_validate(item)
            except ValidationError:
                unique[key] = None
        return [item for item in unique.values() if item is not None]

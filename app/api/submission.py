import re
import unicodedata
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.api.errors import Problem
from app.domain.ingredients import (
    MAX_INGREDIENTS,
    Ingredient,
    MissingIngredients,
    TooManyIngredients,
    UnparseableIngredients,
    parse_label_items,
)
from app.domain.nutrition import (
    nutrient_field_key,
    parse_nutrition,
    parse_portion,
)
from app.domain.submission import Submission, label_claims
from app.domain.text import clean_text, product_name_key
from app.domain.urls import https_url


class LabelInput(BaseModel):
    """Required marketplace fields after case and whitespace normalization."""

    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(alias="productName", min_length=3, max_length=200)
    brand: str | None = Field(default=None, min_length=1, max_length=200)
    sku: str | None = Field(default=None, min_length=1, max_length=200)
    ingredients: str = Field(alias="Ingredients", min_length=3, max_length=3000)


LABEL_BODY = {
    "required": True,
    "content": {
        "application/json": {
            "schema": LabelInput.model_json_schema(),
            "example": {"productName": "Sample Cereal", "Ingredients": "Oats, Salt"},
        }
    },
}


PACK_COUNT = re.compile(r"[1-9][0-9]*\s*packs?", re.IGNORECASE)
_UNIQUE_FIELDS = {"productname", "ingredients", "nutrition information", "sku", "brand"}


def _normalize_fields(raw: object) -> tuple[dict[str, object], dict[str, str]]:
    if not isinstance(raw, dict):
        raise Problem(422, "VALIDATION_FAILED", "Expected a JSON object.")

    sources: dict[str, str] = {}
    fields = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            raise Problem(422, "VALIDATION_FAILED", "Expected string field names.")
        normalized = " ".join(unicodedata.normalize("NFKC", key).casefold().split())
        nutrient = nutrient_field_key(normalized)
        if nutrient or normalized in _UNIQUE_FIELDS:
            normalized = nutrient or normalized
            if normalized in sources:
                raise Problem(422, "VALIDATION_FAILED", "Duplicate label field.")
            sources[normalized] = key
        fields[normalized] = value
    return fields, sources


def _parse_label(
    fields: dict[str, object],
) -> tuple[LabelInput, list[Ingredient], list[int], list[str]]:
    ingredients = fields.get("ingredients")
    try:
        label = LabelInput.model_validate(
            {
                "productName": fields.get("productname"),
                "Ingredients": ingredients,
                "brand": fields.get("brand"),
                "sku": fields.get("sku"),
            }
        )
    except ValidationError as exc:
        field = exc.errors(include_input=False)[0]["loc"][0]
        if field in ("brand", "sku"):
            raise Problem(422, "VALIDATION_FAILED", "Invalid brand or SKU.") from None
        if field == "Ingredients" and (
            ingredients is None
            or isinstance(ingredients, str)
            and len(ingredients.strip()) < 3
            and clean_text(ingredients).casefold() in {"", "-", "na"}
        ):
            raise Problem(
                422, "INGREDIENTS_MISSING", "Ingredients are required."
            ) from None
        detail = (
            "productName must contain 3–200 characters."
            if field == "productName"
            else "Ingredients must contain 3–3000 characters."
        )
        raise Problem(422, "VALIDATION_FAILED", detail) from None

    try:
        parsed_ingredients, order, ingredient_warnings = parse_label_items(
            label.ingredients
        )
    except MissingIngredients:
        raise Problem(422, "INGREDIENTS_MISSING", "Ingredients are required.") from None
    except UnparseableIngredients:
        raise Problem(
            422, "INGREDIENTS_UNPARSEABLE", "Ingredients could not be parsed."
        ) from None
    except TooManyIngredients:
        raise Problem(
            422,
            "VALIDATION_FAILED",
            f"Ingredients must contain at most {MAX_INGREDIENTS} unique items.",
        ) from None
    return label, parsed_ingredients, order, ingredient_warnings


def parse_submission(raw: object) -> Submission:
    fields, sources = _normalize_fields(raw)
    label, parsed_ingredients, order, warnings = _parse_label(fields)

    def optional(*keys: str, limit: int = 2000) -> str | None:
        for key in keys:
            value = fields.get(key)
            if value is None:
                continue
            if isinstance(value, str) and 0 < len(value.strip()) <= limit:
                return value.strip()
            warnings.append(key.upper().replace(" ", "_") + "_INVALID")
        return None

    seller = optional("seller", "seller name")
    if not seller:
        warnings.append("SELLER_MISSING")
    nutrition = optional("nutrition information", limit=1000)
    nutrients = {}
    for key in sources:
        if key in _UNIQUE_FIELDS:
            continue
        value = fields[key]
        if type(value) in (float, int, str, Decimal):
            nutrients[key] = (
                format(Decimal(str(value)), "f")
                if isinstance(value, (float, Decimal))
                else str(value)
            )
        else:
            warnings.append("NUTRIENT_INVALID")

    size = pack = None
    for key in ("unit", "weight", "item weight", "net quantity", "size"):
        raw_size = optional(key)
        if raw_size is None:
            continue
        measure = clean_text(raw_size)
        if parse_portion(measure):
            size = measure
            break
        if PACK_COUNT.fullmatch(measure):
            pack = pack or measure
        else:
            warnings.append("SIZE_INVALID")
    serving = optional("serve size")
    if serving:
        serving = clean_text(serving)
        if not (parse_portion(serving) or PACK_COUNT.fullmatch(serving)):
            serving = None
            warnings.append("SERVE_SIZE_INVALID")

    measurements, nutrition_warnings = parse_nutrition(
        nutrition,
        {sources[key]: value for key, value in nutrients.items()},
        source=sources.get("nutrition information", "Nutrition Information"),
        size=size or pack,
        serve_size=serving,
    )
    warnings.extend(nutrition_warnings)
    if not measurements:
        warnings.append("NUTRITION_MISSING")

    license_number = optional("fssai license")
    if license_number and not re.fullmatch(r"[0-9]{14}", license_number):
        license_number = None
        warnings.append("LICENSE_INVALID")

    raw_price = fields.get("price")
    price = None
    if raw_price is not None:
        if type(raw_price) in (int, float, Decimal):
            price = Decimal(str(raw_price))
        if (
            price is None
            or not price.is_finite()
            or price < 0
            or price > Decimal("9999999999.99")
        ):
            price = None
            warnings.append("PRICE_INVALID")

    raw_image = fields.get("prdimage")
    image = https_url(raw_image)
    if raw_image is not None and image is None:
        warnings.append("IMAGE_INVALID")

    allergens = optional("allergen information", "allergens")
    if image and ("?" in image or "#" in image):
        # Signed URLs can contain credentials. Persist only the resource path.
        image = image.split("?", 1)[0].split("#", 1)[0]
    return Submission(
        name=label.name,
        name_key=product_name_key(label.name),
        ingredients=label.ingredients,
        parsed_ingredients=parsed_ingredients,
        ingredient_order=order,
        brand=label.brand,
        sku=label.sku,
        allergens=[allergens] if allergens else [],
        country=optional("country of origin", "country as labeled") or "unknown",
        seller=seller,
        size=size or pack,
        serve_size=serving,
        license=license_number,
        product_type=optional("product type", "beverage type", "item type name"),
        features=optional("key features"),
        shelf_life=optional("shelf life"),
        nutrition=nutrition,
        nutrients=nutrients,
        measurements=measurements,
        price=price,
        image=image,
        claims=label_claims(fields),
        warnings=list(dict.fromkeys(warnings)),
    )

from decimal import Decimal

from pydantic import BaseModel

from app.domain.ingredients import Ingredient
from app.domain.nutrition import Measurement


class RequestLabel(BaseModel):
    """Display and ingredient context retained for an individual submission."""

    name: str
    parsed_ingredients: list[Ingredient]
    ingredient_order: list[int]
    brand: str | None
    sku: str | None
    allergens: list[str]
    country: str
    seller: str | None
    size: str | None
    serve_size: str | None
    license: str | None
    product_type: str | None
    features: str | None
    shelf_life: str | None
    price: Decimal | None
    image: str | None
    claims: dict[str, str]  # Explicit claim flag -> source field.


class Submission(RequestLabel):
    name_key: str
    ingredients: str
    nutrition: str | None
    nutrients: dict[str, str]
    measurements: dict[str, list[Measurement]]
    warnings: list[str]

    @property
    def flags(self) -> list[str]:
        flags = list(self.claims)
        if any(item.key == "name:caffeine" for item in self.parsed_ingredients):
            flags.append("CONTAINS_CAFFEINE")
        return flags


# Match only an explicit, whole claim. Do not infer claims from product names,
# marketing prose, nutrient quantities or the absence of an ingredient.
_CLAIMS = {
    "veg": "CLAIMS_VEGETARIAN",
    "vegetarian": "CLAIMS_VEGETARIAN",
    "vegan": "CLAIMS_VEGAN",
    "sugar free": "CLAIMS_SUGAR_FREE",
    "no added sugar": "CLAIMS_NO_ADDED_SUGAR",
    "gluten free": "CLAIMS_GLUTEN_FREE",
    "preservative free": "CLAIMS_PRESERVATIVE_FREE",
    "gmo free": "CLAIMS_GMO_FREE",
}


def label_claims(fields: dict[str, object]) -> dict[str, str]:
    claims: dict[str, str] = {}
    for source in ("dietary preference", "specialty", "key features"):
        value = fields.get(source)
        if isinstance(value, str) and len(value.strip()) <= 2000:
            for part in value.split(","):
                key = " ".join(part.casefold().replace("-", " ").split())
                if flag := _CLAIMS.get(key):
                    claims.setdefault(flag, source)
    return claims

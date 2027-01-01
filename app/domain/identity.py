"""Product search is fuzzy, automatic identity matching is exact."""

from app.domain.submission import Submission
from app.domain.text import clean_text


def normalized_brand(brand: str | None) -> str | None:
    return clean_text(brand).casefold() if brand else None


def listing_key(label: Submission) -> dict[str, str | None]:
    """Capture original listing metadata. Product matching uses the full name."""
    listing = {"seller": clean_text(label.seller or "").casefold(), "sku": label.sku}
    if label.sku is None:
        listing.update(
            name=clean_text(label.name).casefold(),
            brand=normalized_brand(label.brand),
            country=label.country.casefold(),
            license=label.license,
            product_type=label.product_type,
        )
    return listing

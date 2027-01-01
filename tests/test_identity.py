import pytest

from app.api.errors import Problem
from app.api.submission import parse_submission
from app.domain.identity import listing_key, normalized_brand

RAW = {
    "productName": "Grain flour 200g",
    "Seller": "Example store",
    "Ingredients": "Oats",
}


def identity(**fields):
    return listing_key(parse_submission(RAW | fields))


def test_sku_is_seller_scoped_and_case_sensitive():
    assert identity(sku="AB") == identity(
        SKU="AB", Seller="EXAMPLE   STORE", productName="New name"
    )
    assert identity(sku="AB") != identity(sku="ab")
    assert identity(sku="AB") != identity(sku="AB", Seller="Other store")
    assert identity(sku="AB") != identity()


def test_fallback_preserves_variant_and_packaging():
    assert identity() == identity(price=123)
    assert identity(Unit="200 g") == identity(Unit="500 g")
    assert identity() != identity(productName="Grain flour 500g")
    assert identity() != identity(productName="Flour grain 200g")
    assert identity(brand=" A  b ") == identity(brand="a B")
    assert normalized_brand(None) is None


@pytest.mark.parametrize(
    "fields",
    [{"sku": " "}, {"SKU": 42}, {"sku": "a", "SKU": "b"}, {"brand": "x" * 201}],
)
def test_reject_invalid_identity_fields(fields):
    with pytest.raises(Problem) as error:
        identity(**fields)
    assert error.value.status == 422

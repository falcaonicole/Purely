import json
from pathlib import Path

import pytest

from app.api.errors import Problem
from app.api.submission import parse_submission


@pytest.mark.parametrize("fixture", ["milano", "tim-tam", "maggi"])
def test_marketplace_payloads(fixture):
    raw = json.loads(
        (Path(__file__).parent / "fixtures" / f"{fixture}.json").read_text()
    )
    original = raw.copy()
    submission = parse_submission(raw)
    assert raw == original
    assert submission.name == raw["productName"]
    assert submission.ingredients == raw.get("Ingredients", raw.get("ingredients"))
    if fixture == "maggi":
        assert submission.size == "70 g"
        assert submission.seller == raw["Seller Name"]
        assert submission.license == raw["fssai license"]
    if fixture == "milano":
        assert submission.nutrients["sodium per 100 g"] == "192 mg"
    if fixture == "tim-tam":
        assert submission.country == "Australia"
        assert submission.size == "163 g"
        assert {"NUTRITION_MISSING", "SELLER_MISSING"} <= set(submission.warnings)


def test_bad_optional_values_are_ignored_with_warnings():
    submission = parse_submission(
        {
            "productName": "  Cereal  ",
            "Ingredients": "Oats",
            "price": -1,
            "prdImage": "http://example.org",
            "FSSAI License": "123",
            "Serve Size": "spoonful",
            "Seller": 42,
            "Nutrition Information": [],
        }
    )
    assert submission.name == "Cereal"
    assert submission.country == "unknown"
    assert submission.price is submission.image is submission.license is None
    assert submission.serve_size is submission.seller is submission.nutrition is None
    assert {
        "PRICE_INVALID",
        "IMAGE_INVALID",
        "LICENSE_INVALID",
        "SERVE_SIZE_INVALID",
    } <= set(submission.warnings)


@pytest.mark.parametrize(
    "value", ["See    pack", "<b>NA</b>", "Ingredients: N/A.", "ＮＡ"]
)
def test_disguised_placeholders_report_missing(value):
    with pytest.raises(Problem) as error:
        parse_submission({"productName": "Snack", "Ingredients": value})
    assert error.value.code == "INGREDIENTS_MISSING"


def test_conflicting_input_aliases_do_not_silently_replace_an_ingredient_list():
    with pytest.raises(Problem) as error:
        parse_submission(
            {"productName": "Snack", "Ingredients": "Soy", " ingredients ": "Rice"}
        )
    assert error.value.code == "VALIDATION_FAILED"


@pytest.mark.parametrize(
    "url",
    [
        "https://user:password@example.com/cereal.jpg",
        "https:example.com/cereal.jpg",
        "https:///example.com/cereal.jpg",
        "https://exam\nple.com/cereal.jpg",
        "https://example.com:bad/cereal.jpg",
        123,
    ],
)
def test_malformed_images_and_credentials_are_excluded(url):
    label = parse_submission(
        {
            "productName": "Cereal",
            "Ingredients": "Oats",
            "prdImage": url,
        }
    )
    assert label.image is None
    assert "IMAGE_INVALID" in label.warnings


def test_image_uses_validated_url_and_preserves_input():
    raw = {
        "productName": "Cereal",
        "Ingredients": "Oats",
        "prdImage": " HTTPS://Example.COM/path.jpg ",
    }
    label = parse_submission(raw)
    assert label.image == "https://example.com/path.jpg"
    assert raw["prdImage"] == " HTTPS://Example.COM/path.jpg "


def test_structured_amount_accepts_small_json_numbers():
    label = parse_submission(
        {"productName": "Cereal", "Ingredients": "Oats", "Iron Per 100 g": 0.00001}
    )
    assert label.measurements["iron"][0].value == 0.00001


def test_structured_nutrients_without_basis_keep_their_units_and_source():
    label = parse_submission(
        {
            "productName": "Breakfast cereal",
            "Ingredients": "Oats, Sugar",
            "Unit": "200 g",
            "  Sodium  [mg]  ": 80,
            "Energy": "418.4 kJ",
            "Nutrition Information": "Per 100 g: Sodium 30 mg",
            "High Protein": "10 g",
            "Seller": "Sample",
        }
    )
    assert not label.warnings
    assert set(label.measurements) == {"energy", "sodium"}
    assert label.measurements["energy"][0].value == 100
    assert label.measurements["energy"][0].basis == "unknown"
    assert [(m.basis, m.value, m.source) for m in label.measurements["sodium"]] == [
        ("unknown", 80, "  Sodium  [mg]  "),
        ("per_100_g", 30, "Nutrition Information"),
    ]


def test_invalid_structured_values_do_not_create_measurements():
    label = parse_submission(
        {
            "productName": "Cereal",
            "Ingredients": "Oats",
            "Iron": 2,
            "Sodium": "low",
            "Protein": True,
            "Energy per 100 g": "10 g",
        }
    )
    assert label.warnings.count("NUTRIENT_INVALID") == 1
    assert set(label.measurements) == {"energy"}
    assert label.measurements["energy"][0].value is None


def test_duplicate_normalized_nutrient_fields_are_rejected():
    with pytest.raises(Problem) as error:
        parse_submission(
            {
                "productName": "Cereal",
                "Ingredients": "Oats",
                "Protein": "2 g",
                " ＰＲＯＴＥＩＮ ": "8 g",
            }
        )
    assert error.value.code == "VALIDATION_FAILED"


def test_duplicate_nutrient_brackets_and_basis_spacing_are_rejected():
    with pytest.raises(Problem) as error:
        parse_submission(
            {
                "productName": "Cereal",
                "Ingredients": "Oats",
                "Sodium(mg) Per 100g": "7",
                "Sodium [mg] per 100 g": "9",
            }
        )
    assert error.value.code == "VALIDATION_FAILED"


def test_invalid_portions_do_not_block_a_usable_weight_or_infer_a_serving():
    label = parse_submission(
        {
            "productName": "Cereal",
            "Ingredients": "Oats",
            "Unit": "0 g",
            "Weight": "２５０   ｇ",
            "Serve Size": "0.0 g",
            "Protein per pack": "25 g",
            "Protein per serving": "2 g",
        }
    )
    assert label.size == "250 g"
    assert label.serve_size is None
    assert {"SIZE_INVALID", "SERVE_SIZE_INVALID"} <= set(label.warnings)
    assert [(m.basis, m.value) for m in label.measurements["protein"]] == [
        ("per_100_g", 10),
        ("per_serving", 2),
    ]


def test_presence_and_explicit_claims_keep_separate_sources():
    label = parse_submission(
        {
            "productName": "Vegan Sugar Free Drink",
            "Ingredients": "Caffeine (10 mg/100 g), Sweetener (951)",
            "Specialty": "Gluten-free, GMO free",
            "Key Features": "This product may not be vegan",
        }
    )
    assert label.claims == {
        "CLAIMS_GLUTEN_FREE": "specialty",
        "CLAIMS_GMO_FREE": "specialty",
    }
    assert label.flags == [*label.claims, "CONTAINS_CAFFEINE"]
    assert not parse_submission(
        {
            "productName": "Caffeine-Free Drink",
            "Ingredients": "Water, Caffeine-free flavour",
        }
    ).flags

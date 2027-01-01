import pytest

from app.api.submission import parse_submission
from app.domain.nutrition import Measurement, nutrition_changed, parse_nutrition


def test_mass_energy_and_salt_conversions_agree_with_structured_fields():
    result, warnings = parse_nutrition(
        "Per 100 g: Energy 418.4 kJ, Protein 3500 mg, Salt 0.25 g, Fiber (g) 2.5, "
        "Iron 900 μg, Cholesterol 0.005 g. % Contribution to RDA: Protein 12, Iron 10",
        {"Calories Per 100 g": "100 kcal", "Sodium per 100g": "100 mg"},
    )
    assert warnings == []
    assert result["energy"] == [
        Measurement(100, "kcal", "per_100_g", "Calories Per 100 g", "100 kcal")
    ]
    assert result["sodium"] == [
        Measurement(100, "mg", "per_100_g", "Sodium per 100g", "100 mg")
    ]
    assert result["protein"][0].value == 3.5
    assert result["fibre"][0].value == 2.5
    assert result["iron"][0].value == pytest.approx(0.9)
    assert result["cholesterol"][0].value == 5


def test_explicit_bases_only_and_structured_precedence():
    result, warnings = parse_nutrition(
        "Sodium 10 mg. Per serving: Sodium 25 mg. Per pack: Sodium 200 mg. "
        "Per 100 ml: Sodium 11 mg. Per 100 g: Sodium 15 mg.",
        {"Sodium Per 100 g": "9 mg"},
        serve_size="25 g",
        size="2 l",
    )
    assert warnings == ["NUTRITION_MISMATCH"]
    assert [(r.value, r.basis) for r in result["sodium"]] == [
        (9, "per_100_g"),
        (10, "unknown"),
        (10, "per_100_ml"),
    ]


def test_matching_bases_after_conversion():
    result, warnings = parse_nutrition(
        "Per serving: Sugars 5 g. Per pack: Total sugars 50 g",
        {"Total sugar per 100 ml": "10 g"},
        size="500 ml",
        serve_size="50 ml",
    )
    assert warnings == []
    assert len(result["total_sugar"]) == 1


def test_preserve_bases_without_usable_weight():
    result, warnings = parse_nutrition(
        "Per serving: Fat 10 g. Per pack: Fat 20 g", {}, size="1 pack"
    )
    assert warnings == []
    assert [(r.value, r.basis) for r in result["total_fat"]] == [
        (10, "per_serving"),
        (20, "per_pack"),
    ]


def test_component_limits_apply_only_to_comparable_totals():
    result, warnings = parse_nutrition(
        "Per 100 g: Carbohydrates 10 g, Added sugars 11 g, Total fat 3 g, "
        "Saturated fat 4 g, Trans fat 3 g, Unsaturated fat 5 g. "
        "Per serving: Saturated fat 6 g, Added sugars 12 g",
        {},
    )
    assert warnings == ["NUTRIENT_INVALID"]
    assert [m.value for m in result["added_sugar"]] == [None, 12]
    assert [m.value for m in result["saturated_fat"]] == [None, 6]
    assert result["unsaturated_fat"][0].value is None
    assert result["trans_fat"][0].value == result["total_fat"][0].value == 3


def test_invalid_amounts_are_nulled_only_on_the_affected_basis():
    result, warnings = parse_nutrition(
        "Per 100 g: Energy 901 kcal, Protein 101 g, Fat -1 g, Sodium −3 mg, "
        "Carbohydrates 15 g, Sugars 16 g, Added sugars 20 g, Iron 3 mg. "
        "Per serving: Energy 920 kcal, Sugars 20 g.",
        {},
    )
    assert warnings == ["NUTRIENT_INVALID"]
    for name in (
        "energy",
        "protein",
        "total_fat",
        "sodium",
        "total_sugar",
        "added_sugar",
    ):
        assert result[name][0].value is None
    assert result["carbohydrate"][0].value == 15
    assert result["iron"][0].value == 3
    assert result["energy"][1].value == 920
    assert result["total_sugar"][1].value == 20


def test_structured_only_submission_preserves_source_and_input():
    raw = {
        "productName": "Sample Cereal",
        "Ingredients": "Oats",
        "  ProTein  PER 100G ": " 3 g ",
        "Sodium per 100 g": 0,
        "Seller": "Sample",
        "Marketing per 100 g": "25 g",
    }
    before = raw.copy()
    submission = parse_submission(raw)
    assert raw == before
    assert submission.warnings == []
    assert set(submission.measurements) == {"protein", "sodium"}
    assert submission.measurements["protein"] == [
        Measurement(3, "g", "per_100_g", "  ProTein  PER 100G ", " 3 g ")
    ]
    assert submission.measurements["sodium"][0].value == 0


def test_inline_bases_units_and_non_nutrient_percentages():
    result, warnings = parse_nutrition(
        "Sodium per 100 ml: 1,000 mg, Energy 418.4 kJ per serving, Iron [mg] 2.5, "
        "Protein 12 kg, Trans fat 1.2%. % RDA: Added sugar 20 g",
        {},
    )
    assert warnings == ["NUTRIENT_INVALID"]
    assert set(result) == {"sodium", "energy", "iron"}
    assert result["sodium"][0].value == 1000
    assert result["sodium"][0].basis == "per_100_ml"
    assert result["energy"][0].value == 100
    assert result["energy"][0].basis == "per_serving"
    assert result["iron"][0].basis == "unknown"
    assert result["iron"][0].original == "Iron [mg] 2.5"


def test_decimal_portion_at_maximum_is_valid():
    result, warnings = parse_nutrition(
        "Per serving: Protein 10.29 g", {}, serve_size="10.29 g"
    )
    assert warnings == []
    assert result["protein"][0].value == 100


@pytest.mark.parametrize(
    "text", ["Calories 14% RDA", "Sodium (mg) 12 % RDA", "Calories 5% daily value"]
)
def test_percentages_are_never_absolute_amounts(text):
    result, _ = parse_nutrition(text, {})
    assert result == {}


def test_original_measurement_uses_source_offsets_after_cleaning():
    result, warnings = parse_nutrition(
        "<b>Per 100 g:</b> Iron    [mg] ２,  Sodium\t(mg) 11", {}
    )
    assert not warnings
    assert result["iron"][0].original == "Iron    [mg] ２"
    assert result["sodium"][0].original == "Sodium\t(mg) 11"


def test_unrecognized_or_conflicting_units_do_not_produce_valid_values():
    result, warnings = parse_nutrition(
        "Calories 22 kg, Sodium (mg) 1.2 g", {"Iron (mg) per serving": "20 kcal"}
    )
    assert "NUTRIENT_INVALID" in warnings
    assert not any(r.value is not None for values in result.values() for r in values)


def test_unicode_structured_keys_preserve_original_source():
    label = parse_submission(
        {"productName": "Cereal", "Ingredients": "Oats", "Sodium Per １００ g": "３ mg"}
    )
    assert label.measurements["sodium"] == [
        Measurement(3, "mg", "per_100_g", "Sodium Per １００ g", "３ mg")
    ]


def test_explicit_serving_in_nutrition_applies_to_structured_and_free_text():
    result, warnings = parse_nutrition(
        "Serving size: 25 g. Per serving: Protein 2.5 g, Sodium 15 mg. "
        "Per 100 ml: Protein 8 g.",
        {"Protein per serving": "2.5 g"},
        size="500 ml",
    )
    assert not warnings
    assert result["protein"] == [
        Measurement(10, "g", "per_100_g", "Protein per serving", "2.5 g"),
        Measurement(8, "g", "per_100_ml", "Nutrition Information", "Protein 8 g"),
    ]
    assert result["sodium"][0].value == 60


def test_serving_size_alone_never_assigns_a_basis():
    result, warnings = parse_nutrition(
        "Serve size: 200 ml. Sodium 30 mg. Per serving (0.2 l): Sodium 40 mg.", {}
    )
    assert not warnings
    assert [(m.basis, m.value) for m in result["sodium"]] == [
        ("unknown", 30),
        ("per_100_ml", 20),
    ]


def test_conflicting_serving_sizes_never_mix_mass_and_volume():
    result, warnings = parse_nutrition(
        "Per serving (50 ml): Protein 4 g",
        {"Protein per serving": "4 g"},
        serve_size="25 g",
    )
    assert warnings == ["NUTRITION_MISMATCH"]
    assert [(m.basis, m.value) for m in result["protein"]] == [
        ("per_100_g", 16),
        ("per_100_ml", 8),
    ]


def test_conflicting_text_portions_do_not_guess_a_serving_size():
    result, warnings = parse_nutrition(
        "Serving size: 25 g. Serving size: 50 g. Per serving: Fat 2 g", {}
    )
    assert warnings == ["NUTRITION_MISMATCH"]
    assert result["total_fat"][0].basis == "per_serving"


def test_inline_rda_percentages_do_not_discard_following_amounts():
    result, warnings = parse_nutrition(
        "Per 100 g: Iron 2 mg (12% RDA), Protein 6 g [8% daily value], "
        "Sodium 30 mg. % RDA: Fat 15 g, Serve size: 50 g",
        {"Energy per serving": "50 kcal"},
    )
    assert not warnings
    assert set(result) == {"iron", "protein", "sodium", "energy"}
    assert result["energy"][0].basis == "per_serving"
    assert result["sodium"][0].original == "Sodium 30 mg"


def test_serving_headings_apply_only_to_their_own_measurements():
    result, warnings = parse_nutrition(
        "Per serving (25 g): Protein 2 g, Fat 1 g per serving. "
        "Per serving (50 ml): Protein 3 g, Fat 2 g/serve. Per serving: Protein 7 g",
        {"Protein per serving": "7 g"},
    )
    assert warnings == ["NUTRITION_MISMATCH"]
    assert [(m.basis, m.value) for m in result["protein"]] == [
        ("per_serving", 7),
        ("per_100_g", 8),
        ("per_100_ml", 6),
    ]
    assert [(m.basis, m.value) for m in result["total_fat"]] == [
        ("per_100_g", 4),
        ("per_100_ml", 4),
    ]


def test_serving_heading_after_a_line_break_is_not_a_suffix():
    result, warnings = parse_nutrition(
        "Protein 3 g\nPer serving (25 g): Energy 50 kcal", {}
    )
    assert not warnings
    assert result["protein"][0].basis == "unknown"
    assert result["protein"][0].original == "Protein 3 g"
    assert result["energy"][0].basis == "per_100_g"
    assert result["energy"][0].value == 200


def test_explicit_measures_override_the_section_without_changing_it():
    result, warnings = parse_nutrition(
        "Per 100 g: Sodium 10 mg per 50 g, Fat 3 g/200 ml, Protein 5 g, "
        "Iron 3 mg (per 30 g), Energy 40 kcal per serving. Per 25 g: Fibre 1 g.",
        {},
        serve_size="20 g",
    )
    assert not warnings
    assert result["sodium"][0].value == 20
    assert result["sodium"][0].original == "Sodium 10 mg per 50 g"
    assert result["total_fat"][0].basis == "per_100_ml"
    assert result["total_fat"][0].value == 1.5
    assert result["protein"][0].value == 5
    assert result["iron"][0].value == 10
    assert result["energy"][0].value == 200
    assert result["fibre"][0].value == 4


def test_unsupported_or_zero_doses_do_not_inherit_the_previous_heading():
    result, warnings = parse_nutrition(
        "Per 100 g: Sodium 10 mg per kg, Fat 2 g per 0 g, Protein 5 g", {}
    )
    assert warnings == ["NUTRIENT_INVALID"]
    assert set(result) == {"protein"}


def test_structured_measures_keep_distinct_denominators_and_precedence():
    label = parse_submission(
        {
            "productName": "Cereal",
            "Ingredients": "Oats",
            "Protein Per 25g": "2 g",
            "Protein Per 50 ml": "5 g",
            "Nutrition Information": "Per 100 g: Protein 9 g",
        }
    )
    assert "NUTRITION_MISMATCH" in label.warnings
    assert set(label.nutrients) == {"protein per 25 g", "protein per 50 ml"}
    assert label.measurements["protein"] == [
        Measurement(8, "g", "per_100_g", "Protein Per 25g", "2 g"),
        Measurement(10, "g", "per_100_ml", "Protein Per 50 ml", "5 g"),
    ]


def test_different_serving_sizes_that_normalize_to_the_same_value_agree():
    result, warnings = parse_nutrition(
        "Per serving (25 g): Protein 2 g. Per serving (50 g): Protein 4 g", {}
    )
    assert warnings == ["NUTRITION_MISMATCH"]
    assert result["protein"] == [
        Measurement(8, "g", "per_100_g", "Nutrition Information", "Protein 2 g")
    ]


def test_dose_denominators_override_heading_and_unknown_units_are_not_truncated():
    result, warnings = parse_nutrition(
        "Per 100 g: Sodium 12 mg/100 ml, Protein 6 g / 100 g, Iron 8 mg/kg, "
        "Calories 15 kcal/serve, Cholesterol (mg) 1 gram",
        {},
    )
    assert warnings == ["NUTRIENT_INVALID"]
    assert set(result) == {"sodium", "protein", "energy"}
    assert result["sodium"] == [
        Measurement(
            12, "mg", "per_100_ml", "Nutrition Information", "Sodium 12 mg/100 ml"
        )
    ]
    assert result["energy"][0].basis == "per_serving"
    assert result["protein"][0].original == "Protein 6 g / 100 g"


def test_impossible_salt_mass_is_rejected_before_sodium_conversion():
    result, warnings = parse_nutrition(
        "Per 100 g: Salt 120 g. Per 100 ml: Salt 1 g", {}
    )
    assert warnings == ["NUTRIENT_INVALID"]
    assert [(m.basis, m.value) for m in result["sodium"]] == [
        ("per_100_g", None),
        ("per_100_ml", 400),
    ]


def test_unbracketed_inline_percentages_do_not_hide_other_nutrients():
    result, warnings = parse_nutrition(
        "Energy 500 kcal 25% RDA, Sodium 120 mg 6% daily value, Fat 3 g. "
        "% Contribution to RDA: Protein 10 g",
        {},
    )
    assert not warnings
    assert set(result) == {"energy", "sodium", "total_fat"}


def test_ranges_are_not_reported_as_exact_quantities():
    result, warnings = parse_nutrition(
        "Per 100 g: Sodium (mg) 10–15 mg, Protein 2 g to 4 g, Calories 150-200, Fat 1 g",
        {},
    )
    assert warnings == ["NUTRIENT_INVALID"]
    assert set(result) == {"total_fat"}


@pytest.mark.parametrize("amount", ["9" * 400, "0." + "0" * 400 + "1"])
def test_unrepresentable_values_do_not_become_infinity_or_zero(amount):
    result, warnings = parse_nutrition(None, {"Iron (mg)": amount})
    assert warnings == ["NUTRIENT_INVALID"]
    assert result["iron"][0].value is None


def test_compare_only_compatible_normalized_observations():
    baseline, _ = parse_nutrition(None, {"Sodium Per 100 g": "8 mg"})
    for fields, size, changed in [
        ({"Sodium Per Pack": "16 mg"}, "200 g", False),
        ({"Sodium Per Pack": "17 mg"}, "200 g", True),
        ({"Sodium Per 100 g": "0.008 g"}, None, False),
        ({"Sodium Per 100 ml": "9 mg"}, None, False),
        ({"Sodium Per 100 g": "-9 mg"}, None, False),
        ({"Sodium (mg)": "9"}, None, False),
        ({"Iron Per 100 g": "9 mg"}, None, False),
    ]:
        submitted, _ = parse_nutrition(None, fields, size=size)
        assert nutrition_changed(baseline, submitted) is changed

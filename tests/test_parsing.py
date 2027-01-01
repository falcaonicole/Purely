import json
from pathlib import Path

import pytest

from app.api.submission import parse_submission
from app.domain.ingredients import UnparseableIngredients, parse_ingredients
from app.domain.nutrition import Measurement
from app.domain.text import product_name_key


def marketplace(name):
    path = Path(__file__).parent / "fixtures" / f"{name}.json"
    return parse_submission(json.loads(path.read_text()))


def test_diet_coke_reference_label():
    items, warnings = parse_ingredients(
        "Carbonated Water, Acidity Regulators (338, 331(iii)), Sweeteners (951, 950), "
        "Preservative (211), Caffeine (10 mg/100 g), Colour (150d), "
        "Flavours (Natural Flavouring Substances)."
    )
    assert not warnings
    assert [(i.key, i.functional_class, i.quantity) for i in items] == [
        ("name:carbonated water", None, None),
        ("ins:338", "acidity regulator", None),
        ("ins:331(iii)", "acidity regulator", None),
        ("ins:951", "sweetener", None),
        ("ins:950", "sweetener", None),
        ("ins:211", "preservative", None),
        ("name:caffeine", None, "10 mg/100 g"),
        ("ins:150d", "colour", None),
        ("name:natural flavouring substances", "flavour", None),
    ]


@pytest.mark.parametrize(
    "heading",
    [
        "Natural & Nature Identical & Artificial Flavours",
        "Natural&Nature Identical&Artificial Flavours",
        "Contains Added Natural and Nature-Identical Flavors",
        "Artificial and Natural Flavouring Substances",
    ],
)
def test_combined_flavour_descriptions_keep_only_named_children(heading):
    items, warnings = parse_ingredients(f"Sugar, {heading} (Blueberry, Cheese).")
    assert not warnings
    assert [(i.name, i.functional_class) for i in items] == [
        ("Sugar", None),
        ("Blueberry", "flavour"),
        ("Cheese", "flavour"),
    ]


def test_flavour_spellings_keep_first_label_and_distinct_modifiers():
    items, _ = parse_ingredients(
        "Natural Flavoring substances, Natural Flavouring Substances, "
        "Artificial Flavoring Substances, Natural Flavors, Natural Flavours, "
        "Flavorless oil"
    )
    assert [(i.key, i.name) for i in items] == [
        ("name:natural flavouring substances", "Natural Flavoring substances"),
        ("name:artificial flavouring substances", "Artificial Flavoring Substances"),
        ("name:natural flavours", "Natural Flavors"),
        ("name:flavorless oil", "Flavorless oil"),
    ]


def test_layered_dessert_with_broken_footnote_and_missing_comma():
    label = marketplace("layered-dessert")
    items = {i.name: i for i in label.parsed_ingredients}
    assert list(items) == [
        "Water",
        "Milk Solids",
        "Sugar",
        "Cocoa Solids",
        "Liquid Glucose",
        "440",
        "331 (Iii)",
        "Salt",
        "Refined Wheat Flour (Maida)",
        "Pharma Sugar",
        "Butter",
        "Cocoa Powder",
        "Condensed Milk",
        "Dark Chocolate",
        "Chocolate",
        "469",
        "477",
        "471",
        "472a",
        "466",
        "412",
        "407",
        "Palm Oil",
        "Palm Kernel Oil",
        "322(1)",
        "476",
        "Ethyl Vanillin",
    ]
    assert items["Water"].section == "Inner Layer (70%)"
    assert items["Water"].quantity is None
    assert items["Salt"].parents == ("Caramel Confectionary (17%)",)
    assert items["Butter"].parents == ("Fudge Brownie Pieces (17%)",)
    assert items["Palm Oil"].parents == ("Edible Vegetable Oil",)
    assert items["Ethyl Vanillin"].section == "Outer Layer (30%)"
    assert items["Ethyl Vanillin"].functional_class == "flavour"
    assert "STRAY_CLOSING_BRACKET" in label.warnings
    assert "MISSING_INGREDIENT_SEPARATOR" in label.warnings
    assert "AMBIGUOUS_INS_SUFFIX" in label.warnings
    assert "Ds] in Ingredients" in label.ingredients


@pytest.mark.parametrize("suffix", ["", " ()", " ( )", " (0.1%)", " (N/A)"])
def test_added_flavour_without_a_named_child_keeps_outer_name(suffix):
    items, _ = parse_ingredients(
        f"Contains Added Artificial Flavoring Substances{suffix}. Contains: Milk, Eggs."
    )
    assert [i.name for i in items] == ["Artificial Flavoring Substances"]


def test_named_flavours_with_multiple_children_and_percentage_headings():
    items, warnings = parse_ingredients(
        "Inner Layer [70.5 %]: Water. Outer Layer (29.5%): "
        "Contains Added Artificial Flavouring Substances [Vanillin, Cocoa], "
        "Salt. May contain milk."
    )
    assert not warnings
    assert [(i.name, i.functional_class) for i in items] == [
        ("Water", None),
        ("Vanillin", "flavour"),
        ("Cocoa", "flavour"),
        ("Salt", None),
    ]


def test_stray_closing_brackets_leave_valid_groups_and_allergen_boundary_intact():
    items, warnings = parse_ingredients(
        "Water], Sugar, Emulsifier [322]). Contains: Soy."
    )
    assert [i.key for i in items] == ["name:water", "name:sugar", "ins:322"]
    assert warnings == ["STRAY_CLOSING_BRACKET"]


def test_annotations_and_explicit_conjunctions_do_not_imply_a_missing_comma():
    items, warnings = parse_ingredients(
        "Milk (Cow) Powder (10%) (From Cow Milk), Filling (Sugar, Butter) "
        "and Coating (15%) (Chocolate, Salt)"
    )
    assert not warnings
    assert [i.name for i in items] == [
        "Milk (Cow) Powder (From Cow Milk)",
        "Sugar",
        "Butter",
        "Chocolate",
        "Salt",
    ]


def test_milano_compounds_and_rda():
    label = marketplace("milano")
    items = {i.key: i for i in label.parsed_ingredients}
    assert not label.warnings
    assert list(items) == [
        "name:refined wheat flour (maida)",
        "name:sugar",
        "name:cocoa solids",
        "name:cocoa butter",
        "name:dextrose",
        "name:soy lecithin",
        "name:artificial flavouring substances - vanilla",
        "name:refined palm oil",
        "name:invert sugar syrup",
        "name:liquid glucose",
        "name:butter",
        "ins:503(ii)",
        "ins:500(ii)",
        "name:skimmed milk powder",
        "name:iodised salt",
        "ins:472e",
        "name:artificial flavouring substances - chocolate",
    ]
    assert len(items) == len(label.parsed_ingredients)
    assert items["name:soy lecithin"].parents == ("Chocolate (26%)",)
    assert items["name:soy lecithin"].functional_class == "emulsifier"
    assert items["name:refined wheat flour (maida)"].label_text.endswith("(Maida)")
    assert label.measurements["energy"] == [
        Measurement(518, "kcal", "per_100_g", "Energy Per 100 g", "518 kcal")
    ]
    assert label.measurements["total_sugar"][0].value == 31.5


def test_tim_tam_sources_and_footnotes():
    label = marketplace("tim-tam")
    assert (
        label.name_key
        == "bars biscuit chocolate coating flavour milk original tam tim with"
    )
    assert (label.country, label.size) == ("Australia", "163 g")
    assert set(label.warnings) == {"NUTRITION_MISSING", "SELLER_MISSING"}
    keys = [i.key for i in label.parsed_ingredients]
    assert keys[-4:] == ["ins:476", "name:salt", "name:flavouring", "ins:223"]
    assert "name:palm oil" in keys
    assert "name:shea and/or sal" in keys
    assert not {"name:soy", "name:wheat", "name:sulphites", "name:egg"} & set(keys)
    assert label.parsed_ingredients[-1].label_text == "E223 (Sulphites)"


def test_maggi_sections_and_ambiguous_code():
    label = marketplace("maggi")
    assert label.size == "70 g"
    assert label.seller.startswith("Commodum")
    items = {i.key: i for i in label.parsed_ingredients}
    assert len(items) == len(label.parsed_ingredients)
    assert items["ins:508"].section == "Noodles"
    assert items["ins:451(1)"].label_text == "451(1)"
    assert "ins:451(i)" not in items
    assert "AMBIGUOUS_INS_SUFFIX" in label.warnings
    assert items["name:nutmeg powder"].section == "Masala Tastemaker"
    assert items["name:onion powder"].parents == ("Mixed Spices (26.2%)",)
    assert "name:mixed spices" not in items
    assert "name:mineral" in items
    assert "name:mineral and wheat gluten" not in items
    assert label.measurements["sodium"] == [
        Measurement(
            1000, "mg", "unknown", "nutrition information", "Sodium (mg) 1000.0"
        )
    ]


def test_name_keys_preserve_variants_and_ignore_order_and_packaging():
    key = product_name_key("Coca-Cola Diet Coke Soft Drink")
    assert key == "coca coke cola diet"
    assert (
        product_name_key("ＣＯＫＥ diet Cola Coca Coke (500 ml) Bottle Pack of 2")
        == key
    )
    assert len({product_name_key(n) for n in ["Diet Coke", "Coke Zero", "Coke"]}) == 3
    assert (
        product_name_key("Light Sugar-Free Classic Lime 1.5 L Pouch")
        == "classic free light lime sugar"
    )
    assert product_name_key("Bottlebrush 100g") == "bottlebrush"
    assert product_name_key("Bottle") == "bottle"


def test_mixed_groups_sections_and_normalization():
    items, warnings = parse_ingredients(
        "<b>Ingredients:</b> Base: Ｓａｌｔ;\n Sauce [Tomato, Herbs {Basil; Oregano}], "
        "Emulsifiers (Soy lecithin, E ４７６ & INS 472 E and 1234 (iv)) and "
        "Colours (150d), salt, 476. May also contain milk, nuts."
    )
    assert not warnings
    assert [item.key for item in items] == [
        "name:salt",
        "name:tomato",
        "name:basil",
        "name:oregano",
        "name:soy lecithin",
        "ins:476",
        "ins:472e",
        "ins:1234(iv)",
        "ins:150d",
    ]
    assert all(i.section == "Base" for i in items)
    assert items[2].parents == ("Sauce", "Herbs")
    assert items[-2].functional_class == "emulsifier"
    assert items[-1].functional_class == "colour"


@pytest.mark.parametrize(
    "text",
    [
        "Sugar (milk, wheat",
        "Sugar) (milk",
        "Oil [soy)",
        "Oil {[(soy])}",
        "Ingredients: ...",
        "May contain milk, nuts",
        "Ingredients: (10%)",
        "(" * 1000 + "Salt" + ")" * 1000,
    ],
)
def test_unusable_labels(text):
    with pytest.raises(UnparseableIngredients):
        parse_ingredients(text)


def test_codes_with_annotations_and_mixed_named_ingredients():
    items, warnings = parse_ingredients(
        "Emulsifiers (E 322 (i) (Soy), 322(i), E 322), "
        "Sweeteners (Aspartame and Acesulfame K), "
        "Oils (Palm and/or Sunflower), Flour (contains wheat, milk), 100 g"
    )
    assert warnings == []
    assert [item.key for item in items] == [
        "ins:322(i)",
        "ins:322",
        "name:aspartame",
        "name:acesulfame k",
        "name:palm and/or sunflower",
        "name:flour",
    ]
    assert items[0].label_text == "E 322 (i) (Soy)"
    assert items[0].name == "E 322 (i)"
    assert items[3].functional_class == "sweetener"


def test_quantity_is_context_and_aliases_count_once():
    items, warnings = parse_ingredients(
        "Caffeine 10 mg/100 g, Salt 0.3%, Caffeine (5 mg), "
        "E 503(ii), INS 503 (ii), 503(II)"
    )
    assert not warnings
    assert [(i.key, i.quantity) for i in items] == [
        ("name:caffeine", "10 mg/100 g"),
        ("name:salt", "0.3%"),
        ("ins:503(ii)", None),
    ]


def test_nested_compound_with_one_child_group_and_ingredient_modifiers():
    items, warnings = parse_ingredients(
        "Coating (Chocolate (Cocoa, Sugar)), Wheat Flour (Maida) (52%), "
        "Milk (cow) powder, Milk (cow) solids, Lecithin (E322) (Soy)"
    )
    assert not warnings
    assert [i.key for i in items] == [
        "name:cocoa",
        "name:sugar",
        "name:wheat flour (maida)",
        "name:milk (cow) powder",
        "name:milk (cow) solids",
        "ins:322",
    ]
    assert items[0].parents == ("Coating", "Chocolate")
    assert items[2].quantity == "52%"
    assert items[3].label_text == "Milk (cow) powder"


def test_minor_ingredients_and_allergen_advice_are_distinct():
    items, _ = parse_ingredients(
        "Oats, contains 2% or less of: Salt, Cocoa, E500 1%. "
        "Allergy advice: May also contain milk, peanuts."
    )
    assert [(i.key, i.quantity) for i in items] == [
        ("name:oats", None),
        ("name:salt", None),
        ("name:cocoa", None),
        ("ins:500", "1%"),
    ]


def test_functional_headings_and_multiword_names():
    items, _ = parse_ingredients(
        "Emulsifier (Mono and diglycerides of fatty acids), "
        "Sweeteners: E951 and E950. Contains added flavour: Vanilla"
    )
    assert [(i.key, i.functional_class) for i in items] == [
        ("name:mono and diglycerides of fatty acids", "emulsifier"),
        ("ins:951", "sweetener"),
        ("ins:950", "sweetener"),
        ("name:vanilla", "flavour"),
    ]


def test_multipack_counts_do_not_change_identity():
    for name in (
        "Diet Coke 6x330ml",
        "Diet Coke 6 × 330 ml",
        "Diet Coke 330ml x 6",
        "Diet Coke (Pack of 6 x 330 ml)",
        "Diet Coke 330ml × 6 Pack",
        "Diet_Coke_330ml_Bottle",
        "Diet Coke 6-pack",
    ):
        assert product_name_key(name) == "coke diet"
    assert product_name_key("Coke X Zero 330 ml") == "coke x zero"


def test_adjacent_code_groups_keep_suffixes_and_quantities():
    items, warnings = parse_ingredients(
        "Sweeteners (951) (950), E500(ii) 0.2%, Chocolate (26%) [Cocoa powder]"
    )
    assert not warnings
    assert [i.key for i in items] == [
        "ins:951",
        "ins:950",
        "ins:500(ii)",
        "name:cocoa powder",
    ]
    assert items[2].quantity == "0.2%"
    assert items[3].parents == ("Chocolate (26%)",)


def test_empty_functional_group_is_not_an_ingredient():
    with pytest.raises(UnparseableIngredients):
        parse_ingredients("Emulsifiers ()")


def test_functional_heading_applies_to_names_and_codes_until_end_of_clause():
    items, _ = parse_ingredients(
        "Filling: Sugar, Sweeteners: Aspartame and Acesulfame K, INS 951. "
        "Caffeine (10 mg/100 g); Colours: E150d, Caramel. Salt"
    )
    assert [(item.key, item.functional_class) for item in items] == [
        ("name:sugar", None),
        ("name:aspartame", "sweetener"),
        ("name:acesulfame k", "sweetener"),
        ("ins:951", "sweetener"),
        ("name:caffeine", None),
        ("ins:150d", "colour"),
        ("name:caramel", "colour"),
        ("name:salt", None),
    ]
    assert all(item.section == "Filling" for item in items)


def test_percent_prefix_and_conjunction_keep_distinct_names():
    items, _ = parse_ingredients(
        "2% Milk, 0.5% Salt, Sugar and Water, Natural and Artificial Flavours, "
        "Oils (Palm and/or Sunflower)"
    )
    assert [(i.key, i.quantity) for i in items] == [
        ("name:milk", "2%"),
        ("name:salt", "0.5%"),
        ("name:sugar", None),
        ("name:water", None),
        ("name:natural and artificial flavours", None),
        ("name:palm and/or sunflower", None),
    ]


def test_nested_headings_are_scoped_to_their_compound_and_clause():
    items, warnings = parse_ingredients(
        "Base: Sweeteners: Aspartame and INS: 950. "
        "Chocolate (26%) [Cocoa, Emulsifiers: E322 & INS: 476; Salt], "
        "Coating (Flavour: Vanilla), Sugar, E 476."
    )
    assert not warnings
    assert [(i.key, i.functional_class) for i in items] == [
        ("name:aspartame", "sweetener"),
        ("ins:950", "sweetener"),
        ("name:cocoa", None),
        ("ins:322", "emulsifier"),
        ("ins:476", "emulsifier"),
        ("name:salt", None),
        ("name:vanilla", "flavour"),
        ("name:sugar", None),
    ]
    assert all(i.section == "Base" for i in items)
    assert items[4].parents == ("Chocolate (26%)",)
    assert items[6].parents == ("Coating",)
    assert not items[7].parents


def test_inline_functional_classes_use_the_same_keys_as_grouped_codes():
    items, warnings = parse_ingredients(
        "Preservatives INS: 211 & E202, Salt, Colour E150d, "
        "Acidity regulator 330 and Sweetener INS 951, "
        "Preservative (211, 202), Colour (150d), INS 330, E951"
    )
    assert not warnings
    assert [(i.key, i.functional_class) for i in items] == [
        ("ins:211", "preservative"),
        ("ins:202", "preservative"),
        ("name:salt", None),
        ("ins:150d", "colour"),
        ("ins:330", "acidity regulator"),
        ("ins:951", "sweetener"),
    ]


@pytest.mark.parametrize(
    "note", ["Allergen Info: Milk, Eggs", "Allergen: Soy", "Allergy Advice: Nuts"]
)
def test_allergen_headings_never_add_ingredients(note):
    items, _ = parse_ingredients(f"Water, Sugar. {note}")
    assert [i.key for i in items] == ["name:water", "name:sugar"]


def test_bracket_depth_limit_is_inclusive():
    items, _ = parse_ingredients("(" * 32 + "Salt" + ")" * 32)
    assert [i.key for i in items] == ["name:salt"]
    with pytest.raises(UnparseableIngredients):
        parse_ingredients("(" * 33 + "Salt" + ")" * 33)


def test_source_annotations_and_code_prefixes_are_not_section_titles():
    items, warnings = parse_ingredients(
        "Base: Oil (source: soy), Lecithin (derived from sunflower and soy), "
        "Colours (INS : 150d & E : 160a), Allergen-free herbs. Allergen: Eggs"
    )
    assert not warnings
    assert [i.key for i in items] == [
        "name:oil",
        "name:lecithin",
        "ins:150d",
        "ins:160a",
        "name:allergen-free herbs",
    ]
    assert items[0].label_text == "Oil (source: soy)"
    assert all(i.section == "Base" for i in items)
    assert items[2].functional_class == items[3].functional_class == "colour"


@pytest.mark.parametrize(
    "heading", ["2 % or less of", "less than 1.5 % of", "2% or less", "less than 2%"]
)
def test_minor_and_added_ingredients_are_not_allergen_disclosures(heading):
    items, _ = parse_ingredients(
        f"Oats, contains {heading}: Salt, Cocoa. Contains added preservatives "
        "(INS 211, E202) and Colours (150d). Contains: Milk, Wheat."
    )
    assert [item.key for item in items] == [
        "name:oats",
        "name:salt",
        "name:cocoa",
        "ins:211",
        "ins:202",
        "ins:150d",
    ]
    assert items[3].functional_class == "preservative"


def test_adjacent_functional_groups_keep_names_and_exclude_source_notes():
    items, _ = parse_ingredients(
        "Sweeteners (951) (Acesulfame K), Colours (E100) (Caramel, E150d), "
        "Emulsifier (E322) (Soy), Salt"
    )
    assert [(i.key, i.functional_class) for i in items] == [
        ("ins:951", "sweetener"),
        ("name:acesulfame k", "sweetener"),
        ("ins:100", "colour"),
        ("name:caramel", "colour"),
        ("ins:150d", "colour"),
        ("ins:322", "emulsifier"),
        ("name:salt", None),
    ]


def test_spaced_alternatives_and_decimals_are_not_individual_additives():
    items, _ = parse_ingredients(
        "Oil (Palm and / or Sunflower), Palm and/or Sunflower, 123.45, Salt"
    )
    assert [i.key for i in items] == ["name:palm and/or sunflower", "name:salt"]
    assert items[0].parents == ("Oil",)
    assert items[0].label_text == "Palm and / or Sunflower"


def test_code_annotations_do_not_suppress_separate_ingredients():
    items, _ = parse_ingredients(
        "Lecithin (Soy) (E322), Caramel (Colour E150d), "
        "Contains added flavouring substances (Vanilla), Soy, Egg"
    )
    assert [(i.key, i.functional_class) for i in items] == [
        ("ins:322", None),
        ("ins:150d", "colour"),
        ("name:vanilla", "flavour"),
        ("name:soy", None),
        ("name:egg", None),
    ]
    assert items[1].parents == ("Caramel",)
    assert items[3].parents == ()


@pytest.mark.parametrize("separator", [" - ", "-", " – ", "—"])
def test_inline_class_code_deduplicates_without_stripping_named_ingredients(separator):
    items, warnings = parse_ingredients(
        f"Emulsifier{separator}E322, INS 322, Emulsifier{separator}E471, "
        "Raising Agent - INS 500(ii), Artificial Flavouring - Vanilla"
    )
    assert not warnings
    assert [(i.key, i.functional_class) for i in items] == [
        ("ins:322", "emulsifier"),
        ("ins:471", "emulsifier"),
        ("ins:500(ii)", "raising agent"),
        ("name:artificial flavouring - vanilla", None),
    ]
    assert items[0].label_text == f"Emulsifier{separator}E322"


def test_search_keys_retain_all_origins_and_positions(caplog):
    from app.domain.ingredients import parse_label_items

    items, order, _ = parse_label_items(
        "Acidity Regulator (INS 330, INS 296), Citric Acid (INS-330), E330, "
        "Raising Agent (500(ii)), Colour (150D), Emulsifier (Soy   Lecithin), "
        "Vegetable Oil (Palm) (2%), , N/A, !!!, Tartaric Acid 2%, 330"
    )
    assert [i.key for i in items] == [
        "ins:330",
        "ins:296",
        "ins:500(ii)",
        "ins:150d",
        "name:soy lecithin",
        "name:vegetable oil (palm)",
        "name:tartaric acid",
    ]
    assert order == [0, 1, 0, 0, 2, 3, 4, 5, 6, 0]
    assert items[0].inputs == (
        "Acidity Regulator (INS 330, INS 296)",
        "Citric Acid (INS-330)",
        "E330",
        "330",
    )
    assert items[0].code_names == ("Citric Acid",)
    assert items[1].inputs == (items[0].inputs[0],)
    assert "ingredient_skipped=empty" in caplog.text
    assert "ingredient_skipped=junk" in caplog.text
    assert "Citric Acid" not in caplog.text

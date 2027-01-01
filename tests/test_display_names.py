"""Name formatting belongs to Python, including for previously imported data."""

import pytest

from app.api.submission import parse_submission
from app.config import Settings
from app.db.analysis import PostgresAnalysis
from app.domain.analysis import AnalysisResult
from app.domain.text import display_name


@pytest.mark.parametrize(
    "raw,expected",
    [
        (" cITRic   aCID (330) ", "Citric Acid (330)"),
        ("sodium bicarbonate (500(II))", "Sodium Bicarbonate (500(ii))"),
        ("cArAMEL (150D)", "Caramel (150d)"),
        ("160a(i)", "160a(i)"),
        ("CHILD'S milk-CHOCOLATE", "Child's Milk-Chocolate"),
        ("lemon\tsoda 250 ML", "Lemon Soda 250 ml"),
        ("baking mix 1.5 KG", "Baking Mix 1.5 kg"),
        ("vegetable oil (palm)", "Vegetable Oil (Palm)"),
    ],
)
def test_display_name_is_idempotent(raw, expected):
    assert display_name(raw) == expected
    assert display_name(expected) == expected


@pytest.mark.asyncio
async def test_cached_imports_are_formatted_without_rewriting_the_database(pool):
    await pool.execute("""
        INSERT INTO ingredients(ing_standard_name, is_ing_analysed)
            VALUES ('sODIUM   bicarbonate (500(ii))', true);
        INSERT INTO ingredient_analysis(ing_id,llm) VALUES (1,'test');
        INSERT INTO ingredient_alias(ing_id,alias_name) VALUES (1,'baking soda');
        INSERT INTO products(prd_name, normalized_prd_name, ingredients_id_list)
            VALUES ('baKING   mix 250 G', 'baking mix', ARRAY[1]);
    """)
    caller = await pool.fetchval(
        "INSERT INTO web_clients(token_hash) VALUES ('test') RETURNING web_client_id"
    )
    raw = {"productName": "BAKING MIX 250 g", "Ingredients": "Baking Soda"}
    result = await PostgresAnalysis(pool, Settings()).submit(
        caller, raw, parse_submission(raw)
    )
    assert isinstance(result, AnalysisResult)
    assert result.prd_id == 1 and result.job_id is None
    assert result.prd_name == "Baking Mix 250 g"
    assert result.ingredients[0].ing_standard_name == "Sodium Bicarbonate (500(ii))"
    assert result.ingredients[0].ing_canonical_name_list == ["baking soda"]
    assert await pool.fetchval("SELECT prd_name FROM products") == "baKING   mix 250 G"
    assert (
        await pool.fetchval("SELECT ing_standard_name FROM ingredients")
        == "sODIUM   bicarbonate (500(ii))"
    )

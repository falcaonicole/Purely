"""Integration checks against the same DDL that initializes a fresh installation."""

import asyncio
import json
from pathlib import Path

import asyncpg
import pytest

from app.api.submission import parse_submission
from app.db.ingredients import ReviewRequired, product_ingredient_ids, retire_ingredient
from app.db.products import save_product, search_products

pytestmark = pytest.mark.asyncio
ROOT = Path(__file__).parents[1]
RAW = {
    "productName": "Sample Grain Flour 200 g",
    "Ingredients": "Oats, Salt, Oats",
    "Country of Origin": "India",
    "Seller": "Sample Shop",
    "brand": "Grain Co",
    "Unit": "200 g",
    "price": 12.5,
    "Sodium Per 100 g": "8 mg",
    "Unmapped": {"token": "secret"},
}


async def save(conn, raw):
    return await save_product(conn, raw, parse_submission(raw))


async def test_manual_setup(pool):
    assert (ROOT / "sql/02_create_tables.sql").read_bytes() == (
        ROOT / "docs/schema.md"
    ).read_bytes()
    tables = await pool.fetch(
        "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"
    )
    assert {r["tablename"] for r in tables} == {
        "products",
        "ingredients",
        "ingredient_alias",
        "ins_registry",
        "ingredient_analysis",
        "contaminants",
        "product_contaminants",
        "web_clients",
        "request_details",
    }
    for table in tables:
        assert await pool.fetchval(f"SELECT count(*) FROM {table['tablename']}") == 0
    assert await pool.fetchval("SELECT yp_clean_list(ARRAY[]::text[])")
    assert not await pool.fetchval("SELECT yp_clean_list(ARRAY[['a','b']])")
    assert not await pool.fetchval("SELECT yp_clean_list(ARRAY['a',NULL])")
    assert not await pool.fetchval("SELECT yp_clean_list(ARRAY[' '])")
    assert await pool.fetchval(
        "SELECT EXISTS(SELECT FROM pg_indexes WHERE schemaname=current_schema() AND indexname='products_name_trgm_idx')"
    )


async def test_label_positions_survive_retirement_and_report_missing_references(pool):
    async with pool.acquire() as conn:
        product = await save(conn, RAW)
        oats, salt = product.ingredient_ids
        assert oats != salt
        assert await product_ingredient_ids(conn, product.product_id) == (oats, salt)
        await conn.execute("UPDATE products SET prd_health_score=75")
        await retire_ingredient(conn, oats)
        assert await conn.fetchval("SELECT prd_health_score FROM products") is None
        with pytest.raises(ReviewRequired, match="INACTIVE_INGREDIENT"):
            await save(conn, RAW)
        await conn.execute("DELETE FROM ingredients WHERE ing_id=$1", salt)
        rows = await conn.fetch("SELECT * FROM product_label_items ORDER BY position")
        assert [
            (r["position"], r["ing_id"], r["is_active"], r["missing_reference"])
            for r in rows
        ] == [(1, oats, False, False), (2, salt, None, True)]


async def test_registered_codes_names_and_aliases_resolve_to_one_id(pool):
    async with pool.acquire() as conn:
        ing_id = await conn.fetchval(
            "INSERT INTO ingredients(ing_standard_name) VALUES ('Sodium bicarbonate') RETURNING ing_id"
        )
        await conn.execute(
            "INSERT INTO ins_registry(ing_id,ins_code,additive_name) VALUES ($1,'500(ii)','Sodium bicarbonate')",
            ing_id,
        )
        await conn.execute(
            "INSERT INTO ingredient_alias(ing_id,alias_name) VALUES ($1,'Baking soda')",
            ing_id,
        )
        result = await save(
            conn,
            {
                **RAW,
                "Ingredients": "Sodium Bicarbonate, E500(II), Baking Soda, INS 500(ii)",
            },
        )
        assert result.ingredient_ids == (ing_id,)
        assert await conn.fetchval("SELECT count(*) FROM ingredients") == 1
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM product_label_items WHERE ins_code='500(ii)'"
            )
            == 1
        )


@pytest.mark.parametrize(
    "change",
    [
        {"Unit": "400 g"},
        {"Unit": None},
        {"Seller": "Other"},
        {"Country of Origin": "US"},
        {"sku": "B"},
        {"productName": "  SAMPLE   grain\tflour  200 G  "},
    ],
)
async def test_same_product_name_reuses_one_product(pool, change):
    async with pool.acquire() as conn:
        first = await save(conn, RAW)
        other = await save(conn, RAW | change)
        assert not other.created and first.product_id == other.product_id
        repeat = await save(conn, RAW | {"price": 39})
        assert not repeat.created and repeat.product_id == first.product_id
        row = await conn.fetchrow(
            "SELECT * FROM products WHERE prd_id=$1", first.product_id
        )
        assert row["price"] == 12.5 and row["prd_size"] == "200 g"
        assert "secret" not in row["product_attributes"]
        assert (
            json.loads(row["product_attributes"])["nutrition"]["sodium"][0]["value"]
            == 8
        )


async def test_same_sku_does_not_rename_a_different_product(pool):
    async with pool.acquire() as conn:
        first = await save(conn, RAW | {"SKU": "A"})
        changed = await save(
            conn,
            RAW | {"SKU": "A", "productName": "Whole Grain Flour", "brand": "GRAIN CO"},
        )
        assert first.product_id != changed.product_id
        assert changed.product_id in await search_products(
            conn, "Grain Flour Whole", "grain co"
        )
        assert await search_products(conn, "Grain Flour Whole", "other") == []
        assert (
            await conn.fetchval(
                "SELECT normalized_prd_name FROM products WHERE prd_id=$1",
                changed.product_id,
            )
            == "flour grain whole"
        )


@pytest.mark.parametrize("sku", [None, "A"])
async def test_concurrent_inserts_publish_once(pool, sku):
    async def writer():
        async with pool.acquire() as conn:
            return await save(conn, RAW | {"sku": sku})

    products = await asyncio.gather(*(writer() for _ in range(6)))
    assert len({p.product_id for p in products}) == 1
    assert sum(p.created for p in products) == 1
    assert await pool.fetchval("SELECT count(*) FROM ingredients") == 2


@pytest.mark.parametrize("fixture", ["maggi", "milano", "tim-tam", "layered-dessert"])
async def test_marketplace_round_trip_with_trusted_test_registry(pool, fixture):
    raw = json.loads((ROOT / f"tests/fixtures/{fixture}.json").read_text())
    label = parse_submission(raw)
    async with pool.acquire() as conn:
        for ingredient in label.parsed_ingredients:
            if ingredient.key.startswith("ins:"):
                await conn.execute(
                    """WITH i AS (
                    INSERT INTO ingredients(ing_standard_name) VALUES ($1) RETURNING ing_id)
                    INSERT INTO ins_registry(ing_id,ins_code,additive_name) SELECT ing_id,$2,$1 FROM i""",
                    "Sample additive " + ingredient.key,
                    ingredient.key[4:],
                )
        first = await save(conn, raw)
        assert len(first.ingredient_ids) == len(set(first.ingredient_ids))
        assert len(first.ingredient_ids) == len(label.parsed_ingredients)
        assert (await save(conn, raw)).product_id == first.product_id


async def test_product_contaminants_constraints_and_cascades(pool):
    async with pool.acquire() as conn:
        product = await save(conn, RAW)
        cid = await conn.fetchval(
            "INSERT INTO contaminants(contaminant_name) VALUES ('Metal') RETURNING contaminant_id"
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(
                "INSERT INTO contaminants(contaminant_name) VALUES (' metal ')"
            )
        await conn.execute(
            "INSERT INTO product_contaminants(prd_id,contaminant_id) VALUES ($1,$2)",
            product.product_id,
            cid,
        )
        assert (
            await conn.fetchval("SELECT detection_status FROM product_contaminants")
            == "unverified"
        )
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "UPDATE product_contaminants SET detection_status='unknown'"
            )
        with pytest.raises(asyncpg.RestrictViolationError):
            await conn.execute("DELETE FROM contaminants")
        await conn.execute("DELETE FROM products")
        assert not await conn.fetchval("SELECT count(*) FROM product_contaminants")


@pytest.mark.parametrize("existing", ["linked", "name", "code", "neither"])
async def test_backfill_from_either_side_or_create_and_rerun(pool, existing):
    async with pool.acquire() as conn:
        owner = None
        if existing != "neither":
            owner = await conn.fetchval(
                "INSERT INTO ingredients(ing_standard_name) VALUES ('existing') RETURNING ing_id"
            )
        if existing in {"name", "code"}:
            await conn.execute(
                "INSERT INTO ingredient_alias(ing_id,alias_name) VALUES ($1,$2)",
                owner,
                "  CiTriC   Acid (2%)  " if existing == "name" else "INS-330",
            )
        await conn.execute(
            """INSERT INTO ins_registry(ing_id,ins_code,additive_name)
               VALUES ($1,' INS 330 ',' Citric   ACID ')""",
            owner if existing == "linked" else None,
        )
        for names in ("E330, Citric Acid", "Citric Acid, INS-330", "330, 330"):
            result = await save(conn, RAW | {"Ingredients": names})
            owner = owner or result.ingredient_ids[0]
            assert result.ingredient_ids == (owner,)
        assert await conn.fetchval("SELECT ing_id FROM ins_registry") == owner
        assert await conn.fetchval("SELECT count(*) FROM ingredients") == 1
        assert await conn.fetchval("SELECT ing_standard_name FROM ingredients") == (
            "Citric Acid (330)" if existing == "neither" else "existing"
        )
        assert await conn.fetchval(
            "SELECT array_agg(yp_ingredient_key(alias_name) ORDER BY yp_ingredient_key(alias_name)) FROM ingredient_alias"
        ) == ["330", "citric acid"]


@pytest.mark.parametrize(
    "conflict", ["many", "outside", "aliases", "linked", "reverse"]
)
async def test_no_writes_when_registry_evidence_conflicts(pool, caplog, conflict):
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO ingredients(ing_standard_name) VALUES ('a'),('b');
            INSERT INTO ins_registry(ins_code,additive_name)
            VALUES ('330','citric acid'),('296','malic acid');
            INSERT INTO ingredient_alias(ing_id,alias_name) VALUES (1,'330');
        """)
        names = "Citric acid"
        if conflict == "many":
            await conn.execute("UPDATE ins_registry SET additive_name='Citric   Acid'")
        elif conflict == "outside":
            names = "E330, Malic acid (330)"
        elif conflict == "aliases":
            await conn.execute(
                "INSERT INTO ingredient_alias(ing_id,alias_name) VALUES (2,'citric acid')"
            )
        elif conflict == "linked":
            await conn.execute("UPDATE ins_registry SET ing_id=2 WHERE ins_code='330'")
        else:
            await conn.execute("UPDATE ins_registry SET ing_id=1 WHERE ins_code='296'")

        async def snapshot():
            return [
                await conn.fetch(f"SELECT * FROM {table} ORDER BY 1")
                for table in (
                    "ingredients",
                    "ins_registry",
                    "ingredient_alias",
                    "products",
                )
            ]

        before = await snapshot()
        with pytest.raises(ReviewRequired, match="AMBIGUOUS_INGREDIENT"):
            await save(conn, RAW | {"Ingredients": "New item, " + names})
        assert before == await snapshot()
        assert "ingredient_review=AMBIGUOUS_INGREDIENT" in caplog.text


async def test_parallel_registry_submissions_lock_in_one_order(pool):
    await pool.execute("""INSERT INTO ins_registry(ins_code,additive_name)
        VALUES ('330','Citric acid'), ('500(ii)','Sodium bicarbonate')""")

    async def submit(names):
        async with pool.acquire() as conn:
            return (
                await save(conn, RAW | {"productName": names, "Ingredients": names})
            ).ingredient_ids

    pairs = await asyncio.gather(
        *(
            submit(names)
            for names in [
                "E330, Sodium bicarbonate",
                "E500(ii), Citric acid",
                "Citric acid, E500(ii)",
                "Sodium bicarbonate, INS-330",
            ]
            * 3
        )
    )
    assert (
        len({pair if i % 2 == 0 else pair[::-1] for i, pair in enumerate(pairs)}) == 1
    )
    assert await pool.fetchval("SELECT count(*) FROM ingredients") == 2
    assert await pool.fetchval("SELECT count(*) FROM ingredient_alias") == 4
    assert await pool.fetchval("SELECT count(ing_id) FROM ins_registry") == 2


async def test_alias_insert_race_rolls_back_loser_and_rereads(pool, monkeypatch):
    from app.db import ingredients

    winner = await pool.fetchval(
        "INSERT INTO ingredients(ing_standard_name) VALUES ('sea salt') RETURNING ing_id"
    )
    original = ingredients.link
    calls = []

    async def race(conn, cat, owner, name, row):
        calls.append(owner)
        if len(calls) == 1:
            # A concurrent importer doesn't participate in advisory locking.
            await pool.execute(
                "INSERT INTO ingredient_alias(ing_id,alias_name) VALUES ($1,'Salt')",
                winner,
            )
        await original(conn, cat, owner, name, row)

    monkeypatch.setattr(ingredients, "link", race)
    async with pool.acquire() as conn:
        product = await save(conn, RAW | {"Ingredients": "salt"})
    assert len(calls) == 2 and calls[0] != calls[1] == winner
    assert product.ingredient_ids == (winner,)
    assert await pool.fetchval("SELECT count(*) FROM ingredients") == 1


async def test_product_name_unique_even_for_direct_inserts_and_updates(pool):
    await pool.execute(
        "INSERT INTO products(prd_name) VALUES ('Grain Flour 200 g'), ('Grain Flour 500 g')"
    )
    for variant in [
        "Grain Flour 200 g",
        "  GRAIN  flour\t200 g\n",
        "Ｇrain Flour 200 g",
    ]:
        with pytest.raises(asyncpg.UniqueViolationError) as exc:
            await pool.execute("INSERT INTO products(prd_name) VALUES ($1)", variant)
        assert exc.value.constraint_name == "products_prd_name_uq"
    with pytest.raises(asyncpg.UniqueViolationError):
        await pool.execute(
            "UPDATE products SET prd_name='grain flour 200 g' WHERE prd_name='Grain Flour 500 g'"
        )
    assert await pool.fetchval("SELECT count(*) FROM products") == 2


async def test_full_names_preserve_pack_sizes_and_word_order(pool):
    async with pool.acquire() as conn:
        results = [
            await save(conn, RAW | {"productName": name})
            for name in ["Grain Flour 200 g", "Grain Flour 500 g", "Flour Grain 200 g"]
        ]
    assert len({r.product_id for r in results}) == 3
    assert (
        await pool.fetchval("SELECT count(DISTINCT normalized_prd_name) FROM products")
        == 1
    )


async def test_different_sellers_and_skus_reuse_one_product_by_name(pool):
    async with pool.acquire() as conn:
        first = await save(conn, RAW)
        for seller, sku in [("Shop A", "M1"), ("SHOP   A", "M1"), ("Shop B", "M2")]:
            repeat = await save(conn, RAW | {"Seller": seller, "SKU": sku})
            assert repeat.product_id == first.product_id and not repeat.created
        assert await conn.fetchval("SELECT count(*) FROM products") == 1


async def test_product_name_race_with_direct_writer_rereads_winner(pool, monkeypatch):
    from app.db import products

    ingredient = await pool.fetchval(
        "INSERT INTO ingredients(ing_standard_name) VALUES ('salt') RETURNING ing_id"
    )
    original = products._insert_product
    winners = []

    async def race(*args):
        winners.append(
            await pool.fetchval(
                """INSERT INTO products (prd_name,ingredients_id_list)
               VALUES ('CEREAL', ARRAY[$1::bigint]) RETURNING prd_id""",
                ingredient,
            )
        )
        return await original(*args)

    monkeypatch.setattr(products, "_insert_product", race)
    async with pool.acquire() as conn:
        result = await save(conn, {"productName": "Cereal", "Ingredients": "Salt"})
    assert not result.created and winners == [result.product_id]
    assert await pool.fetchval("SELECT count(*) FROM products") == 1


async def test_parallel_cross_seller_submissions_reuse_one_name(pool):
    async def writer(i):
        async with pool.acquire() as conn:
            return await save(
                conn,
                RAW
                | {
                    "productName": RAW["productName"].upper()
                    if i % 2
                    else RAW["productName"],
                    "Seller": f"Store {i}",
                    "sku": "shared",
                },
            )

    rows = await asyncio.gather(*(writer(i) for i in range(10)))
    assert len({r.product_id for r in rows}) == 1
    assert sum(r.created for r in rows) == 1
    assert await pool.fetchval("SELECT count(*) FROM products") == 1

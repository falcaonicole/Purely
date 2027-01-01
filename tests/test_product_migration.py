"""Check populated upgrades without changing any shared database objects."""

from pathlib import Path

import asyncpg
import pytest

ROOT = Path(__file__).parents[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [False, True])
async def test_product_migration_only_enforces_name_uniqueness(pool, conflict):
    async with pool.acquire() as conn:
        schema = await conn.fetchval("SELECT current_schema()")
        # Recreate the previous product schema in this test's disposable namespace.
        await conn.execute("""
            DROP INDEX products_prd_name_uq;
            DROP FUNCTION yp_product_name(text);
            INSERT INTO products(prd_name,product_attributes)
              VALUES ('Sample cereal','{"listing":{"seller":"store","sku":"A"}}'),
                     ('Other cereal','{"listing":{"seller":"store","sku":"A"}}');
        """)
        tables = "SELECT tablename FROM pg_tables WHERE schemaname=current_schema() ORDER BY 1"
        before = await conn.fetch(tables)
        if conflict:
            await conn.execute(
                "INSERT INTO products(prd_name) VALUES (' SAMPLE    CEREAL ')"
            )
        script = (
            (ROOT / "sql/05_unique_product_names.sql")
            .read_text()
            .replace("public.", schema + ".")
        )
        if conflict:
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(script)
            await conn.execute("ROLLBACK")
            assert (
                await conn.fetchval("SELECT to_regclass('products_prd_name_uq')")
                is None
            )
            assert await conn.fetchval("SELECT count(*) FROM products") == 3
        else:
            await conn.execute(script)
            assert await conn.fetchval("SELECT count(*) FROM products") == 2
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(
                    "INSERT INTO products(prd_name) VALUES ('SAMPLE CEREAL')"
                )
        assert await conn.fetch(tables) == before


@pytest.mark.asyncio
async def test_deduplicate_product_ids_and_keep_each_requests_first_positions(pool):
    async with pool.acquire() as conn:
        schema = await conn.fetchval("SELECT current_schema()")
        await conn.execute("""
            INSERT INTO products(prd_name, ingredients_id_list)
            VALUES ('Ice cream', ARRAY[8, 2, 8, 3, 2]);
            INSERT INTO web_clients(token_hash) VALUES ('test');
            INSERT INTO request_details(web_client_id, prd_id, input_json)
            VALUES (1, 1, '{"label":{"ingredient_order":[0,1,0,2,1]}}'),
                   (1, 1, '{"label":{"ingredient_order":[0,1,2,3,4]}}');
        """)
        script = (
            (ROOT / "sql/06_unique_ingredient_ids.sql")
            .read_text()
            .replace("public.", schema + ".")
        )
        for _ in range(2):
            await conn.execute(script)
            assert await conn.fetchval("SELECT ingredients_id_list FROM products") == [
                8,
                2,
                3,
            ]
            rows = await conn.fetch("""
                SELECT input_json->'label'->'ingredient_order' AS positions
                FROM request_details ORDER BY request_id
            """)
            assert [row["positions"] for row in rows] == ["[0, 1, 2]", "[0, 1, 3]"]

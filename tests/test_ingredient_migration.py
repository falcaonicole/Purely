"""Upgrade checks for installations created from either 0001 definition."""

from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

ROOT = Path(__file__).parents[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["baseline", "documented", "conflicting"])
async def test_populated_upgrade(dsn, variant):
    schema = "purely_upgrade_" + uuid4().hex

    def script(path):
        sql = (ROOT / path).read_text().replace("public.", schema + ".")
        return sql.replace(schema + ".gin_trgm_ops", "public.gin_trgm_ops")

    conn = await asyncpg.connect(dsn, server_settings={"search_path": schema})
    try:
        await conn.execute(f"CREATE SCHEMA {schema}")
        await conn.execute(script("migrations/0001_baseline.sql"))
        await conn.execute("""
            INSERT INTO ingredients(ing_standard_name) VALUES ('Citric acid (330)'),('Salt');
            INSERT INTO ins_registry(ing_id,ins_code) VALUES (1,'330');
            INSERT INTO ingredients_alias(ing_id,alias_name) VALUES (1,'Sour salt');
        """)
        if variant == "documented":
            await conn.execute("""
                ALTER TABLE ins_registry ADD COLUMN additive_name VARCHAR;
                UPDATE ins_registry SET additive_name='Curated Name';
                ALTER TABLE ins_registry ALTER COLUMN additive_name SET NOT NULL;
            """)
        migration = script("sql/04_ingredient_resolution.sql")
        if variant == "conflicting":
            await conn.execute(
                "INSERT INTO ingredients_alias(ing_id,alias_name) VALUES (2,'SOUR   salt')"
            )
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(migration)
            await conn.execute("ROLLBACK")
            assert await conn.fetchval("SELECT count(*) FROM ingredients_alias") == 2
            assert await conn.fetchval("SELECT count(*) FROM ingredients") == 2
            return
        await conn.execute(migration)
        assert await conn.fetchval("SELECT additive_name FROM ins_registry") == (
            "Curated Name" if variant == "documented" else "Citric acid"
        )
        assert await conn.fetchval("SELECT ing_id FROM ingredient_alias") == 1
        await conn.execute(
            "INSERT INTO ins_registry(ins_code,additive_name) VALUES ('INS-296','Malic acid')"
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(
                "INSERT INTO ingredient_alias(ing_id,alias_name) VALUES (2,'SOUR   salt')"
            )
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(
                "INSERT INTO ins_registry(ins_code,additive_name) VALUES ('E296','Other')"
            )
    finally:
        if conn.is_in_transaction():
            await conn.execute("ROLLBACK")
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await conn.close()

"""Isolated PostgreSQL schemas shared by repository and HTTP tests."""

import os
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio

from app.config import settings as config

DDL = Path(__file__).parents[1] / "sql" / "02_create_tables.sql"


@pytest.fixture(autouse=True)
def dev_config(monkeypatch, tmp_path):
    """Tests must not use a developer's real database or provider credentials."""
    path = tmp_path / ".env.dev"
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setenv("ENVIRONMENT", "dev")
    config._read_profile.cache_clear()
    return path


@pytest.fixture(scope="session")
def dsn():
    if os.getenv("PURELY_TESTCONTAINERS") == "1":
        from testcontainers.community.postgres import PostgresContainer

        with PostgresContainer(
            "postgres:18", dbname="yours_purely_test", driver=None
        ) as pg:
            yield pg.get_connection_url()
    elif url := os.getenv("PURELY_TEST_DATABASE_URL"):
        yield url
    else:
        pytest.skip("Set PURELY_TEST_DATABASE_URL or PURELY_TESTCONTAINERS=1")


@pytest_asyncio.fixture
async def pool(dsn):
    # Redirect the manual setup to a disposable namespace, including indexes
    # and constraints. Never truncate or drop any existing application tables.
    schema = "purely_test_" + uuid4().hex
    async with asyncpg.create_pool(
        dsn,
        min_size=1,
        max_size=3,
        server_settings={"search_path": schema},
        command_timeout=10,
    ) as pool:
        await pool.execute(f"CREATE SCHEMA {schema}")
        try:
            script = DDL.read_text().replace("public.", schema + ".")
            script = script.replace(schema + ".gin_trgm_ops", "public.gin_trgm_ops")
            await pool.execute(script)
            yield pool
        finally:
            await pool.execute(f"DROP SCHEMA {schema} CASCADE")

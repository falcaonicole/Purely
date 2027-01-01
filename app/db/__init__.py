"""PostgreSQL repositories."""

import asyncpg

from app.config import Settings

type Connection = asyncpg.Connection | asyncpg.pool.PoolConnectionProxy


def create_pool(settings: Settings, *, max_size: int) -> asyncpg.Pool:
    """Use the same lock and query timeouts for the HTTP API and the worker."""
    return asyncpg.create_pool(
        settings.connection_url(),
        min_size=1,
        max_size=max_size,
        server_settings={"lock_timeout": f"{settings.database_lock_timeout_ms}ms"},
        command_timeout=settings.database_command_timeout_seconds,
    )

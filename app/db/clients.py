from typing import Protocol

import asyncpg


class Clients(Protocol):
    async def register(self, digest: bytes) -> None: ...
    async def identify(self, digest: bytes) -> int | None: ...


class PostgresClients:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    async def register(self, digest: bytes) -> None:
        await self.pool.execute(
            "INSERT INTO web_clients (token_hash) VALUES ($1)", digest.hex()
        )

    async def identify(self, digest: bytes) -> int | None:
        return await self.pool.fetchval(
            """UPDATE web_clients
               SET last_used_at = statement_timestamp(), updated_at = statement_timestamp()
               WHERE token_hash = $1 AND revoked_at IS NULL
                 AND (expires_at IS NULL OR expires_at > clock_timestamp())
               RETURNING web_client_id""",
            digest.hex(),
        )

"""Fresh PostgreSQL 16+ baseline. Legacy databases require a separate cutover."""

from pathlib import Path

from alembic import op

revision = "0001_yours_purely"
down_revision = None


def upgrade() -> None:
    # Alembic owns the transaction. asyncpg prepares one statement at a time.
    # This frozen script has no statement terminators inside the SQL function.
    script = (Path(__file__).parents[2] / "migrations/0001_baseline.sql").read_text()
    body = script.split("BEGIN;\n", 1)[1].split("\nCOMMIT;", 1)[0]
    for statement in body.split(";\n"):
        if statement.strip():
            op.execute(statement.strip().removesuffix(";"))


def downgrade() -> None:
    raise RuntimeError("The fresh baseline has no automatic destructive downgrade.")

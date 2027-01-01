"""Enable registry linking and enforce normalized alias ownership."""

from pathlib import Path

from alembic import op

revision = "0002_ingredient_resolution"
down_revision = "0001_yours_purely"


def upgrade() -> None:
    script = (
        Path(__file__).parents[2] / "sql/04_ingredient_resolution.sql"
    ).read_text()
    body = script.split("BEGIN;\n", 1)[1].split("\nCOMMIT;", 1)[0]
    for statement in body.split(";\n"):
        op.get_bind().exec_driver_sql(statement.strip().removesuffix(";"))


def downgrade() -> None:
    raise RuntimeError("Unlinked registry entries require a reviewed downgrade.")

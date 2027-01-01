"""Enforce unique full product names on the existing products table."""

from pathlib import Path

from alembic import op

revision = "0003_unique_product_names"
down_revision = "0002_ingredient_resolution"


def upgrade() -> None:
    script = (Path(__file__).parents[2] / "sql/05_unique_product_names.sql").read_text()
    body = script.split("BEGIN;\n", 1)[1].split("\nCOMMIT;", 1)[0]
    for statement in body.split(";\n"):
        op.get_bind().exec_driver_sql(statement.strip().removesuffix(";"))


def downgrade() -> None:
    raise RuntimeError(
        "Removing product name uniqueness requires a reviewed downgrade."
    )

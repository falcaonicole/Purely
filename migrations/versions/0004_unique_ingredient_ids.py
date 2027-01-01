"""Keep the first position of each resolved ingredient per product."""

from pathlib import Path

from alembic import op

revision = "0004_unique_ingredient_ids"
down_revision = "0003_unique_product_names"


def upgrade() -> None:
    script = (
        Path(__file__).parents[2] / "sql/06_unique_ingredient_ids.sql"
    ).read_text()
    body = script.split("BEGIN;\n", 1)[1].split("\nCOMMIT;", 1)[0]
    op.get_bind().exec_driver_sql(body)


def downgrade() -> None:
    raise RuntimeError(
        "The original duplicate ingredient positions cannot be restored."
    )

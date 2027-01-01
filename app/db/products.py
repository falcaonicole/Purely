"""Publish a single product per full name under READ COMMITTED."""

import json
from dataclasses import dataclass

import asyncpg

from app.db import Connection
from app.db.ingredients import ReviewRequired, resolve_ingredients
from app.domain.identity import listing_key, normalized_brand
from app.domain.submission import Submission
from app.domain.text import display_name, product_name_key

_MATCH = """
    SELECT prd_id, ingredients_id_list, normalized_brand
    FROM products WHERE yp_product_name(prd_name) = yp_product_name($1)
    FOR UPDATE
"""


@dataclass(frozen=True, slots=True)
class SavedProduct:
    product_id: int
    ingredient_ids: tuple[int, ...]
    created: bool
    ingredient_order: tuple[int, ...]


async def search_products(conn: Connection, name: str, brand: str | None) -> list[int]:
    """Return review candidates only. Fuzzy similarity cannot establish identity."""
    rows = await conn.fetch(
        """SELECT prd_id FROM products
           WHERE normalized_brand IS NOT DISTINCT FROM $1 AND normalized_prd_name OPERATOR(public.%) $2
           ORDER BY public.similarity(normalized_prd_name, $2) DESC, prd_id LIMIT 30""",
        normalized_brand(brand),
        product_name_key(name),
    )
    return [row["prd_id"] for row in rows]


async def save_product(
    conn: Connection, raw: dict[str, object], label: Submission
) -> SavedProduct:
    # A missing name cannot be locked with FOR UPDATE. Let PostgreSQL
    # arbitrate concurrent inserts, then reread the winner in a fresh snapshot.
    for _ in range(3):
        try:
            async with conn.transaction():
                return await save_product_in_transaction(conn, raw, label)
        except asyncpg.UniqueViolationError as exc:
            if exc.constraint_name != "products_prd_name_uq":
                raise
    raise ReviewRequired("AMBIGUOUS_PRODUCT")


async def save_product_in_transaction(
    conn: Connection, raw: dict[str, object], label: Submission
) -> SavedProduct:
    """Use only parsed fields. Never persist the untrusted marketplace object."""
    brand = normalized_brand(label.brand)
    if len(label.name_key.encode()) + len((brand or "").encode()) > 2400:
        raise ReviewRequired("PRODUCT_NAME_TOO_LONG")

    resolved = await resolve_ingredients(conn, label.parsed_ingredients)
    # Different names and additive codes can resolve to the same ingredient.
    first_index: dict[int, int] = {}
    for index in label.ingredient_order:
        first_index.setdefault(resolved[index], index)
    ids = tuple(first_index)
    order = tuple(first_index.values())
    row = await conn.fetchrow(_MATCH, label.name)
    if row is not None:
        if tuple(row["ingredients_id_list"]) != ids or row["normalized_brand"] != brand:
            raise ReviewRequired("PRODUCT_NAME_CONFLICT")
        return SavedProduct(row["prd_id"], ids, False, order)

    product_id = await _insert_product(conn, label, ids, brand)
    return SavedProduct(product_id, ids, True, order)


async def _insert_product(
    conn: Connection,
    label: Submission,
    ids: tuple[int, ...],
    brand: str | None,
) -> int:
    attrs = {
        "listing": listing_key(label),
        "sku": label.sku,
        "features": label.features,
        "nutrition": label.model_dump(mode="json", include={"measurements"})[
            "measurements"
        ],
    }
    product_id = await conn.fetchval(
        """INSERT INTO products (
               prd_name, normalized_prd_name, prd_brand, normalized_brand,
               prd_type, prd_image, price, country, fssai_license, ingredients_id_list,
               product_attributes, seller, prd_size, prd_serve_size, shelf_life, prd_flags, allergens
           ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb,$12,$13,$14,$15,$16,$17)
           RETURNING prd_id""",
        display_name(label.name),
        label.name_key,
        label.brand,
        brand,
        label.product_type,
        label.image,
        label.price,
        label.country,
        label.license,
        ids,
        json.dumps(attrs, allow_nan=False),
        label.seller,
        label.size,
        label.serve_size,
        label.shelf_life,
        label.flags,
        label.allergens,
    )
    return product_id

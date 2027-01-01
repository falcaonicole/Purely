"""Resolve exact label identities in the product or analysis transaction."""

import logging
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

import asyncpg

from app.db import Connection
from app.domain.ingredients import Ingredient, legacy_flavor_key
from app.domain.text import display_name

logger = logging.getLogger(__name__)


class ReviewRequired(Exception):
    """Safe reason code for a submission that cannot be published automatically."""


class CatalogueChanged(Exception):
    """Roll back the savepoint and discover the lock set again."""


@dataclass(frozen=True)
class Registry:
    id: int
    code: str
    name: str
    owner: int | None

    @property
    def standard(self) -> str:
        return f"{self.name} ({self.code})"

    @property
    def terms(self) -> set[str]:
        return {self.name, self.code, self.standard}


@dataclass
class Catalogue:
    registry: list[Registry]
    owners: dict[str, set[int]]
    aliases: dict[str, int]
    linked: dict[int, Registry]

    def matches(self, terms: set[str]) -> list[Registry]:
        return [r for r in self.registry if r.name in terms or r.code in terms]

    def ids(self, terms: Iterable[str]) -> set[int]:
        return {i for t in terms for i in self.owners.get(t, ())}


async def _owners(conn: Connection, terms: set[str]) -> list[asyncpg.Record]:
    return await conn.fetch(
        """SELECT yp_ingredient_key(alias_name) AS term, ing_id, true AS alias
           FROM ingredient_alias WHERE yp_ingredient_key(alias_name)=ANY($1::text[])
           UNION ALL
           SELECT yp_ingredient_key(ing_standard_name), ing_id, false
           FROM ingredients WHERE yp_ingredient_key(ing_standard_name)=ANY($1::text[])""",
        list(terms),
    )


async def lock_catalogue(
    conn: Connection, terms: set[str], ing_id: int | None = None
) -> Catalogue:
    """Lock registry rows by ID before locking names, including missing aliases.

    Discover indirect matches through existing aliases too. After waiting for
    locks, re-read ownership at READ COMMITTED. Never rely on the initial IDs.
    """
    initial = {row["ing_id"] for row in await _owners(conn, terms)}
    if ing_id is not None:
        initial.add(ing_id)
    records = await conn.fetch(
        """WITH direct AS (
               SELECT yp_ingredient_key(additive_name) AS name FROM ins_registry
               WHERE yp_ingredient_key(additive_name)=ANY($1::text[])
                  OR yp_ingredient_key(ins_code)=ANY($1::text[]) OR ing_id=ANY($2::bigint[])
           )
           SELECT ins_reg_id, yp_ingredient_key(ins_code) AS code,
                  yp_ingredient_key(additive_name) AS name, ing_id
           FROM ins_registry WHERE yp_ingredient_key(additive_name) IN (SELECT name FROM direct)
           ORDER BY ins_reg_id FOR UPDATE""",
        list(terms),
        list(initial),
    )
    rows = [Registry(*row) for row in records]
    keys = terms.union(*(row.terms for row in rows))
    await conn.execute(
        """SELECT pg_advisory_xact_lock(id) FROM (
               SELECT DISTINCT hashtextextended(token, 1) AS id
               FROM unnest($1::text[]) token ORDER BY id
           ) locks""",
        list(keys),
    )
    owners: dict[str, set[int]] = defaultdict(set)
    aliases = {}
    for record in await _owners(conn, keys):
        term, owner, alias = record
        owners[term].add(owner)
        if alias:
            aliases[term] = owner
    linked = {r.owner: r for r in rows if r.owner is not None}
    ids = {i for group in owners.values() for i in group} | initial
    direct_ids = {i for term in terms for i in owners[term]} | initial
    # A new alias or registry import may have become visible while waiting.
    # Restart with the expanded lock set before publishing a new identity.
    current = await conn.fetch(
        """SELECT ins_reg_id,yp_ingredient_key(ins_code),yp_ingredient_key(additive_name),ing_id
           FROM ins_registry WHERE ing_id=ANY($1::bigint[])
              OR yp_ingredient_key(ins_code)=ANY($2::text[])
              OR yp_ingredient_key(additive_name)=ANY($3::text[])""",
        list(ids),
        list(terms),
        list(terms | {r.name for r in rows}),
    )
    for record in current:
        row = Registry(*record)
        if row not in rows:
            if row.owner is None or row.owner in direct_ids or row.terms & keys:
                raise CatalogueChanged
            # An indirect name/code owner already has another registration.
            # It can only be used to reject a conflict, never as a write target.
            linked[row.owner] = row
    return Catalogue(rows, owners, aliases, linked)


async def link(
    conn: Connection,
    catalogue: Catalogue,
    ing_id: int,
    input_name: str,
    registry_row: Registry | None = None,
    *,
    synonyms: Iterable[str] = (),
) -> None:
    """Fill missing ownership only. A concurrent winner forces re-resolution."""
    terms = {input_name, *synonyms}
    if registry_row:
        terms.update((registry_row.name, registry_row.code))
    missing = sorted(t for t in terms if t not in catalogue.aliases)
    if missing:
        added = await conn.fetch(
            """INSERT INTO ingredient_alias (ing_id,alias_name)
               SELECT $1, name FROM unnest($2::text[]) name
               ON CONFLICT DO NOTHING RETURNING alias_name""",
            ing_id,
            missing,
        )
        if len(added) != len(missing):
            raise CatalogueChanged
        for term in missing:
            catalogue.aliases[term] = ing_id
            catalogue.owners.setdefault(term, set()).add(ing_id)
    if registry_row and ing_id not in catalogue.linked:
        changed = await conn.fetchval(
            """UPDATE ins_registry SET ing_id=$1, updated_on=statement_timestamp()
               WHERE ins_reg_id=$2 AND ing_id IS NULL RETURNING ing_id""",
            ing_id,
            registry_row.id,
        )
        if changed is None:
            raise CatalogueChanged
        catalogue.linked[ing_id] = registry_row


def _terms(item: Ingredient) -> set[str]:
    if item.key.startswith("ins:"):
        return {item.key[4:]}
    return {item.name.lower(), item.key[5:], legacy_flavor_key(item.key)[5:]}


def _resolve(item: Ingredient, cat: Catalogue) -> tuple[int | None, Registry | None]:
    terms = _terms(item)
    ids = cat.ids(terms)
    matches = cat.matches(terms)
    # An outside name may contradict a code, but never supplies its identity.
    outside = {name.lower() for name in item.code_names}
    evidence = cat.matches(outside)
    if (
        len(matches) > 1
        or len(evidence) > 1
        or (matches and evidence and matches != evidence)
    ):
        raise ReviewRequired("AMBIGUOUS_INGREDIENT")
    row = matches[0] if matches else None
    if not row and len(ids) == 1:
        row = cat.linked.get(next(iter(ids)))
    if row:
        if (item.key.startswith("ins:") and row.code != item.key[4:]) or len(
            cat.matches({row.name, row.code})
        ) != 1:
            raise ReviewRequired("AMBIGUOUS_INGREDIENT")
        ids.update(cat.ids(row.terms))
        if row.owner is not None:
            ids.add(row.owner)
        if any(cat.linked.get(i, row) != row for i in ids):
            raise ReviewRequired("AMBIGUOUS_INGREDIENT")
    if len(ids) > 1 or (ids and cat.ids(outside) - ids):
        raise ReviewRequired("AMBIGUOUS_INGREDIENT")
    return next(iter(ids), None), row


async def _resolve_batch(conn: Connection, items: list[Ingredient]) -> tuple[int, ...]:
    terms = {term for item in items for term in _terms(item)}
    terms.update(name.lower() for item in items for name in item.code_names)
    if any(len(t.encode()) > 2048 for t in terms):
        raise ReviewRequired("INGREDIENT_NAME_TOO_LONG")
    cat = await lock_catalogue(conn, terms)
    resolved = []
    for item in items:
        name = item.key[4:] if item.key.startswith("ins:") else item.name.lower()
        ing_id, row = _resolve(item, cat)
        if ing_id is None:
            standard = row.standard if row else name
            if len(standard.encode()) > 2048:
                raise ReviewRequired("INGREDIENT_NAME_TOO_LONG")
            ing_id = await conn.fetchval(
                "INSERT INTO ingredients (ing_standard_name) VALUES ($1) RETURNING ing_id",
                display_name(standard),
            )
            assert ing_id is not None
            cat.owners.setdefault(standard, set()).add(ing_id)
        await link(conn, cat, ing_id, name, row)
        resolved.append(ing_id)
    active = await conn.fetch(
        """SELECT ing_id FROM ingredients WHERE ing_id=ANY($1::bigint[]) AND is_active
           ORDER BY ing_id FOR NO KEY UPDATE""",
        resolved,
    )
    if len(active) != len(set(resolved)):
        raise ReviewRequired("INACTIVE_INGREDIENT")
    # Repair an interrupted import before dispatch, even if inference fails.
    await conn.execute(
        """UPDATE ingredients i SET is_ing_analysed=false,updated_at=statement_timestamp()
           WHERE ing_id=ANY($1::bigint[]) AND is_ing_analysed
             AND NOT EXISTS (SELECT FROM ingredient_analysis a WHERE a.ing_id=i.ing_id)""",
        resolved,
    )
    return tuple(resolved)


async def resolve_ingredients(
    conn: Connection, items: list[Ingredient]
) -> tuple[int, ...]:
    """The caller retains locks through publication of the ordered product IDs."""
    if not conn.is_in_transaction():
        raise RuntimeError("Ingredient resolution requires a transaction.")
    for _ in range(3):
        try:
            async with conn.transaction():
                return await _resolve_batch(conn, items)
        except (CatalogueChanged, asyncpg.UniqueViolationError):
            continue
        except ReviewRequired as exc:
            logger.warning("ingredient_review=%s", exc)
            raise
    logger.warning("ingredient_review=AMBIGUOUS_INGREDIENT")
    raise ReviewRequired("AMBIGUOUS_INGREDIENT")


async def product_ingredient_ids(conn: Connection, product_id: int) -> tuple[int, ...]:
    ids = await conn.fetchval(
        "SELECT ingredients_id_list FROM products WHERE prd_id = $1", product_id
    )
    if ids is None:
        raise LookupError("Unknown product.")
    return tuple(ids)


async def retire_ingredient(conn: Connection, ing_id: int) -> None:
    """Preserve label positions and invalidate scores on every affected product."""
    async with conn.transaction():
        await conn.execute(
            """UPDATE ingredients SET is_active=false, updated_at=statement_timestamp()
               WHERE ing_id=$1 AND is_active""",
            ing_id,
        )
        await conn.execute(
            """UPDATE products SET prd_health_score=NULL, analysis_status='review',
                   updated_at=statement_timestamp()
               WHERE ingredients_id_list @> ARRAY[$1::bigint]""",
            ing_id,
        )

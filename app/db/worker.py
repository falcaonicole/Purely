"""Short PostgreSQL transactions for the worker. No connection spans inference."""

import json
import logging
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

import asyncpg
from pydantic import TypeAdapter
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_random_exponential,
)

from app.config import WorkerSettings
from app.db import Connection
from app.db.analysis import STATE_SQL
from app.db.ingredients import Catalogue, CatalogueChanged, link, lock_catalogue
from app.domain.analysis import ProductProcessingCategory
from app.domain.ingredients import (
    IngredientIdentity,
    ingredient_key,
    usable_name,
    without_percentages,
)
from app.domain.text import display_name
from app.llm.base import ProviderError
from app.llm.schemas import IngredientAnalysis

logger = logging.getLogger(__name__)

# Retry only transactions PostgreSQL has explicitly rolled back. A connection
# failure at commit has an unknown outcome and must go through lease recovery.
_retry_transaction = retry(
    retry=retry_if_exception_type(
        (
            CatalogueChanged,
            asyncpg.DeadlockDetectedError,
            asyncpg.SerializationError,
            asyncpg.LockNotAvailableError,
        )
    ),
    stop=stop_after_attempt(3),
    wait=wait_random_exponential(multiplier=0.05, max=0.5),
    reraise=True,
)

_INGREDIENTS = TypeAdapter(list[IngredientIdentity])
# Keyed by the number of batch attempts already recorded for this job.
_RETRY_DELAY_SECONDS = {1: 15, 2: 45}

# Only the owner can be claimed. Transient job metadata belongs to the
# server-generated envelope, never to the submitted label.
_CLAIM = """
    WITH candidate AS (
        SELECT request_id FROM request_details
        WHERE input_json->>'owner'='true' AND prd_id IS NOT NULL AND (
            (request_status='processing' AND (input_json->>'until')::timestamptz<=statement_timestamp())
            OR (request_status='pending' AND COALESCE((input_json->>'run_after')::timestamptz,
                                                     created_at)<=statement_timestamp()))
        ORDER BY created_at, request_id LIMIT 1 FOR UPDATE SKIP LOCKED
    )
    UPDATE request_details r SET request_status='processing',
        started_at=COALESCE(started_at, statement_timestamp()), updated_at=statement_timestamp(),
        input_json=(input_json - 'run_after' - 'inflight') ||
            jsonb_build_object('lease', $1::text, 'until', clock_timestamp()+$2::interval)
    FROM candidate c WHERE r.request_id=c.request_id
    RETURNING r.request_id, r.job_id, r.prd_id, r.input_json->'label'->'parsed_ingredients' AS items,
              r.input_json->'label'->'ingredient_order' AS positions
"""

_OWNER = """
    SELECT input_json->'attempts' AS attempts, input_json->'inflight' AS inflight,
           attempt_count, error_code
    FROM request_details
    WHERE request_id=$1 AND input_json->>'lease'=$2 AND request_status='processing'
      AND (input_json->>'until')::timestamptz > clock_timestamp()
    FOR UPDATE
"""

_SAVE = """
    WITH changed AS (
        UPDATE ingredients SET is_ing_analysed=true, last_analysis_date=statement_timestamp(),
               updated_at=statement_timestamp()
        WHERE ing_id=$1 AND is_active
        RETURNING ing_id, last_analysis_date
    )
    INSERT INTO ingredient_analysis (
        ing_id, ing_usage, ing_risks, ing_diseases, related_study_links,
        ing_health_category, ing_functional_class, llm, last_analysis_date
    )
    SELECT ing_id,$2,$3,$4,$5,$6,$7,$8,last_analysis_date FROM changed
    ON CONFLICT (ing_id) DO UPDATE SET
        ing_usage=excluded.ing_usage, ing_risks=excluded.ing_risks,
        ing_diseases=excluded.ing_diseases, related_study_links=excluded.related_study_links,
        ing_health_category=excluded.ing_health_category,
        ing_functional_class=excluded.ing_functional_class,
        llm=excluded.llm, last_analysis_date=excluded.last_analysis_date,
        confidence_score=NULL, last_verified_at=NULL, updated_at=statement_timestamp()
    RETURNING ing_id
"""


class LostLease(Exception):
    """Stop processing an expired or reclaimed job."""


class LostReservation(LostLease):
    """Discard this ingredient only."""


class IdentityConflict(Exception):
    """A proposed identity contradicts the catalogue."""


@dataclass(frozen=True, slots=True)
class Job:
    request_id: int
    job_id: UUID
    product_id: int
    lease_id: UUID
    items: list[IngredientIdentity]
    positions: list[int]


type Batch = dict[str, int]


async def _lock_owner(conn: Connection, job: Job) -> asyncpg.Record:
    row = await conn.fetchrow(_OWNER, job.request_id, str(job.lease_id))
    if row is None:
        raise LostLease
    return row


def _proposal(item: IngredientAnalysis) -> dict[str, str]:
    """Keep normalized spellings and the graph keys used for sibling conflicts."""
    if not item.ing_standard_name:
        return {}
    terms = {}
    for name in [item.ing_standard_name, *item.ing_canonical_name_list]:
        key = ingredient_key(name)
        term = key[4:] if key.startswith("ins:") else without_percentages(name).lower()
        if key.startswith("ins:") or usable_name(term):
            terms[term] = key
    return terms


async def _register_names(
    conn: Connection,
    ing_id: int,
    item: IngredientAnalysis,
    cat: Catalogue,
    ambiguous: frozenset[str],
    disputed: frozenset[str],
) -> None:
    """Accept only exact, undisputed registry matches. Never create registry rows."""
    existing = cat.linked.get(ing_id)
    kind, source = item.input_key.split(":", 1)
    code = existing.code if existing else source if kind == "ins" else None
    # An importer can change the catalogue while inference has no connection.
    # Never commit a result against a now contradictory input identity.
    direct = cat.matches({source})
    if (
        cat.ids({source}) - {ing_id}
        or (kind == "ins" and code != source)
        or len(direct) > 1
        or any(
            row.owner not in (None, ing_id)
            or cat.ids(row.terms) - {ing_id}
            or (existing and existing != row)
            for row in direct
        )
    ):
        raise IdentityConflict("input_ownership_changed")
    if not item.ing_standard_name:
        if code and not existing:
            raise IdentityConflict("missing_additive_name")
        return
    standard = without_percentages(item.ing_standard_name).lower()
    names = _proposal(item)
    if standard not in names or names[standard].startswith("ins:"):
        raise IdentityConflict("invalid_standard_name")
    provisional = code is not None and existing is None
    if (
        not provisional
        and names[standard] in disputed
        and cat.ids({standard}) != {ing_id}
    ):
        raise IdentityConflict("disputed_standard_name")
    if not provisional and cat.ids({standard}) - {ing_id}:
        logger.warning("possible_duplicate ing_id=%d", ing_id)
        raise IdentityConflict("standard_name_taken")
    if any(
        key.startswith("ins:") and code and term != code for term, key in names.items()
    ):
        raise IdentityConflict("ins_code_mismatch")

    accepted = {t for t, key in names.items() if t == standard or key not in ambiguous}
    if provisional and names[standard] in disputed:
        logger.warning("possible_duplicate ing_id=%d", ing_id)
        accepted.discard(standard)
    matches = cat.matches(accepted | {source})
    blocked: set[str] = set()
    rename = None
    if provisional:
        if item.analysis_status != "analysed":
            raise IdentityConflict("missing_additive_name")
        rename = f"{standard} ({code})"
    for row in matches:
        if row == existing:
            continue
        if (
            len(matches) != 1
            or existing
            or (code and row.code != code)
            or len(cat.matches({row.name, row.code})) != 1
            or row.owner is not None
            or cat.ids(row.terms) - {ing_id}
        ):
            logger.warning("possible_duplicate ing_id=%d ins_reg_id=%d", ing_id, row.id)
            blocked.update(row.terms)
            continue
        await link(conn, cat, ing_id, row.name, row)
        rename = row.standard
    if rename:
        if cat.ids({rename}) - {ing_id}:
            raise IdentityConflict("standard_name_taken")
        await conn.execute(
            "UPDATE ingredients SET ing_standard_name=$2 WHERE ing_id=$1",
            ing_id,
            display_name(rename),
        )
    synonyms = []
    for term in sorted(accepted - blocked):
        if cat.ids({term}) - {ing_id}:
            logger.warning("possible_duplicate ing_id=%d", ing_id)
            continue
        # A model-only code cannot create registry authority for a named input.
        if names[term].startswith("ins:") and term != code and not cat.matches({term}):
            continue
        synonyms.append(term)
    if synonyms:
        await link(conn, cat, ing_id, synonyms[0], synonyms=synonyms[1:])


class WorkerQueue:
    def __init__(self, pool: asyncpg.Pool, settings: WorkerSettings):
        self.pool = pool
        self.prompt = settings.prompt_version
        self.lease = timedelta(seconds=settings.worker_lease_seconds)
        self.max_attempts = settings.worker_max_attempts
        self.poll_seconds = settings.worker_poll_seconds

    @_retry_transaction
    async def claim(self) -> Job | None:
        lease = uuid4()
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(_CLAIM, str(lease), self.lease)
            if row is None:
                return None
            await conn.execute(
                """UPDATE request_details SET request_status='processing',
                          started_at=COALESCE(started_at,statement_timestamp()), updated_at=statement_timestamp()
                   WHERE job_id=$1 AND request_status='pending'""",
                row["job_id"],
            )
            return Job(
                row["request_id"],
                UUID(row["job_id"]),
                row["prd_id"],
                lease,
                _INGREDIENTS.validate_json(row["items"]),
                json.loads(row["positions"]),
            )

    @_retry_transaction
    async def heartbeat(self, job: Job, batch: Batch) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            await _lock_owner(conn, job)
            await conn.execute(
                """UPDATE request_details SET updated_at=statement_timestamp(),
                          input_json=input_json || jsonb_build_object('until',clock_timestamp()+$2::interval)
                   WHERE request_id=$1""",
                job.request_id,
                self.lease,
            )

    @_retry_transaction
    async def reconcile(
        self,
        job: Job,
        *,
        dispatch: bool,
        failure: ProviderError | None = None,
        product_category: ProductProcessingCategory | None = None,
    ) -> Batch:
        """Serialize overlapping dispatches, then recheck the cache at READ COMMITTED."""
        async with self.pool.acquire() as conn, conn.transaction():
            ids = await conn.fetchval(
                "SELECT ingredients_id_list FROM products WHERE prd_id=$1 FOR UPDATE",
                job.product_id,
            )
            owner = await _lock_owner(conn, job)
            if ids is None:
                raise LostLease
            if product_category:
                await conn.execute(
                    """UPDATE products SET prd_processing_category=$2, prd_health_score=NULL,
                              updated_at=statement_timestamp()
                       WHERE prd_id=$1 AND prd_processing_category IS DISTINCT FROM $2""",
                    job.product_id,
                    product_category,
                )
            # Negative advisory keys are short-lived dispatch locks. The committed
            # owner lease protects the batch after releasing this connection.
            await conn.execute(
                """SELECT pg_advisory_xact_lock(-id) FROM
                   (SELECT DISTINCT id FROM unnest($1::bigint[]) t(id) ORDER BY id) ordered""",
                ids,
            )
            rows = {r["ing_id"]: r for r in await conn.fetch(STATE_SQL, ids)}
            ordered: dict[int, str] = {}
            for index, ing_id in zip(job.positions, ids, strict=True):
                ordered.setdefault(ing_id, job.items[index].key)
            invalid = any(i not in rows or not rows[i]["is_active"] for i in ordered)
            due = {
                key: i
                for i, key in ordered.items()
                if i not in rows or not rows[i]["current"]
            }
            attempts = json.loads(owner["attempts"] or "{}")
            spent = owner["attempt_count"]
            eligible = {
                key: i for key, i in due.items() if attempts.get(key, 0) == spent
            }
            rejected = failure and failure.kind == "request_rejected"
            can_retry = (
                eligible and not invalid and not rejected and spent < self.max_attempts
            )
            delay = 0.0
            if can_retry:
                if not dispatch:
                    delay = max(
                        _RETRY_DELAY_SECONDS[spent],
                        failure.retry_after_seconds if failure else 0,
                    )
                elif await conn.fetchval(
                    """SELECT EXISTS (
                       SELECT FROM request_details r JOIN products p USING(prd_id)
                       WHERE r.request_status='processing' AND r.request_id<>$1
                         AND r.input_json ? 'inflight'
                         AND (r.input_json->>'until')::timestamptz > clock_timestamp()
                         AND p.ingredients_id_list && $2::bigint[])""",
                    job.request_id,
                    list(eligible.values()),
                ):
                    delay = self.poll_seconds
                else:
                    for key in eligible:
                        attempts[key] = spent + 1
                    await _lock_owner(conn, job)
                    await conn.execute(
                        """UPDATE request_details SET attempt_count=attempt_count+1,
                               error_code=NULL, updated_at=statement_timestamp(),
                               input_json=input_json || jsonb_build_object('attempts',$2::jsonb,
                                 'inflight',$3::jsonb,'until',clock_timestamp()+$4::interval)
                           WHERE request_id=$1""",
                        job.request_id,
                        json.dumps(attempts),
                        json.dumps(list(eligible)),
                        self.lease,
                    )
                    return eligible

            error = failure.kind if failure else owner["error_code"]
            if not delay:
                available = any(
                    r["is_active"] and r["analysis_status"] != "pending"
                    for r in rows.values()
                )
                complete = not due and all(
                    r["analysis_status"] == "analysed" for r in rows.values()
                )
                state = "complete" if complete else "partial" if available else "failed"
                await conn.execute(
                    """UPDATE products SET analysis_status=$2, prd_health_score=NULL,
                              last_analysis_date=CASE WHEN $2='complete' THEN statement_timestamp()
                                                      ELSE last_analysis_date END,
                              updated_at=statement_timestamp()
                       WHERE prd_id=$1""",
                    job.product_id,
                    "review" if invalid else state,
                )
                status = "completed" if available else "failed"
                error = (error or "ANALYSIS_UNAVAILABLE") if due else None
                if invalid:
                    error = "INVALID_INGREDIENT_REFERENCE"
            else:
                status = "pending"
            await _lock_owner(conn, job)
            await conn.execute(
                """UPDATE request_details SET request_status=$2,
                       updated_at=statement_timestamp(), error_code=$3,
                       request_error_logs=request_error_logs || $4::text[],
                       completed_at=CASE WHEN $2<>'pending' THEN statement_timestamp() END,
                       attempt_count=$5,
                       input_json=(input_json - 'lease' - 'until' - 'inflight') ||
                         CASE WHEN $2='pending' AND input_json->>'owner'='true'
                              THEN jsonb_build_object('run_after', clock_timestamp()+$6::interval)
                              ELSE '{}'::jsonb END
                   WHERE job_id=$1""",
                str(job.job_id),
                status,
                error,
                [failure.diagnostic] if failure else [],
                spent,
                timedelta(seconds=delay),
            )
            return {}

    @_retry_transaction
    async def save(
        self,
        job: Job,
        ing_id: int,
        item: IngredientAnalysis,
        model: str,
        *,
        ambiguous_aliases: frozenset[str] = frozenset(),
        disputed_names: frozenset[str] = frozenset(),
    ) -> None:
        """Fence both ends of each independent analysis transaction."""
        async with self.pool.acquire() as conn, conn.transaction():
            terms = set(_proposal(item))
            terms.add(item.input_key.split(":", 1)[1])
            if item.input_key.startswith("ins:") and item.ing_standard_name:
                terms.add(
                    f"{without_percentages(item.ing_standard_name).lower()} ({item.input_key[4:]})"
                )
            cat = await lock_catalogue(conn, terms, ing_id)
            owned = await conn.fetchrow(
                """SELECT is_ing_analysed FROM ingredients
                   WHERE ing_id=$1 AND is_active FOR UPDATE""",
                ing_id,
            )
            if owned is None:
                raise LostReservation
            has_analysis = await conn.fetchval(
                "SELECT EXISTS(SELECT FROM ingredient_analysis WHERE ing_id=$1)", ing_id
            )
            if owned["is_ing_analysed"] and has_analysis:
                return
            await conn.execute(
                """UPDATE products SET prd_health_score=NULL, updated_at=statement_timestamp()
                   WHERE prd_id IN (SELECT prd_id FROM products
                       WHERE ingredients_id_list @> ARRAY[$1::bigint] AND prd_health_score IS NOT NULL
                       ORDER BY prd_id FOR UPDATE)""",
                ing_id,
            )
            owner = await _lock_owner(conn, job)
            if item.input_key not in json.loads(owner["inflight"] or "[]"):
                raise LostReservation
            ids = await conn.fetchval(
                "SELECT ingredients_id_list FROM products WHERE prd_id=$1",
                job.product_id,
            )
            if not ids or not any(
                i == ing_id and job.items[pos].key == item.input_key
                for pos, i in zip(job.positions, ids, strict=True)
            ):
                raise LostReservation
            if not item.ing_standard_name and has_analysis:
                raise IdentityConflict("missing_standard_name")
            await _register_names(
                conn, ing_id, item, cat, ambiguous_aliases, disputed_names
            )
            saved = await conn.fetchval(
                _SAVE,
                ing_id,
                item.ing_usage,
                item.ing_risks,
                [item.disease_linked_to_ing] if item.disease_linked_to_ing else [],
                item.study_links,
                item.ing_health_category,
                [item.ing_type] if item.ing_type else [],
                f"{model}@{self.prompt}",
            )
            if saved is None:
                raise LostReservation
            await _lock_owner(conn, job)

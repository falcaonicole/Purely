"""Transactional intake and installation-scoped reads."""

import json
from typing import Literal
from uuid import UUID, uuid4

import asyncpg
from pydantic import TypeAdapter

from app.config import Settings
from app.db import Connection
from app.db.ingredients import ReviewRequired
from app.db.products import save_product
from app.domain.analysis import (
    Accepted,
    AnalysisResult,
    IngredientResult,
    Nutrition,
    PendingStatus,
    Snapshot,
    render,
)
from app.domain.nutrition import nutrition_changed
from app.domain.submission import RequestLabel, Submission

_NUTRITION = TypeAdapter(Nutrition)
_LABEL = TypeAdapter(RequestLabel)
_PENDING: dict[str, PendingStatus] = {"pending": "queued", "processing": "running"}

STATE_SQL = """
    SELECT i.ing_id, i.is_active, i.is_ing_analysed,
           CASE WHEN a.ing_health_category = 'Insufficient Evidence' THEN 'insufficient_evidence'
                WHEN a.ing_id IS NOT NULL THEN 'analysed'
                ELSE 'pending' END AS analysis_status,
           (i.is_active AND i.is_ing_analysed AND a.ing_id IS NOT NULL) AS current
    FROM ingredients i LEFT JOIN ingredient_analysis a USING (ing_id)
    WHERE i.ing_id = ANY($1::bigint[])
"""

_ITEMS = f"""
    SELECT s.*, i.ing_standard_name, a.ing_usage, a.ing_risks, a.last_analysis_date,
           a.ing_health_category, a.ing_diseases, a.related_study_links,
           a.ing_functional_class,
           ARRAY(SELECT yp_ingredient_key(alias_name) FROM ingredient_alias n
                 WHERE n.ing_id=s.ing_id ORDER BY alias_id) AS aliases
    FROM ({STATE_SQL}) s JOIN ingredients i USING (ing_id)
    LEFT JOIN ingredient_analysis a USING (ing_id)
"""

_CONTEXT = """
    SELECT p.prd_name, p.product_attributes->'nutrition' AS nutrition, p.last_analysis_date,
           p.analysis_status, p.prd_processing_category, owner.job_id, owner.request_status
    FROM products p
    LEFT JOIN LATERAL (
        SELECT job_id, request_status FROM request_details
        WHERE prd_id = p.prd_id AND request_status IN ('pending','processing')
          AND input_json->>'owner'='true' FOR SHARE
    ) owner ON true WHERE p.prd_id=$1
"""

_INSERT = """
    INSERT INTO request_details (
        web_client_id, prd_id, job_id, input_json, request_warnings,
        request_status, parser_version, match_decision, match_score, completed_at,
        started_at, error_code
    ) VALUES ($1,$2,$3,$4::jsonb,$5,$6,'v2',$7,
        CASE WHEN $7='matched' THEN 100 END,
        CASE WHEN $6 IN ('completed','failed') THEN statement_timestamp() END,
        CASE WHEN $6='processing' THEN statement_timestamp() END, $8)
"""

_POLL = """
    SELECT r.prd_id, p.prd_name, r.input_json, r.request_warnings, owner.request_status,
           p.last_analysis_date, p.prd_processing_category, p.ingredients_id_list
    FROM request_details r
    JOIN request_details owner ON owner.job_id=r.job_id AND owner.input_json->>'owner'='true'
    JOIN products p ON p.prd_id=r.prd_id
    WHERE r.web_client_id=$1 AND r.job_id=$2 AND r.input_json->>'request_id'=$3
"""


async def _items(
    conn: Connection,
    ids: tuple[int, ...],
    label: RequestLabel,
    *,
    finished: bool = False,
) -> list[Snapshot]:
    rows = {r["ing_id"]: r for r in await conn.fetch(_ITEMS, ids)}
    snapshots = []
    for ing_id, index in zip(ids, label.ingredient_order, strict=True):
        item = label.parsed_ingredients[index]
        row = rows.get(ing_id)
        status: Literal["analysed", "insufficient_evidence", "pending", "failed"] = (
            row["analysis_status"] if row and row["is_active"] else "failed"
        )
        if status == "pending" and finished:
            status = "failed"
        available = status in ("analysed", "insufficient_evidence")
        classes = row["ing_functional_class"] if available and row else []
        result = IngredientResult(
            ing_id=ing_id,
            ing_standard_name=row["ing_standard_name"] if row else None,
            ing_canonical_name_list=row["aliases"] if row else [],
            ing_type=classes[0] if classes else None,
            ing_health_category=row["ing_health_category"]
            if available and row
            else None,
            ing_usage=row["ing_usage"] if available and row else None,
            ing_risks=row["ing_risks"] if available and row else None,
            is_ing_analysed=status == "analysed",
            last_analysis_date=row["last_analysis_date"] if available and row else None,
            disease_linked_to_ing=", ".join(row["ing_diseases"]) or None
            if available and row
            else None,
            study_links=row["related_study_links"] if available and row else [],
            analysis_status=status,
            processing_category=None,
            label_text=item.label_text if status != "analysed" else None,
            source="ai_estimate" if available and row else None,
        )
        snapshots.append(Snapshot(item.name, result, bool(row and row["current"])))
    return snapshots


class PostgresAnalysis:
    def __init__(self, pool: asyncpg.Pool, settings: Settings):
        self.pool = pool

    async def submit(
        self, caller: int, raw: dict[str, object], label: Submission
    ) -> Accepted | AnalysisResult:
        # Keep the public handle opaque and independent of the database identity.
        request_id = uuid4()
        payload: dict[str, object] = {
            "request_id": str(request_id),
            "nutrition": _NUTRITION.dump_python(label.measurements, mode="json"),
            "flags": label.flags,
        }
        async with self.pool.acquire() as conn, conn.transaction():
            try:
                # Savepoint keeps only the review record on ambiguous input.
                product = await save_product(conn, raw, label)
            except ReviewRequired as review:
                payload["label"] = _LABEL.dump_python(label, mode="json")
                await conn.execute(
                    _INSERT,
                    caller,
                    None,
                    None,
                    json.dumps(payload),
                    label.warnings,
                    "failed",
                    "review",
                    str(review),
                )
                rejected = review
            else:
                # The worker and polling pair these positions with the stored IDs.
                label = label.model_copy(
                    update={"ingredient_order": list(product.ingredient_order)}
                )
                payload["label"] = _LABEL.dump_python(label, mode="json")
                context = await conn.fetchrow(_CONTEXT, product.product_id)
                if context is None:
                    raise RuntimeError("Missing locked product.")
                warnings = label.warnings
                if not product.created and nutrition_changed(
                    _NUTRITION.validate_json(context["nutrition"] or "{}"),
                    label.measurements,
                ):
                    warnings = [*warnings, "NUTRITION_CHANGED"]
                items = await _items(conn, product.ingredient_ids, label)
                due = any(not i.current for i in items)
                job_id = None
                status = "completed"
                if due:
                    job_id = UUID(context["job_id"]) if context["job_id"] else uuid4()
                    status = context["request_status"] or "pending"
                    payload["owner"] = context["job_id"] is None
                await conn.execute(
                    _INSERT,
                    caller,
                    product.product_id,
                    str(job_id) if job_id else None,
                    json.dumps(payload),
                    warnings,
                    status,
                    "new" if product.created else "matched",
                    None,
                )
                complete = not due and all(i.result.is_ing_analysed for i in items)
                state = "pending" if due else "complete" if complete else "partial"
                last_complete = context["last_analysis_date"]
                if context["analysis_status"] != state or (
                    complete and not last_complete
                ):
                    last_complete = await conn.fetchval(
                        """UPDATE products SET analysis_status=$2,
                               last_analysis_date=CASE WHEN $2='complete' THEN statement_timestamp()
                                                       ELSE last_analysis_date END,
                               updated_at=statement_timestamp(), prd_health_score=NULL
                           WHERE prd_id=$1 RETURNING last_analysis_date""",
                        product.product_id,
                        state,
                    )
                return render(
                    request_id=request_id,
                    job_id=job_id,
                    pending=_PENDING.get(status),
                    product_id=product.product_id,
                    product_name=context["prd_name"],
                    product_category=context["prd_processing_category"],
                    last_complete=last_complete,
                    label=label,
                    nutrition=label.measurements,
                    flags=label.flags,
                    warnings=warnings,
                    items=items,
                )
        raise rejected

    async def poll(
        self, caller: int, job_id: UUID, request_id: UUID
    ) -> Accepted | AnalysisResult | None:
        async with (
            self.pool.acquire() as conn,
            conn.transaction(isolation="repeatable_read", readonly=True),
        ):
            row = await conn.fetchrow(_POLL, caller, str(job_id), str(request_id))
            if row is None:
                return None
            payload = json.loads(row["input_json"])
            label = RequestLabel.model_validate(payload["label"])
            pending = _PENDING.get(row["request_status"])
            items = await _items(
                conn,
                tuple(row["ingredients_id_list"]),
                label,
                finished=pending is None,
            )
            return render(
                request_id=request_id,
                job_id=job_id,
                pending=pending,
                product_id=row["prd_id"],
                product_name=row["prd_name"],
                product_category=row["prd_processing_category"],
                last_complete=row["last_analysis_date"],
                label=label,
                nutrition=_NUTRITION.validate_python(payload["nutrition"]),
                flags=payload["flags"],
                warnings=row["request_warnings"],
                items=items,
            )

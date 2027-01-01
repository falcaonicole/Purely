"""One graph execution per claimed batch. Only PostgreSQL schedules retries."""

import asyncio
import logging
from collections import Counter
from pathlib import Path
from typing import NotRequired, TypedDict

from langgraph.graph import END, START, StateGraph

from app.db.worker import (
    Batch,
    IdentityConflict,
    Job,
    LostLease,
    LostReservation,
    WorkerQueue,
)
from app.domain.ingredients import ingredient_key
from app.llm.base import LLMProvider, ProviderError, ProviderResult
from app.llm.schemas import AnalysisBatch, IngredientAnalysis

logger = logging.getLogger(__name__)
PROMPT = (Path(__file__).parents[1] / "llm/prompts/analyse_v1.md").read_text(
    encoding="utf-8"
)


class State(TypedDict):
    job: Job
    batch: Batch
    response: NotRequired[ProviderResult[AnalysisBatch]]
    valid: NotRequired[dict[str, IngredientAnalysis]]
    ambiguous_aliases: NotRequired[frozenset[str]]
    disputed_names: NotRequired[frozenset[str]]


class Worker:
    def __init__(self, queue: WorkerQueue, provider: LLMProvider[AnalysisBatch]):
        self.queue = queue
        self.provider = provider
        graph = StateGraph(State)
        graph.add_node("analyse", self._analyse)
        graph.add_node("check_output", self._check_output)
        graph.add_node("save", self._save)
        graph.add_edge(START, "analyse")
        graph.add_edge("analyse", "check_output")
        graph.add_edge("check_output", "save")
        graph.add_edge("save", END)
        self.graph = graph.compile()

    async def _analyse(self, state: State) -> dict[str, ProviderResult[AnalysisBatch]]:
        job = state["job"]
        items = [item for item in job.items if item.key in state["batch"]]
        response = await self.provider.analyse(
            PROMPT, items, product_ingredients=job.items
        )
        logger.info(
            "job=%s items=%d input_tokens=%s output_tokens=%s",
            job.job_id,
            len(items),
            response.input_tokens,
            response.output_tokens,
        )
        return {"response": response}

    @staticmethod
    def _check_output(state: State) -> dict[str, object]:
        response = state["response"]
        valid = {
            item.input_key: item
            for item in response.parsed.items
            if item.input_key in state["batch"]
        }
        if not valid:
            raise ProviderError("invalid_output")
        # A synonym must never take priority over another item's identity.
        # Count each normalized name once per ingredient, independent of order.
        claims: Counter[str] = Counter()
        standards: Counter[str] = Counter()
        for key, item in valid.items():
            if item.ing_standard_name is None:
                continue
            names = {ingredient_key(name) for name in item.ing_canonical_name_list}
            names.add(key)
            standard = ingredient_key(item.ing_standard_name)
            standards[standard] += 1
            names.add(standard)
            claims.update(names)
        # Keep the complete proposal until the stored INS code has been checked.
        ambiguous = frozenset(key for key, count in claims.items() if count > 1)
        disputed = frozenset(key for key, count in standards.items() if count > 1)
        return {
            "valid": valid,
            "ambiguous_aliases": ambiguous,
            "disputed_names": disputed,
        }

    async def _save(self, state: State) -> dict[str, object]:
        response = state["response"]
        job = state["job"]
        saved = 0
        for key, ing_id in state["batch"].items():
            item = state["valid"].get(key)
            if item is None:
                continue
            try:
                await self.queue.save(
                    job,
                    ing_id,
                    item,
                    response.model,
                    ambiguous_aliases=state["ambiguous_aliases"],
                    disputed_names=state["disputed_names"],
                )
            except (IdentityConflict, LostReservation) as exc:
                logger.warning(
                    "job=%s item_skipped=%s ing_id=%d reason=%s",
                    job.job_id,
                    type(exc).__name__,
                    ing_id,
                    str(exc)
                    if isinstance(exc, IdentityConflict)
                    else "reservation_lost",
                )
                continue
            saved += 1
        logger.info(
            "job=%s saved=%d requested=%d", job.job_id, saved, len(state["batch"])
        )
        return {}

    async def _heartbeat(self, job: Job, batch: Batch) -> None:
        interval = min(30.0, self.queue.lease.total_seconds() / 3)
        while True:
            await asyncio.sleep(interval)
            await self.queue.heartbeat(job, batch)

    async def run_once(self) -> bool:
        job = await self.queue.claim()
        if job is None:
            return False
        try:
            batch = await self.queue.reconcile(job, dispatch=True)
            if batch:
                failure = None
                category = None
                async with asyncio.TaskGroup() as tasks:
                    heartbeat = tasks.create_task(self._heartbeat(job, batch))
                    try:
                        result = await self.graph.ainvoke(State(job=job, batch=batch))
                        category = result["response"].parsed.prd_processing_category
                    except ProviderError as exc:
                        failure = exc
                        logger.warning("job=%s %s", job.job_id, exc.diagnostic)
                    finally:
                        heartbeat.cancel()
                await self.queue.reconcile(
                    job, dispatch=False, failure=failure, product_category=category
                )
        except* LostLease:
            logger.warning("job=%s lease_lost", job.job_id)
        return True

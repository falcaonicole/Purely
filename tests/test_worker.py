"""Exercise the real queue, graph, persistence and polling with a recording model."""

import asyncio
import json
import signal
from datetime import timedelta

import pytest
import pytest_asyncio

from app.api.submission import parse_submission
from app.config import WorkerSettings
from app.db.analysis import PostgresAnalysis
from app.db.worker import LostLease, WorkerQueue
from app.llm.base import ProviderError, ProviderResult
from app.llm.schemas import AnalysisBatch, IngredientAnalysis
from app.worker.graph import Worker


def item(key, **changes):
    return {
        "input_key": key,
        "analysisStatus": "analysed",
        "ingStandardName": key.split(":")[1].title(),
        "ingCanonicalNameList": [],
        "ingType": "Test type",
        "ingHealthCategory": "Fair",
        "ingUsage": "Example use",
        "ingRisks": "Example risk",
        "processingCategory": "culinary",
        "diseaseLinkedToIng": "Example association",
        "studyLinks": [],
    } | changes


def test_validate_independently_and_reject_ambiguous_items():
    batch = AnalysisBatch.model_validate(
        {
            "items": [
                item(
                    "name:salt",
                    studyLinks=[
                        "http://example.org/a",
                        "https://user:password@example.org/a",
                        "https:/invalid",
                        "https://example.org/a",
                        "https://example.org/a",
                        None,
                    ],
                    extra="ignored",
                ),
                item("name:oats"),
                {"input_key": "name:oats"},
                item("name:oil", ingUsage="  "),
                item("name:milk", ingHealthCategory="100"),
                item("ins:322", ingCanonicalNameList=["E476"]),
                item(
                    "name:unknown",
                    analysisStatus="insufficient_evidence",
                    ingStandardName=None,
                ),
                123,
                None,
            ]
        },
        strict=True,
    )
    salt, unknown = batch.items
    assert salt.study_links == ["https://example.org/a"]
    assert unknown.ing_health_category == "Insufficient Evidence"
    assert "extra" not in salt.model_dump()


class FakeProvider:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []
        self.labels = []

    async def analyse(self, instructions, ingredients, *, product_ingredients=None):
        self.calls.append([i.key for i in ingredients])
        self.labels.append([i.name for i in product_ingredients or ingredients])
        result = next(self.responses)
        if isinstance(result, Exception):
            raise result
        return ProviderResult(
            AnalysisBatch.model_validate(
                result if isinstance(result, dict) else {"items": result}
            ),
            "fake",
            "stop",
            3,
            4,
        )


@pytest_asyncio.fixture
async def client(pool):
    caller = await pool.fetchval(
        "INSERT INTO web_clients (token_hash) VALUES ('test') RETURNING web_client_id"
    )
    api = PostgresAnalysis(pool, WorkerSettings())

    class Client:
        async def submit(self, names="Salt, Oats", product="Test product", **fields):
            raw = {"productName": product, "Ingredients": names, **fields}
            return await api.submit(caller, raw, parse_submission(raw))

        async def poll(self, request):
            return await api.poll(caller, request.job_id, request.request_id)

    return Client()


@pytest.fixture
def queue(pool):
    return WorkerQueue(pool, WorkerSettings(worker_max_attempts=1))


async def make_due(pool):
    await pool.execute(
        "UPDATE request_details SET input_json=input_json-'run_after' WHERE request_status='pending'"
    )


async def expire(pool):
    await pool.execute("""UPDATE request_details SET input_json=input_json ||
                         jsonb_build_object('until',now()-interval '1 second')
                         WHERE request_status='processing'""")


async def register_code(pool, name="Example additive", code="322"):
    await pool.execute(
        """WITH i AS (
        INSERT INTO ingredients(ing_standard_name) VALUES ($1) RETURNING ing_id
        ) INSERT INTO ins_registry(ing_id,ins_code,additive_name) SELECT ing_id,$2,$1 FROM i""",
        name,
        code,
    )


@pytest.mark.asyncio
async def test_worker_recovers_then_finishes_inflight_job_on_shutdown(
    client, pool, dsn, monkeypatch, caplog
):
    from app.config.settings import ApplicationSettings
    from app.worker import main

    request = await client.submit("Oats")
    schema = await pool.fetchval("SELECT current_schema()")
    url = dsn + ("&" if "?" in dsn else "?") + f"search_path={schema}"
    monkeypatch.setenv("PURELY_DATABASE_URL", url)
    monkeypatch.setenv("PURELY_LLM_MODEL", "test-model")
    monkeypatch.setenv("PURELY_WORKER_POLL_SECONDS", "0.01")
    monkeypatch.setattr(main, "settings", ApplicationSettings())
    handlers = {}
    monkeypatch.setattr(
        asyncio.get_running_loop(), "add_signal_handler", handlers.__setitem__
    )

    class StoppingProvider(FakeProvider):
        async def analyse(self, instructions, ingredients, *, product_ingredients=None):
            handlers[signal.SIGTERM]()
            return await super().analyse(
                instructions, ingredients, product_ingredients=product_ingredients
            )

    provider = StoppingProvider([item("name:oats")])
    monkeypatch.setattr(main, "build_provider", lambda settings, schema: provider)
    claim = WorkerQueue.claim
    attempts = 0

    async def fail_once(queue):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError("private connection details")
        return await claim(queue)

    monkeypatch.setattr(WorkerQueue, "claim", fail_once)
    async with asyncio.timeout(5):
        await main.main()
    assert attempts == 2 and provider.calls == [["name:oats"]]
    assert (await client.poll(request)).status == "complete"
    assert "worker_failure=ConnectionError" in caplog.text
    assert "private connection details" not in caplog.text


@pytest.mark.asyncio
async def test_one_batch_for_shared_products_order_aliases_and_cache(
    client, pool, queue
):
    first = await client.submit(price=1)
    joined = await client.submit("Salt, Oats", price=2)
    other = await client.submit(product="Second product")
    assert first.job_id == joined.job_id != other.job_id
    provider = FakeProvider(
        [
            item("name:unrequested"),
            item("name:oats", studyLinks=["bad link"]),
            item(
                "name:salt", ingCanonicalNameList=["Table salt", "table salt", "Oats"]
            ),
        ]
    )
    worker = Worker(queue, provider)
    await asyncio.gather(worker.run_once(), Worker(queue, provider).run_once())
    await make_due(pool)
    await worker.run_once()
    assert not await worker.run_once()
    assert provider.calls == [["name:salt", "name:oats"]]
    assert (await client.poll(other)).status == "complete"
    result = await client.poll(first)
    assert result.status == "complete" and result.last_analysis_date
    assert result.price == 1 and result.is_prd_analysed
    salt, oats = result.ingredients
    assert salt.ing_canonical_name_list == ["salt", "table salt"]
    assert salt.ing_usage == "Example use" and salt.ing_risks == "Example risk"
    assert salt.ing_health_category == "Fair" and salt.ing_health_score is None
    assert (
        oats.study_links == [] and oats.disease_linked_to_ing == "Example association"
    )
    assert oats.source == "ai_estimate"
    second = await client.poll(joined)
    assert second.price == 2 and second.ingredients == [salt, oats]
    cached = await client.submit("Table salt, Oats")
    assert cached.job_id is None and cached.prd_id == result.prd_id
    assert await pool.fetchval("SELECT count(*) FROM ingredients") == 2
    assert not await pool.fetchval(
        "SELECT count(*) FROM request_details WHERE input_json ? 'inflight'"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_name, second_name",
    [
        ("Natural Flavouring Substances", "Natural Flavoring substances"),
        ("Natural Flavoring substances", "Natural Flavouring Substances"),
    ],
)
async def test_flavouring_spellings_share_analysis_across_products(
    client, pool, queue, first_name, second_name
):
    first = await client.submit(f"Flavours ({first_name})")
    key = "name:natural flavouring substances"
    provider = FakeProvider([item(key, ingStandardName=first_name)])
    await Worker(queue, provider).run_once()
    original = await client.poll(first)
    second = await client.submit(second_name, product="Second product")

    assert second.job_id is None
    assert second.prd_id != original.prd_id
    assert second.ingredients_table_id_list == original.ingredients_table_id_list
    assert second.ingredients_name_list == [second_name]
    assert second.ingredients[0].ing_standard_name == first_name.title()
    assert provider.calls == [[key]]
    assert await pool.fetchval("SELECT count(*) FROM ingredients") == 1
    assert await pool.fetchval("SELECT count(*) FROM ingredient_alias") == 2


@pytest.mark.asyncio
async def test_wait_then_send_only_uncached_together(client, pool, queue):
    await client.submit("Oats")
    other = await client.submit("Oats, Salt, Oil", product="Different")
    first = await queue.claim()
    batch = await queue.reconcile(first, dispatch=True)
    provider = FakeProvider([item("name:oil"), item("name:salt")])
    worker = Worker(queue, provider)
    assert await worker.run_once()
    assert provider.calls == []
    assert (await client.poll(other)).status == "queued"
    await queue.save(
        first,
        batch["name:oats"],
        IngredientAnalysis.model_validate(item("name:oats")),
        "fake",
    )
    await queue.reconcile(first, dispatch=False)
    await make_due(pool)
    assert await worker.run_once()
    assert provider.calls == [["name:salt", "name:oil"]]
    assert (await client.poll(other)).status == "complete"


@pytest.mark.asyncio
async def test_reclaim_fences_old_writer_and_never_rebills_after_crash(
    client, pool, queue
):
    request = await client.submit("Salt")
    old = await queue.claim()
    batch = await queue.reconcile(old, dispatch=True)
    assert await queue.claim() is None
    previous = await pool.fetchval(
        "SELECT (input_json->>'until')::timestamptz FROM request_details"
    )
    await queue.heartbeat(old, batch)
    assert (
        await pool.fetchval(
            "SELECT (input_json->>'until')::timestamptz FROM request_details"
        )
        > previous
    )
    await expire(pool)
    new = await queue.claim()
    assert new.job_id == old.job_id and new.lease_id != old.lease_id
    with pytest.raises(LostLease):
        await queue.save(
            old,
            batch["name:salt"],
            IngredientAnalysis.model_validate(item("name:salt")),
            "old",
        )
    with pytest.raises(LostLease):
        await queue.heartbeat(old, batch)
    with pytest.raises(LostLease):
        await queue.reconcile(old, dispatch=False)
    assert not await queue.reconcile(new, dispatch=True)
    assert (await client.poll(request)).status == "failed"
    assert (
        await pool.fetchval("SELECT input_json->'inflight' FROM request_details")
        is None
    )


@pytest.mark.asyncio
async def test_lost_reservation_blocks_write_even_with_active_lease(
    client, pool, queue
):
    await client.submit("Salt")
    job = await queue.claim()
    batch = await queue.reconcile(job, dispatch=True)
    await pool.execute("UPDATE request_details SET input_json=input_json-'inflight'")
    with pytest.raises(LostLease):
        await queue.save(
            job,
            batch["name:salt"],
            IngredientAnalysis.model_validate(item("name:salt")),
            "fake",
        )
    assert await pool.fetchval("SELECT count(*) FROM ingredient_analysis") == 0


@pytest.mark.asyncio
async def test_lost_reservation_during_alias_write_only_discards_one_item(
    client, pool, queue, monkeypatch
):
    from app.db import worker

    request = await client.submit()
    register_names = worker._register_names

    async def expire_first(conn, ing_id, proposal, *args):
        result = await register_names(conn, ing_id, proposal, *args)
        if proposal.input_key == "name:salt":
            raise worker.LostReservation()
        return result

    monkeypatch.setattr(worker, "_register_names", expire_first)
    provider = FakeProvider(
        [item("name:salt", ingCanonicalNameList=["Table salt"]), item("name:oats")]
    )
    await Worker(queue, provider).run_once()
    result = await client.poll(request)
    assert result.status == "partial"
    assert [i.analysis_status for i in result.ingredients] == ["failed", "analysed"]
    assert not await pool.fetchval(
        "SELECT EXISTS(SELECT FROM ingredient_alias WHERE lower(alias_name) = 'table salt')"
    )


@pytest.mark.asyncio
async def test_bad_sibling_does_not_trigger_second_call(client, pool, queue):
    request = await client.submit()
    provider = FakeProvider([item("name:salt"), item("name:oats", ingRisks=None)])
    worker = Worker(queue, provider)
    await worker.run_once()
    await make_due(pool)
    assert not await worker.run_once()
    assert len(provider.calls) == 1
    result = await client.poll(request)
    assert result.status == "partial"
    assert [i.analysis_status for i in result.ingredients] == ["analysed", "failed"]


@pytest.mark.asyncio
async def test_opt_in_retry_only_unresolved_persists_budget_across_restarts(
    client, pool
):
    request = await client.submit()
    provider = FakeProvider(
        [item("name:salt"), item("name:oats"), item("name:oats")],
        ProviderError("timeout"),
        ProviderError("rate_limit"),
    )
    settings = WorkerSettings(worker_max_attempts=3)
    for seconds in (15, 45):
        worker = Worker(WorkerQueue(pool, settings), provider)
        before = await pool.fetchval("SELECT clock_timestamp()")
        assert await worker.run_once()
        retry_at, after = await pool.fetchrow(
            "SELECT (input_json->>'run_after')::timestamptz, clock_timestamp() FROM request_details"
        )
        delay = timedelta(seconds=seconds)
        assert before + delay <= retry_at <= after + delay
        assert not await worker.run_once()
        await make_due(pool)
    assert await Worker(WorkerQueue(pool, settings), provider).run_once()
    await make_due(pool)
    assert not await Worker(WorkerQueue(pool, settings), provider).run_once()
    assert provider.calls == [["name:salt", "name:oats"], ["name:oats"], ["name:oats"]]
    row = await pool.fetchrow("SELECT * FROM request_details")
    assert json.loads(row["input_json"])["attempts"] == {"name:salt": 1, "name:oats": 3}
    assert row["attempt_count"] == 3 and row["completed_at"]
    assert (await client.poll(request)).status == "partial"
    assert not await pool.fetchval(
        "SELECT count(*) FROM request_details WHERE input_json ? 'inflight'"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("hint", "expected"), [(0, 15), (5, 15), (90, 90)])
async def test_retry_delay_respects_provider_hint(client, pool, hint, expected):
    request = await client.submit()
    failure = ProviderError(
        "service_unavailable", http_status=503, retry_after_seconds=hint
    )
    provider = FakeProvider(failure, [item("name:salt"), item("name:oats")])
    worker = Worker(WorkerQueue(pool, WorkerSettings(worker_max_attempts=3)), provider)
    before = await pool.fetchval("SELECT clock_timestamp()")
    assert await worker.run_once()
    row = await pool.fetchrow(
        "SELECT (input_json->>'run_after')::timestamptz AS run_after, request_error_logs[1] AS reason, clock_timestamp() AS now FROM request_details"
    )
    delay = timedelta(seconds=expected)
    assert before + delay <= row["run_after"] <= row["now"] + delay
    assert row["reason"] == failure.diagnostic
    assert not await worker.run_once()
    await make_due(pool)
    assert await worker.run_once()
    assert (await client.poll(request)).status == "complete"
    assert await pool.fetchval("SELECT error_code FROM request_details") is None


@pytest.mark.asyncio
async def test_provider_rejection_stops_retries_and_keeps_diagnostics_private(
    client, pool
):
    request = await client.submit()
    failure = ProviderError("request_rejected", http_status=401)
    provider = FakeProvider(failure)
    worker = Worker(WorkerQueue(pool, WorkerSettings(worker_max_attempts=3)), provider)
    assert await worker.run_once()
    row = await pool.fetchrow(
        "SELECT request_error_logs[1] AS reason, request_status AS status, input_json->'run_after' AS run_after FROM request_details"
    )
    assert row["reason"] == failure.diagnostic
    assert row["status"] == "failed" and row["run_after"] is None
    assert not await pool.fetchval(
        "SELECT count(*) FROM request_details WHERE input_json ? 'inflight'"
    )
    result = await client.poll(request)
    assert result.reason == "No ingredient analysis is available."
    assert "request_rejected" not in result.model_dump_json()
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_no_matching_results_records_invalid_output(client, pool, queue):
    request = await client.submit()
    provider = FakeProvider([item("name:other"), item("name:salt", ingRisks=None)])
    assert await Worker(queue, provider).run_once()
    assert (await client.poll(request)).status == "failed"
    reason = await pool.fetchval(
        "SELECT request_error_logs[attempt_count] FROM request_details ORDER BY request_id DESC LIMIT 1"
    )
    assert reason == "provider_failure=invalid_output http_status=unknown"
    assert not await pool.fetchval(
        "SELECT count(*) FROM request_details WHERE input_json ? 'inflight'"
    )


@pytest.mark.asyncio
async def test_transient_failures_preserve_last_status_across_attempts(client, pool):
    request = await client.submit()
    provider = FakeProvider(
        ProviderError("timeout", http_status=504),
        ProviderError("service_unavailable", http_status=503),
        ProviderError("timeout", http_status=504),
    )
    queue = WorkerQueue(pool, WorkerSettings(worker_max_attempts=3))
    for status in (504, 503, 504):
        await make_due(pool)
        assert await Worker(queue, provider).run_once()
        reason = await pool.fetchval(
            "SELECT request_error_logs[attempt_count] FROM request_details ORDER BY request_id DESC LIMIT 1"
        )
        assert reason.endswith(f"http_status={status}")
    assert (await client.poll(request)).status == "failed"
    assert len(provider.calls) == 3 and not await queue.claim()


@pytest.mark.asyncio
async def test_insufficient_evidence_is_cached_and_failed_refresh_is_stale(
    client, pool, queue
):
    request = await client.submit("Sample grain")
    provider = FakeProvider(
        [
            item(
                "name:sample grain",
                analysisStatus="insufficient_evidence",
                ingStandardName=None,
                ingUsage=None,
                ingRisks=None,
                ingType=None,
                diseaseLinkedToIng=None,
            )
        ],
        ProviderError("truncation"),
    )
    worker = Worker(queue, provider)
    await worker.run_once()
    first = await client.poll(request)
    assert first.status == "partial"
    assert first.ingredients[0].label_text == "Sample grain"
    assert (await client.submit("Sample grain")).job_id is None
    assert not await worker.run_once()
    await pool.execute("UPDATE ingredients SET is_ing_analysed=false")
    refresh = await client.submit("Sample grain")
    assert "STALE_ANALYSIS" in refresh.previous_result.warnings
    assert (await client.poll(refresh)).previous_result.ingredients == first.ingredients
    await worker.run_once()
    final = await client.poll(refresh)
    assert final.status == "partial" and "STALE_ANALYSIS" in final.warnings
    assert final.ingredients == first.ingredients
    assert len(provider.calls) == 2
    assert (
        await pool.fetchval(
            "SELECT error_code FROM request_details ORDER BY request_id DESC LIMIT 1"
        )
        == "truncation"
    )


@pytest.mark.asyncio
async def test_code_alias_is_reused_and_refresh_updates_existing_id(
    client, queue, pool
):
    await register_code(pool)
    request = await client.submit("Example additive")
    provider = FakeProvider(
        [item("name:example additive", ingCanonicalNameList=["E322", "INS 322"])],
        [item("ins:322", ingStandardName="Example additive", ingUsage="Updated use")],
    )
    worker = Worker(queue, provider)
    await worker.run_once()
    first = await client.poll(request)
    assert first.ingredients[0].ing_canonical_name_list == ["322", "example additive"]
    assert await pool.fetchval("SELECT ins_code FROM ins_registry") == "322"
    cached = await client.submit("INS 322")
    assert cached.job_id is None and cached.prd_id == first.prd_id
    await pool.execute("UPDATE ingredients SET is_ing_analysed=false")
    refresh = await client.submit("E322")
    assert refresh.previous_result.status == "partial"
    assert await worker.run_once()
    latest = await client.poll(request)
    assert latest.status == "complete"
    assert latest.ingredients[0].ing_id == first.ingredients[0].ing_id
    assert latest.ingredients[0].ing_usage == "Updated use"
    assert provider.calls == [["name:example additive"], ["ins:322"]]


@pytest.mark.asyncio
async def test_reclaim_before_dispatch_sends_one_full_batch(client, pool, queue):
    names = [f"Sample {n}" for n in range(60)]
    request = await client.submit(", ".join(names))
    assert await queue.claim()
    await expire(pool)
    keys = [f"name:{name.casefold()}" for name in names]
    provider = FakeProvider([item(key) for key in reversed(keys)])
    assert await Worker(queue, provider).run_once()
    result = await client.poll(request)
    assert result.status == "complete" and result.ingredients_name_list == names
    assert provider.calls == [keys]


@pytest.mark.asyncio
async def test_default_provider_failure_releases_entire_batch(client, pool, queue):
    request = await client.submit()
    provider = FakeProvider(ProviderError("timeout"))
    worker = Worker(queue, provider)
    await worker.run_once()
    await make_due(pool)
    assert not await worker.run_once()
    assert provider.calls == [["name:salt", "name:oats"]]
    result = await client.poll(request)
    assert result.status == "failed" and result.reason
    assert all(
        i.analysis_status == "failed" and i.source is None for i in result.ingredients
    )
    assert await pool.fetchval(
        "SELECT bool_and(NOT input_json ? 'inflight') FROM request_details"
    )


def test_typed_and_unparsed_duplicates_are_all_rejected():
    salt = IngredientAnalysis.model_validate(item("name:salt"))
    oats = IngredientAnalysis.model_validate(item("name:oats"))
    batch = AnalysisBatch(items=[salt, salt, oats, item("name:oats"), item("name:oil")])
    assert [result.input_key for result in batch.items] == ["name:oil"]


def test_study_link_validation_rejects_empty_host_labels_and_bad_escapes():
    result = IngredientAnalysis.model_validate(
        item(
            "name:oats",
            studyLinks=[
                "https://@example.org",
                "https://..",
                "https://bad..example.org",
                "https://example.org/%zz",
                "https://example.org/a%20b",
            ],
        )
    )
    assert result.study_links == ["https://example.org/a%20b"]


@pytest.mark.asyncio
async def test_standard_name_conflict_is_isolated_and_rolls_back_aliases(
    client, queue, pool, caplog
):
    request = await client.submit()
    provider = FakeProvider(
        [
            item(
                "name:salt",
                ingStandardName="Oats",
                ingCanonicalNameList=["Wrong alias"],
            ),
            item("name:oats"),
        ]
    )
    await Worker(queue, provider).run_once()
    result = await client.poll(request)
    assert result.status == "partial"
    salt, oats = result.ingredients
    assert salt.analysis_status == "failed" and salt.ing_risks is None
    assert (
        f"item_skipped=IdentityConflict ing_id={salt.ing_id} reason=disputed_standard_name"
        in caplog.text
    )
    assert "Wrong alias" not in caplog.text
    assert oats.analysis_status == "analysed"
    assert not await pool.fetchval(
        "SELECT EXISTS(SELECT FROM ingredient_alias WHERE lower(alias_name) = 'wrong alias')"
    )
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_refresh_through_name_cannot_change_known_code(
    client, queue, pool, caplog
):
    await register_code(pool)
    await client.submit("E322")
    worker = Worker(
        queue,
        FakeProvider(
            [item("ins:322", ingStandardName="Example additive")],
            [
                item(
                    "name:example additive",
                    ingCanonicalNameList=["E476"],
                    ingUsage="Wrong code",
                )
            ],
        ),
    )
    await worker.run_once()
    await pool.execute("UPDATE ingredients SET is_ing_analysed=false")
    request = await client.submit("Example additive")
    await worker.run_once()
    result = await client.poll(request)
    assert result.status == "partial" and "STALE_ANALYSIS" in result.warnings
    assert "reason=ins_code_mismatch" in caplog.text
    assert result.ingredients[0].ing_usage == "Example use"
    assert await pool.fetchval("SELECT ins_code FROM ins_registry") == "322"


@pytest.mark.asyncio
async def test_ambiguous_synonym_cannot_hide_a_contradictory_refresh(
    client, queue, pool
):
    await register_code(pool)
    await client.submit("E322")
    provider = FakeProvider(
        [item("ins:322", ingStandardName="Example additive")],
        [
            item(
                "name:example additive",
                ingCanonicalNameList=["E476", "Bad synonym"],
                ingUsage="Wrong analysis",
            ),
            item("ins:476", ingStandardName="Second additive"),
        ],
    )
    worker = Worker(queue, provider)
    await worker.run_once()
    await pool.execute("UPDATE ingredients SET is_ing_analysed=false")
    await register_code(pool, "Second additive", "476")
    request = await client.submit("Example additive, E476", product="Two additives")
    await worker.run_once()
    result = await client.poll(request)
    assert result.status == "partial" and "STALE_ANALYSIS" in result.warnings
    first, second = result.ingredients
    assert first.ing_usage == "Example use"
    assert second.ing_standard_name == "Second Additive"
    assert not await pool.fetchval(
        "SELECT EXISTS(SELECT FROM ingredient_alias WHERE lower(alias_name) = 'bad synonym')"
    )


@pytest.mark.asyncio
async def test_conflict_with_legacy_identity_does_not_abort_siblings(
    client, queue, pool
):
    await register_code(pool, "Existing", "123")
    request = await client.submit()
    provider = FakeProvider(
        [
            item("name:salt", ingStandardName="Existing"),
            item("name:oats", ingCanonicalNameList=["Existing", "E123", "Valid alias"]),
        ]
    )
    await Worker(queue, provider).run_once()
    result = await client.poll(request)
    assert result.status == "partial"
    salt, oats = result.ingredients
    assert salt.analysis_status == "failed"
    assert oats.ing_canonical_name_list == ["oats", "valid alias"]
    assert await pool.fetchval("SELECT count(*) FROM ingredient_alias") == 3


@pytest.mark.asyncio
async def test_losing_one_reservation_keeps_other_results(client, queue, pool):
    request = await client.submit()

    class Reassigned(FakeProvider):
        async def analyse(self, instructions, ingredients, *, product_ingredients=None):
            await pool.execute("""UPDATE request_details SET input_json=jsonb_set(
                        input_json, '{inflight}', '["name:oats"]')""")
            return await super().analyse(
                instructions, ingredients, product_ingredients=product_ingredients
            )

    provider = Reassigned([item("name:salt"), item("name:oats")])
    worker = Worker(queue, provider)
    await worker.run_once()
    assert (
        await pool.fetchval(
            "SELECT ing_standard_name FROM ingredients WHERE is_ing_analysed"
        )
        == "Oats"
    )
    assert (await client.poll(request)).status == "partial"
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_cached_row_lock_does_not_block_unrelated_work(client, queue, pool):
    await client.submit("Salt")
    await Worker(queue, FakeProvider([item("name:salt")])).run_once()
    await client.submit("Oats, Salt", product="Salted oats")
    job = await queue.claim()
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT FROM ingredients WHERE is_ing_analysed FOR UPDATE")
        async with asyncio.timeout(2):
            batch = await queue.reconcile(job, dispatch=True)
    assert list(batch) == ["name:oats"]


@pytest.mark.asyncio
async def test_graph_receives_only_ingredient_key_and_name(client, queue, pool):
    await register_code(pool)
    from dataclasses import asdict

    await client.submit("Filling (Salt, Emulsifier (E322))")
    job = await queue.claim()
    assert [asdict(ingredient) for ingredient in job.items] == [
        {"key": "name:salt", "name": "Salt"},
        {"key": "ins:322", "name": "E322"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("names", ["Salt, Oats, Oil", "Oats, Salt, Oil"])
async def test_disputed_standard_name_cannot_be_awarded_by_order(
    client, queue, pool, names
):
    request = await client.submit(names)
    provider = FakeProvider(
        [
            item(
                "name:salt",
                ingStandardName="Shared name",
                ingCanonicalNameList=["First alias"],
            ),
            item(
                "name:oats",
                ingStandardName="SHARED NAME",
                ingCanonicalNameList=["Second alias"],
            ),
            item("name:oil"),
        ]
    )
    await Worker(queue, provider).run_once()
    result = await client.poll(request)
    assert [i.analysis_status for i in result.ingredients] == [
        "failed",
        "failed",
        "analysed",
    ]
    assert await pool.fetchval("SELECT count(*) FROM ingredient_alias") == 3


@pytest.mark.asyncio
async def test_disputed_standard_name_keeps_existing_owner(client, queue):
    request = await client.submit("Oats, Salt")
    provider = FakeProvider(
        [item("name:oats", ingStandardName="Salt"), item("name:salt")]
    )
    await Worker(queue, provider).run_once()
    oats, salt = (await client.poll(request)).ingredients
    assert oats.analysis_status == "failed"
    assert salt.analysis_status == "analysed" and salt.ing_standard_name == "Salt"


@pytest.mark.asyncio
async def test_suggested_alias_cannot_take_a_sibling_standard_name(client, queue, pool):
    request = await client.submit()
    provider = FakeProvider(
        [
            item("name:salt", ingCanonicalNameList=["Oat grain", "Shared", "Sea salt"]),
            item(
                "name:oats",
                ingStandardName="Oat grain",
                ingCanonicalNameList=["Shared"],
            ),
        ]
    )
    await Worker(queue, provider).run_once()
    result = await client.poll(request)
    assert result.status == "complete"
    salt, oats = result.ingredients
    assert salt.ing_canonical_name_list == ["salt", "sea salt"]
    assert oats.ing_canonical_name_list == ["oats", "oat grain"]
    assert not await pool.fetchval(
        "SELECT EXISTS(SELECT FROM ingredient_alias WHERE lower(alias_name) = 'shared')"
    )
    cached = await client.submit("Oat grain", product="Plain oats")
    assert cached.ingredients == [oats]


@pytest.mark.asyncio
async def test_claim_skips_locked_jobs_and_recovers_expired_leases(client, pool, queue):
    first = await client.submit("Salt")
    second = await client.submit("Oats", product="Other product")
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            "SELECT FROM request_details WHERE input_json->>'request_id' = $1 FOR UPDATE",
            str(first.request_id),
        )
        async with asyncio.timeout(2):
            claimed = await queue.claim()
        assert claimed.job_id == second.job_id
    await expire(pool)
    a, b = await asyncio.gather(queue.claim(), queue.claim())
    assert {a.job_id, b.job_id} == {first.job_id, second.job_id}
    assert claimed.lease_id not in (a.lease_id, b.lease_id)
    assert await queue.claim() is None


@pytest.mark.asyncio
async def test_heartbeat_cancels_inflight_model_on_lease_loss(client, pool):
    request = await client.submit("Salt")
    queue = WorkerQueue(pool, WorkerSettings(worker_lease_seconds=3))
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class SlowProvider:
        async def analyse(self, instructions, ingredients, *, product_ingredients=None):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        tasks.create_task(Worker(queue, SlowProvider()).run_once())
        await started.wait()
        await expire(pool)
        replacement = await queue.claim()
        await cancelled.wait()
    assert replacement.job_id == request.job_id
    assert (
        await pool.fetchval("SELECT (input_json->>'lease')::uuid FROM request_details")
        == replacement.lease_id
    )
    assert (
        await pool.fetchval("SELECT count(*) FROM ingredients WHERE is_ing_analysed")
        == 0
    )


@pytest.mark.asyncio
async def test_retry_does_not_expand_when_a_cached_item_ages_out(client, pool, queue):
    await client.submit("Salt")
    await Worker(queue, FakeProvider([item("name:salt")])).run_once()
    request = await client.submit("Salt, Oats", product="Salted oats")
    provider = FakeProvider(ProviderError("timeout"), [item("name:oats")])
    worker = Worker(WorkerQueue(pool, WorkerSettings(worker_max_attempts=3)), provider)
    await worker.run_once()
    await pool.execute("""UPDATE ingredients SET is_ing_analysed=false
                          WHERE yp_ingredient_key(ing_standard_name) = 'salt'""")
    await make_due(pool)
    await worker.run_once()
    await make_due(pool)
    assert not await worker.run_once()
    assert provider.calls == [["name:oats"], ["name:oats"]]
    result = await client.poll(request)
    assert result.status == "partial" and "STALE_ANALYSIS" in result.warnings


@pytest.mark.asyncio
async def test_distinct_names_different_ingredient_sets_create_separate_products(
    client, pool, queue
):
    oats = await client.submit("Oats")
    milk = await client.submit("Milk", product="Plain milk")
    joined = await client.submit("Milk", product="Plain milk", price=12)
    assert oats.job_id != milk.job_id == joined.job_id
    provider = FakeProvider([item("name:oats")], [item("name:milk")])
    worker = Worker(queue, provider)
    assert await worker.run_once()
    assert await worker.run_once()
    first, second = await client.poll(oats), await client.poll(milk)
    assert first.prd_id != second.prd_id == (await client.poll(joined)).prd_id
    assert first.ingredients_name_list == ["Oats"]
    assert second.ingredients_name_list == ["Milk"]
    assert (
        (await client.poll(joined)).status
        == first.status
        == second.status
        == "complete"
    )
    assert provider.calls == [["name:oats"], ["name:milk"]]
    assert await pool.fetchval("SELECT count(*) FROM products") == 2


@pytest.mark.asyncio
async def test_product_processing_category_uses_whole_label_and_survives_refresh(
    client, pool, queue
):
    provider = FakeProvider(
        {
            "items": [item("name:oats")],
            "prdProcessingCategory": "NOVA 1 - Unprocessed or Minimally Processed Foods",
        },
        {
            "items": [item("name:salt")],
            "prdProcessingCategory": "NOVA 3 - Processed Foods",
        },
        ProviderError("service_unavailable", http_status=503),
        {
            "items": [item("name:oats"), item("name:salt")],
            "prdProcessingCategory": None,
        },
    )
    worker = Worker(queue, provider)
    first = await client.submit("Oats", product="Plain oats")
    assert await worker.run_once()
    second = await client.submit("Oats, Salt", product="Salted oats")
    assert await worker.run_once()
    assert provider.calls == [["name:oats"], ["name:salt"]]
    assert provider.labels == [["Oats"], ["Oats", "Salt"]]
    result = await client.poll(second)
    assert result.prd_processing_category == "NOVA 3 - Processed Foods"
    assert result.model_dump()["prdProcessingCategory"] == "NOVA 3 - Processed Foods"
    assert all(i.processing_category is None for i in result.ingredients)
    assert (
        await client.poll(first)
    ).prd_processing_category == "NOVA 1 - Unprocessed or Minimally Processed Foods"
    cached = await client.submit("Oats, Salt", product="Salted oats")
    assert (
        cached.job_id is None
        and cached.prd_processing_category == "NOVA 3 - Processed Foods"
    )
    other = await client.submit("Salt, Oats", product="Another food")
    assert other.job_id is None and other.prd_processing_category is None
    assert not await worker.run_once()
    await pool.execute("UPDATE ingredients SET is_ing_analysed=false")
    for expected in ("partial", "complete"):
        refresh = await client.submit("Oats, Salt", product="Salted oats")
        assert (
            refresh.previous_result.prd_processing_category
            == "NOVA 3 - Processed Foods"
        )
        assert await worker.run_once()
        final = await client.poll(refresh)
        assert final.status == expected
        assert final.prd_processing_category == "NOVA 3 - Processed Foods"
    assert len(provider.calls) == 4


@pytest.mark.asyncio
async def test_expired_lease_cannot_set_product_processing_category(
    client, queue, pool
):
    await client.submit("Oats")
    job = await queue.claim()
    await expire(pool)
    with pytest.raises(LostLease):
        await queue.reconcile(
            job,
            dispatch=False,
            product_category="NOVA 4 - Ultra-Processed Foods (UPFs)",
        )
    assert await pool.fetchval("SELECT prd_processing_category FROM products") is None


def test_invalid_product_category_preserves_valid_ingredients():
    response = AnalysisBatch.model_validate(
        {
            "items": [item("name:salt")],
            "prdProcessingCategory": "ultra_processed_marker",
        }
    )
    assert response.prd_processing_category is None
    assert response.items[0].input_key == "name:salt"


@pytest.mark.asyncio
async def test_unidentified_result_never_adds_aliases_and_can_be_refreshed(
    client, pool, queue
):
    request = await client.submit("Vegetable protein, Salt")
    assert await pool.fetchval("SELECT count(*) FROM ingredient_analysis") == 0
    assert await pool.fetchval("SELECT count(*) FROM ingredient_alias") == 2
    provider = FakeProvider(
        [
            item(
                "name:vegetable protein",
                analysisStatus="insufficient_evidence",
                ingStandardName=None,
                ingCanonicalNameList=["Untrusted", "E322", "Table salt"],
            ),
            item("name:salt", ingCanonicalNameList=["Table salt"]),
        ],
        [item("name:vegetable protein", ingStandardName="Identified protein")],
    )
    worker = Worker(queue, provider)
    await worker.run_once()
    first = await client.poll(request)
    unknown, salt = first.ingredients
    assert first.status == "partial" and unknown.label_text == "Vegetable protein"
    assert unknown.ing_canonical_name_list == ["vegetable protein"]
    assert salt.ing_canonical_name_list == ["salt", "table salt"]
    assert (
        await pool.fetchval("SELECT count(*) FROM ingredients WHERE is_ing_analysed")
        == 2
    )
    assert [
        r["alias_name"]
        for r in await pool.fetch(
            "SELECT alias_name FROM ingredient_alias ORDER BY alias_id"
        )
    ] == ["vegetable protein", "salt", "table salt"]
    await pool.execute(
        "UPDATE ingredients SET is_ing_analysed=false WHERE yp_ingredient_key(ing_standard_name)='vegetable protein'"
    )
    refresh = await client.submit("Vegetable protein, Salt")
    await worker.run_once()
    updated = await client.poll(refresh)
    assert updated.status == "complete"
    assert updated.ingredients_table_id_list == first.ingredients_table_id_list
    assert (await client.poll(request)).ingredients == updated.ingredients
    assert not await pool.fetchval(
        "SELECT EXISTS(SELECT FROM ingredient_alias WHERE alias_name IN ('322','untrusted'))"
    )


@pytest.mark.asyncio
async def test_null_name_refresh_keeps_previous_analysis_and_aliases(
    client, pool, queue
):
    provider = FakeProvider(
        [item("name:salt", ingCanonicalNameList=["Table salt"])],
        [
            item(
                "name:salt",
                analysisStatus="insufficient_evidence",
                ingStandardName=None,
                ingCanonicalNameList=["Bad alias"],
            )
        ],
    )
    worker = Worker(queue, provider)
    original = await client.submit("Salt")
    await worker.run_once()
    before = await client.poll(original)
    await pool.execute("UPDATE ingredients SET is_ing_analysed=false")
    refresh = await client.submit("Salt")
    await worker.run_once()
    result = await client.poll(refresh)
    assert result.ingredients == before.ingredients
    assert "STALE_ANALYSIS" in result.warnings
    assert await pool.fetchval("SELECT count(*) FROM ingredient_alias") == 2


@pytest.mark.asyncio
async def test_hyphenated_codes_reuse_cache_and_dispatch_once(
    client, pool, queue, caplog
):
    provider = FakeProvider(
        [item("ins:471", ingStandardName="Existing additive")],
        [item("ins:322", ingStandardName="Lecithin")],
    )
    worker = Worker(queue, provider)
    await register_code(pool, "Lecithin")
    await register_code(pool, "Existing additive", "471")
    await client.submit("INS 471", product="Single additive")
    await worker.run_once()
    request = await client.submit(
        "INS 322, Emulsifier - E322, Lecithin, Emulsifier - E471"
    )
    await worker.run_once()
    result = await client.poll(request)
    assert result.status == "complete"
    assert provider.calls == [["ins:471"], ["ins:322"]]
    assert [i.ing_standard_name for i in result.ingredients] == [
        "Lecithin",
        "Existing Additive",
    ]
    assert await pool.fetchval("SELECT count(*) FROM ingredients") == 2
    assert not await pool.fetchval(
        "SELECT EXISTS(SELECT FROM ingredient_alias WHERE lower(alias_name) LIKE 'emulsifier%')"
    )
    assert "IdentityConflict" not in caplog.text


@pytest.mark.asyncio
async def test_refresh_replaces_current_analysis_and_invalidates_all_scores(
    client, pool, queue
):
    first = await client.submit("Salt, Salt")
    provider = FakeProvider(
        [item("name:salt", studyLinks=["https://example.org/study"])],
        [item("name:salt", ingUsage="New usage", diseaseLinkedToIng=None)],
    )
    worker = Worker(queue, provider)
    await worker.run_once()
    result = await client.poll(first)
    assert len(result.ingredients) == 1
    assert provider.calls == [["name:salt"]]
    other = await client.submit("Salt", product="Other product")
    assert other.status == "complete" and other.prd_id != result.prd_id
    await pool.execute("""
        UPDATE products SET prd_health_score=85;
        UPDATE ingredients SET is_ing_analysed=false;
        UPDATE ingredient_analysis SET llm='old@v0', confidence_score=80,last_verified_at=now();
    """)
    refresh = await client.submit("Salt, Salt")
    assert refresh.previous_result
    await worker.run_once()
    assert not await pool.fetchval(
        "SELECT count(*) FROM products WHERE prd_health_score IS NOT NULL"
    )
    row = await pool.fetchrow("""SELECT a.*,i.is_ing_analysed,i.last_analysis_date AS stamp
        FROM ingredient_analysis a JOIN ingredients i USING(ing_id)""")
    assert row["is_ing_analysed"] and row["stamp"] == row["last_analysis_date"]
    assert row["ing_usage"] == "New usage" and row["llm"] == "fake@v1"
    assert row["related_study_links"] == row["ing_diseases"] == []
    assert row["ing_functional_class"] == ["Test type"]
    assert row["confidence_score"] is row["last_verified_at"] is None
    assert row["created_at"] < row["updated_at"]
    assert await pool.fetchval("SELECT count(*) FROM ingredient_analysis") == 1


@pytest.mark.asyncio
async def test_model_cannot_register_an_ins_code(client, pool, queue):
    await client.submit("Example additive")
    await Worker(
        queue,
        FakeProvider(
            [item("name:example additive", ingCanonicalNameList=["INS 322", "E322"])]
        ),
    ).run_once()
    assert not await pool.fetchval("SELECT count(*) FROM ins_registry")
    assert await pool.fetchval(
        "SELECT array_agg(alias_name) FROM ingredient_alias"
    ) == ["example additive"]


@pytest.mark.asyncio
async def test_unknown_code_validation_retry_and_name_cache(client, pool, queue):
    provider = FakeProvider(
        [item("ins:500(ii)", ingStandardName="E500(ii)")],
        [
            item(
                "ins:500(ii)",
                ingStandardName="Sodium Bicarbonate",
                ingCanonicalNameList=["Baking   Soda", "BAKING SODA", "INS-500(ii)"],
            )
        ],
    )
    worker = Worker(queue, provider)
    request = await client.submit("Raising Agent (500(ii)), E500(ii)")
    await worker.run_once()
    assert (await client.poll(request)).status == "failed"
    assert not await pool.fetchval("SELECT is_ing_analysed FROM ingredients")
    assert not await pool.fetchval("SELECT count(*) FROM ingredient_analysis")
    retry = await client.submit("INS-500(ii)", product="Single additive")
    await worker.run_once()
    result = await client.poll(retry)
    assert result.status == "complete"
    assert result.ingredients[0].ing_standard_name == "Sodium Bicarbonate (500(ii))"
    assert (
        await pool.fetchval("SELECT ing_standard_name FROM ingredients")
        == result.ingredients[0].ing_standard_name
    )
    assert set(result.ingredients[0].ing_canonical_name_list) == {
        "500(ii)",
        "baking soda",
        "sodium bicarbonate",
    }
    cached = await client.submit(
        "Baking soda, Sodium bicarbonate, 500(ii)", product="Three occurrences"
    )
    assert cached.job_id is None
    assert cached.ingredients_table_id_list == result.ingredients_table_id_list
    assert not await pool.fetchval("SELECT count(*) FROM ins_registry")
    assert provider.calls == [["ins:500(ii)"], ["ins:500(ii)"]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "match", ["unique", "multiple", "linked", "owned_code", "owned_name", "partial"]
)
async def test_canonical_registry_link_is_exact_and_conservative(
    client, pool, queue, caplog, match
):
    await pool.execute(
        "INSERT INTO ins_registry(ins_code,additive_name) VALUES ('330',' Citric   Acid ')"
    )
    if match == "multiple":
        await pool.execute(
            "INSERT INTO ins_registry(ins_code,additive_name) VALUES ('296','malic acid')"
        )
    if match in {"linked", "owned_code", "owned_name"}:
        owner = await pool.fetchval(
            "INSERT INTO ingredients(ing_standard_name) VALUES ('existing') RETURNING ing_id"
        )
        if match == "linked":
            await pool.execute("UPDATE ins_registry SET ing_id=$1", owner)
        else:
            await pool.execute(
                "INSERT INTO ingredient_alias(ing_id,alias_name) VALUES ($1,$2)",
                owner,
                "330" if match == "owned_code" else "citric acid",
            )
    request = await client.submit("Sour salt")
    synonyms = ["citric"] if match == "partial" else ["CITRIC   ACID", "Malic Acid"]
    await Worker(
        queue, FakeProvider([item("name:sour salt", ingCanonicalNameList=synonyms)])
    ).run_once()
    result = await client.poll(request)
    assert result.status == "complete"
    ing = result.ingredients[0]
    if match == "unique":
        assert ing.ing_standard_name == "Citric Acid (330)"
        assert (
            await pool.fetchval("SELECT ing_standard_name FROM ingredients")
            == ing.ing_standard_name
        )
        assert await pool.fetchval("SELECT ing_id FROM ins_registry") == ing.ing_id
        assert {"citric acid", "sour salt", "330"} <= set(ing.ing_canonical_name_list)
        assert (await client.submit("E330")).job_id is None
    else:
        assert ing.ing_standard_name == "Sour Salt"
        assert not {"citric acid", "330"} & set(ing.ing_canonical_name_list)
        assert not await pool.fetchval(
            "SELECT count(*) FROM ins_registry WHERE ing_id=$1", ing.ing_id
        )
        if match != "partial":
            assert "possible_duplicate" in caplog.text
        if match == "linked":
            assert await pool.fetchval("SELECT ing_id FROM ins_registry") == owner
        if match in {"owned_code", "owned_name"}:
            assert (
                await pool.fetchval(
                    "SELECT count(*) FROM ingredient_alias WHERE ing_id=$1", owner
                )
                == 1
            )


@pytest.mark.asyncio
async def test_analysis_failure_undoes_registry_name_and_alias_writes(
    client, pool, queue
):
    import asyncpg

    await pool.execute(
        "INSERT INTO ins_registry(ins_code,additive_name) VALUES ('330','citric acid')"
    )
    await client.submit("Sour salt")
    job = await queue.claim()
    batch = await queue.reconcile(job, dispatch=True)
    proposal = IngredientAnalysis.model_validate(
        item("name:sour salt", ingCanonicalNameList=["Citric Acid"])
    )
    ing_id = batch["name:sour salt"]
    # Reject the final upsert after links, aliases and rename have been attempted.
    with pytest.raises(asyncpg.CheckViolationError):
        await pool.execute(
            "ALTER TABLE ingredient_analysis ADD CONSTRAINT simulate_failure CHECK (false)"
        )
        await queue.save(job, ing_id, proposal, "fake")
    assert await pool.fetchval("SELECT ing_id FROM ins_registry") is None
    assert (
        await pool.fetchval("SELECT ing_standard_name FROM ingredients") == "Sour Salt"
    )
    assert await pool.fetchval(
        "SELECT array_agg(alias_name) FROM ingredient_alias"
    ) == ["sour salt"]
    assert not await pool.fetchval("SELECT is_ing_analysed FROM ingredients")
    assert not await pool.fetchval("SELECT count(*) FROM ingredient_analysis")
    await pool.execute(
        "ALTER TABLE ingredient_analysis DROP CONSTRAINT simulate_failure"
    )
    await queue.save(job, ing_id, proposal, "fake")
    assert await pool.fetchval("SELECT ing_id FROM ins_registry") == ing_id
    assert await pool.fetchval("SELECT is_ing_analysed FROM ingredients")


@pytest.mark.asyncio
async def test_flag_without_row_repaired_before_failed_dispatch(client, pool, queue):
    await pool.execute(
        "INSERT INTO ingredients(ing_standard_name,is_ing_analysed) VALUES ('salt',true)"
    )
    request = await client.submit("Salt")
    await Worker(queue, FakeProvider(ProviderError("timeout"))).run_once()
    assert (await client.poll(request)).status == "failed"
    assert not await pool.fetchval("SELECT is_ing_analysed FROM ingredients")
    retry = await client.submit("Salt")
    await Worker(queue, FakeProvider([item("name:salt")])).run_once()
    assert (await client.poll(retry)).status == "complete"


@pytest.mark.asyncio
async def test_parallel_workers_compete_for_one_unlinked_row(
    client, pool, queue, caplog
):
    await pool.execute(
        "INSERT INTO ins_registry(ins_code,additive_name) VALUES ('330','citric acid')"
    )
    requests = [
        await client.submit(name, product=name)
        for name in ("First salt", "Second salt")
    ]
    gate = asyncio.Barrier(2)

    class Concurrent(FakeProvider):
        async def analyse(self, instructions, ingredients, *, product_ingredients=None):
            await asyncio.wait_for(gate.wait(), timeout=5)
            return await super().analyse(
                instructions, ingredients, product_ingredients=product_ingredients
            )

    provider = Concurrent(
        *[
            [
                item(key, ingCanonicalNameList=["Citric Acid"])
                for key in ("name:first salt", "name:second salt")
            ]
        ]
        * 2
    )
    await asyncio.gather(*(Worker(queue, provider).run_once() for _ in requests))
    results = [(await client.poll(r)).ingredients[0] for r in requests]
    assert all(i.is_ing_analysed for i in results)
    assert len({i.ing_id for i in results}) == 2
    linked = await pool.fetchval("SELECT ing_id FROM ins_registry")
    assert [i.ing_id for i in results if "330" in i.ing_canonical_name_list] == [linked]
    assert await pool.fetchval("SELECT count(*) FROM ingredient_analysis") == 2
    assert "possible_duplicate" in caplog.text


@pytest.mark.parametrize(
    "name", ["Unknown", "N/A", "Emulsifier", "E330", "Citric Acid (INS 296)"]
)
def test_code_requires_specific_consistent_additive_name(name):
    assert not AnalysisBatch.model_validate(
        {"items": [item("ins:330", ingStandardName=name)]}
    ).items


def test_additive_name_does_not_repeat_suffix():
    proposal = IngredientAnalysis.model_validate(
        item("ins:500(ii)", ingStandardName="Sodium Bicarbonate (INS-500(II))")
    )
    assert proposal.ing_standard_name == "Sodium Bicarbonate"


@pytest.mark.asyncio
async def test_worker_rechecks_registry_after_inference(client, pool, queue, caplog):
    request = await client.submit("E330")

    class ImportDuringInference(FakeProvider):
        async def analyse(self, instructions, ingredients, *, product_ingredients=None):
            await register_code(pool, "Other owner", "330")
            return await super().analyse(
                instructions, ingredients, product_ingredients=product_ingredients
            )

    await Worker(
        queue, ImportDuringInference([item("ins:330", ingStandardName="Citric acid")])
    ).run_once()
    failed = await client.poll(request)
    assert failed.status == "failed"
    assert "input_ownership_changed" in caplog.text
    assert (
        await pool.fetchval("SELECT ing_id FROM ins_registry")
        != failed.ingredients[0].ing_id
    )
    assert await pool.fetchval("SELECT count(*) FROM ingredient_analysis") == 0
    assert await pool.fetchval(
        "SELECT array_agg(alias_name) FROM ingredient_alias"
    ) == ["330"]


@pytest.mark.asyncio
async def test_worker_does_not_overwrite_completion_during_inference(
    client, pool, queue
):
    request = await client.submit("Salt")

    class CompleteElsewhere(FakeProvider):
        async def analyse(self, instructions, ingredients, *, product_ingredients=None):
            await pool.execute("""
                INSERT INTO ingredient_analysis(ing_id, llm, ing_usage)
                    SELECT ing_id,'imported','Already saved' FROM ingredients;
                UPDATE ingredients SET is_ing_analysed=true;
            """)
            return await super().analyse(
                instructions, ingredients, product_ingredients=product_ingredients
            )

    await Worker(
        queue,
        CompleteElsewhere([item("name:salt", ingCanonicalNameList=["New alias"])]),
    ).run_once()
    result = await client.poll(request)
    assert result.ingredients[0].ing_usage == "Already saved"
    assert result.ingredients[0].ing_canonical_name_list == ["salt"]


@pytest.mark.asyncio
async def test_unknown_code_can_be_named_without_taking_existing_alias(
    client, pool, queue, caplog
):
    request = await client.submit("Citric acid, E330")
    await Worker(
        queue,
        FakeProvider(
            [item("name:citric acid"), item("ins:330", ingStandardName="Citric acid")]
        ),
    ).run_once()
    name, code = (await client.poll(request)).ingredients
    assert name.ing_id != code.ing_id and name.is_ing_analysed and code.is_ing_analysed
    assert name.ing_canonical_name_list == ["citric acid"]
    assert code.ing_standard_name == "Citric Acid (330)"
    assert code.ing_canonical_name_list == ["330"]
    assert "possible_duplicate" in caplog.text


@pytest.mark.asyncio
async def test_display_names_reuse_case_insensitive_ids_and_analysis(
    client, pool, queue
):
    await pool.execute(
        "INSERT INTO ins_registry(ins_code, additive_name) VALUES ('330', 'cITRIC   acid')"
    )
    request = await client.submit("SEA  SALT, INS 330", product="leMON   SOda 250 ml")
    provider = FakeProvider(
        [
            item("name:sea salt", ingCanonicalNameList=["MARINE Salt"]),
            item("ins:330", ingStandardName="citric acid"),
        ]
    )
    worker = Worker(queue, provider)
    assert await worker.run_once()
    first = await client.poll(request)
    repeat = await client.submit(
        "Marine SALT, CITRIC ACID", product="LEMON soda 250 ML"
    )
    assert first.prd_id == repeat.prd_id and repeat.job_id is None
    assert first.ingredients_table_id_list == repeat.ingredients_table_id_list
    for result in (first, repeat):
        assert result.prd_name == "Lemon Soda 250 ml"
        assert [i.ing_standard_name for i in result.ingredients] == [
            "Sea Salt",
            "Citric Acid (330)",
        ]
    assert await pool.fetchval("SELECT prd_name FROM products") == first.prd_name
    assert await pool.fetchval(
        "SELECT array_agg(ing_standard_name ORDER BY ing_id) FROM ingredients"
    ) == ["Sea Salt", "Citric Acid (330)"]
    assert await pool.fetchval(
        "SELECT bool_and(alias_name = lower(alias_name)) FROM ingredient_alias"
    )
    assert not await worker.run_once()
    assert len(provider.calls) == 1

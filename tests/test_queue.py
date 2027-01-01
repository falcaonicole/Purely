"""Phase 4 through HTTP and PostgreSQL. Simulate worker writes with SQL."""

import asyncio
import json
from uuid import uuid4

import asyncpg
import httpx
import pytest
import pytest_asyncio

from app.api.submission import parse_submission
from app.config import Settings, WorkerSettings
from app.db.analysis import PostgresAnalysis
from app.db.clients import PostgresClients
from app.db.worker import WorkerQueue
from app.main import create_app

pytestmark = pytest.mark.asyncio
PATH = "/v1/analyse"
LABEL = {
    "productName": "Sample Grain Flour 200 g",
    "Ingredients": "Oats, Salt",
    "Seller": "Sample Shop",
    "Country of Origin": "India",
    "Unit": "200 g",
    "Sodium Per 100 g": "8 mg",
    "price": 12.5,
    "unmapped": "private metadata",
}


@pytest_asyncio.fixture
async def api(pool):
    settings = Settings(prompt_version="test")
    app = create_app(
        settings,
        clients=PostgresClients(pool),
        analysis=PostgresAnalysis(pool, settings),
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as session,
    ):
        yield session


async def register(api):
    response = await api.post("/v1/clients")
    assert response.status_code == 201
    return {"Authorization": "Bearer " + response.json()["token"]}


async def submit(api, auth, label=LABEL, status=202):
    response = await api.post(PATH, headers=auth, json=label)
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    assert "private metadata" not in response.text
    return response.json()


async def poll(api, auth, job, status=202):
    response = await api.get(
        f"{PATH}/{job['jobId']}", params={"requestId": job["requestId"]}, headers=auth
    )
    assert response.status_code == status, response.text
    if status == 404:
        assert response.json()["code"] == "JOB_NOT_FOUND"
    return response.json()


@pytest.mark.parametrize(
    "timeouts",
    [
        {"database_lock_timeout_ms": 100},
        {"database_command_timeout_seconds": 0.25},
    ],
)
async def test_api_pool_timeout_rolls_back_and_recovers(pool, dsn, timeouts):
    """Exercise the production lifespan and timeout on the disposable schema."""
    schema = await pool.fetchval("SELECT current_schema()")
    url = dsn + ("&" if "?" in dsn else "?") + f"search_path={schema}"
    app = create_app(Settings(database_url=url, **timeouts))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        assert (
            await app.state.clients.pool.fetchval("SELECT current_schema()") == schema
        )
        auth = await register(client)
        first = await submit(client, auth)
        async with pool.acquire() as blocker, blocker.transaction():
            await blocker.fetch("SELECT prd_id FROM products FOR UPDATE")
            async with asyncio.timeout(3):
                response = await client.post(PATH, headers=auth, json=LABEL)
            assert response.status_code == 503
            assert response.json()["code"] == "SERVICE_UNAVAILABLE"
            assert "lock timeout" not in response.text.lower()
            assert await blocker.fetchval("SELECT count(*) FROM request_details") == 1
        retry = await submit(client, auth)
        assert (
            retry["jobId"] == first["jobId"]
            and retry["requestId"] != first["requestId"]
        )


async def wait_for_blocked_submission(worker):
    """Release the simulated worker only after the competing write is waiting."""
    async with asyncio.timeout(5):
        while not await worker.fetchval(
            """SELECT EXISTS (
                SELECT FROM pg_locks WHERE NOT granted
                AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
            )"""
        ):
            await asyncio.sleep(0.01)


async def finish(pool):
    await pool.execute("""
        UPDATE ingredients SET is_ing_analysed = true, last_analysis_date = now();
        INSERT INTO ingredient_analysis(ing_id,llm,last_analysis_date,ing_health_category)
            SELECT ing_id,'fake@test',last_analysis_date,'Fair' FROM ingredients;
        UPDATE products SET analysis_status='complete', last_analysis_date=now();
        UPDATE request_details SET request_status='completed',completed_at=now();
    """)


async def test_simultaneous_submissions_have_one_claimable_owner(api, pool):
    a, b = await register(api), await register(api)
    first, second = await asyncio.gather(submit(api, a), submit(api, b))
    assert set(first) == set(second) == {"requestId", "jobId", "status"}
    assert first["jobId"] == second["jobId"]
    assert first["requestId"] != second["requestId"]
    assert await pool.fetchval("SELECT count(*) FROM products") == 1
    assert await pool.fetchval("SELECT count(*) FROM request_details") == 2
    queue = WorkerQueue(pool, WorkerSettings(prompt_version="test"))
    job = await queue.claim()
    assert str(job.job_id) == first["jobId"]
    assert await queue.claim() is None
    third = await submit(api, a)
    assert third["status"] == "running" and third["jobId"] == first["jobId"]
    assert (await poll(api, b, second))["status"] == "running"
    assert (
        await pool.fetchval(
            "SELECT count(*) FROM request_details WHERE input_json->>'owner'='true'"
        )
        == 1
    )


async def test_shared_work_retains_private_submission_fields(api, pool):
    a, b = await register(api), await register(api)
    first = await submit(api, a)
    other = {
        **LABEL,
        "price": 28,
        "Sodium Per 100 g": "9 mg",
        "Dietary Preference": "Vegan",
        "token": "sensitive",
        "unknown": {"password": "sensitive"},
        "prdImage": "https://example.com/label.jpg?token=sensitive",
    }
    second = await submit(api, b, other)
    assert first["jobId"] == second["jobId"]
    await poll(api, b, first, 404)
    await poll(api, a, second, 404)
    await poll(api, b, {**second, "jobId": str(uuid4())}, 404)
    for table in ("request_details", "products"):
        data = await pool.fetchval(f"SELECT json_agg(t) FROM {table} t")
        assert "private metadata" not in data and "sensitive" not in data
    await finish(pool)
    await poll(api, b, first, 404)
    left, right = await poll(api, a, first, 200), await poll(api, b, second, 200)
    assert left["prdId"] == right["prdId"]
    assert left["prdFlags"] == [] and right["prdFlags"] == ["CLAIMS_VEGAN"]
    assert left["warnings"] == [] and right["warnings"] == ["NUTRITION_CHANGED"]
    assert right["nutrition"]["sodium"][0]["value"] == 9
    assert left["nutrition"]["sodium"][0]["value"] == 8
    assert left["price"] == 12.5 and right["price"] == 28
    cached = await submit(api, b, other, 200)
    assert cached["requestId"] != second["requestId"]
    assert cached == {**right, "jobId": None, "requestId": cached["requestId"]}
    assert (
        await pool.fetchval(
            "SELECT count(*) FROM request_details WHERE completed_at IS NOT NULL"
        )
        == 3
    )


@pytest.mark.parametrize(
    "reason,ingredients",
    [
        ("AMBIGUOUS_INGREDIENT", "Salt, Sugar"),
        ("INACTIVE_INGREDIENT", "Retired"),
        ("INGREDIENT_NAME_TOO_LONG", "麥" * 1000),
    ],
)
async def test_quarantine_cannot_publish_or_dispatch(api, pool, reason, ingredients):
    auth = await register(api)
    await pool.execute("""INSERT INTO ingredients (ing_standard_name,is_active)
       VALUES ('Sugar',true),('Beet sugar',true),('Retired',false);
       INSERT INTO ingredient_alias(ing_id,alias_name) SELECT ing_id,'Sugar' FROM ingredients WHERE yp_ingredient_key(ing_standard_name)='beet sugar'""")
    response = await submit(api, auth, {**LABEL, "Ingredients": ingredients}, 422)
    assert response["code"] == reason
    row = await pool.fetchrow("SELECT * FROM request_details")
    assert row["match_decision"] == "review" and row["request_status"] == "failed"
    assert row["prd_id"] is row["job_id"] is None
    assert row["error_code"] == reason and row["completed_at"]
    assert await pool.fetchval("SELECT count(*) FROM ingredients") == 3
    assert await pool.fetchval("SELECT count(*) FROM products") == 0
    assert await pool.fetchval("SELECT count(*) FROM ins_registry") == 0
    assert await WorkerQueue(pool, WorkerSettings()).claim() is None


async def test_same_sku_name_conflict_rolls_back_new_ingredients(api, pool):
    auth = await register(api)
    original = {**LABEL, "sku": "package-1", "brand": "Test"}
    await submit(api, auth, original)
    response = await submit(api, auth, {**original, "Ingredients": "Milk"}, 422)
    assert response["code"] == "PRODUCT_NAME_CONFLICT"
    assert await pool.fetchval("SELECT count(*) FROM products") == 1
    assert await pool.fetchval("SELECT count(*) FROM ingredients") == 2


@pytest.mark.parametrize(
    "stale",
    [
        "last_analysis_date=now()-interval '2 years'",
        "llm='model@v0'",
        "last_analysis_date=now()+interval '1 day'",
    ],
)
async def test_stale_data_remains_visible_and_only_due_items_sent(api, pool, stale):
    auth = await register(api)
    await submit(api, auth)
    await finish(pool)
    await pool.execute(
        f"UPDATE ingredient_analysis SET {stale} WHERE ing_id=(SELECT ing_id FROM ingredients WHERE yp_ingredient_key(ing_standard_name)='oats')"
    )
    # Version and timestamp changes alone do not invalidate an analysis.
    assert (await submit(api, auth, status=200))["status"] == "complete"
    await pool.execute(
        "UPDATE ingredients SET is_ing_analysed=false WHERE yp_ingredient_key(ing_standard_name)='oats'"
    )
    refresh = await submit(api, auth)
    assert "STALE_ANALYSIS" in refresh["previousResult"]["warnings"]
    assert await poll(api, auth, refresh) == refresh
    queue = WorkerQueue(pool, WorkerSettings(prompt_version="test"))
    assert list(await queue.reconcile(await queue.claim(), dispatch=True)) == [
        "name:oats"
    ]


async def test_failed_request_write_rolls_back_product_and_ingredients(pool):
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await PostgresAnalysis(pool, Settings()).submit(
            999, LABEL, parse_submission(LABEL)
        )
    for table in ("products", "ingredients", "request_details"):
        assert not await pool.fetchval(f"SELECT count(*) FROM {table}")


async def test_fresh_ingredients_complete_a_new_product_without_queueing(api, pool):
    auth = await register(api)
    first = await submit(api, auth)
    await finish(pool)
    original = await poll(api, auth, first, 200)
    second = await submit(
        api,
        auth,
        {
            **LABEL,
            "productName": "Sample Grain Flour 500 g",
            "Unit": "500 g",
            "Ingredients": "Salt, Oats, Salt",
        },
        200,
    )
    assert second["prdId"] != original["prdId"]
    assert second["jobId"] is None and second["status"] == "complete"
    assert second["ingredients_name_list"] == ["Salt", "Oats"]
    oats, salt = original["ingredients_table_id_list"]
    assert second["ingredients_table_id_list"] == [salt, oats]


async def test_repeated_ingredients_share_the_same_product_and_job(api, pool):
    auth = await register(api)
    first = await submit(api, auth, LABEL | {"Ingredients": "Oats, Oats, Salt"})
    second = await submit(api, auth)
    assert first["jobId"] == second["jobId"]
    await finish(pool)
    for job in (first, second):
        result = await poll(api, auth, job, 200)
        assert result["ingredients_name_list"] == ["Oats", "Salt"]
        assert len(result["ingredients"]) == 2


async def test_concurrent_products_share_sixty_ingredients_without_deadlock(api, pool):
    auth = await register(api)
    names = [f"Sample {i}" for i in range(60)]
    await asyncio.gather(
        *(
            submit(
                api,
                auth,
                {
                    **LABEL,
                    "productName": f"Sample {n}",
                    "Ingredients": ", ".join(order),
                },
            )
            for n, order in enumerate([names, names[::-1], names])
        )
    )
    assert await pool.fetchval("SELECT count(*) FROM ingredients") == 60
    assert await pool.fetchval("SELECT count(*) FROM products") == 3


async def test_join_rechecks_owner_after_concurrent_failure(api, pool):
    auth = await register(api)
    first = await submit(api, auth)
    async with pool.acquire() as worker, asyncio.TaskGroup() as tasks:
        async with worker.transaction():
            await worker.execute("UPDATE request_details SET request_status='failed'")
            response = tasks.create_task(submit(api, auth))
            await wait_for_blocked_submission(worker)
        retry = await response
    assert retry["jobId"] != first["jobId"]
    assert (
        await pool.fetchval(
            "SELECT count(*) FROM request_details WHERE request_status='pending'"
        )
        == 1
    )


async def test_precise_price_in_request_and_bounded_product_price(api, pool):
    auth = await register(api)
    response = await api.post(
        PATH,
        headers={**auth, "Content-Type": "application/json"},
        content='{"productName":"Cereal","Ingredients":"Salt","price":1.123456789123456789}',
    )
    assert response.status_code == 202
    row = await pool.fetchval("SELECT input_json FROM request_details")
    assert json.loads(row)["label"]["price"] == "1.123456789123456789"
    assert str(await pool.fetchval("SELECT price FROM products")) == "1.12"
    await finish(pool)
    assert (
        "PRICE_INVALID"
        in (
            await submit(
                api,
                auth,
                {"productName": "Cereal", "Ingredients": "Salt", "price": 10**20},
                200,
            )
        )["warnings"]
    )


@pytest.mark.parametrize("sku", [None, "original", "large-pack"])
async def test_same_name_shares_product_and_analysis_across_sizes(api, pool, sku):
    auth = await register(api)
    small = LABEL | {"productName": "Grain Flour", "sku": "original"}
    large = small | {"productName": "GRAIN  FLOUR", "Unit": "400 g", "sku": sku}
    first = await submit(api, auth, small)
    second = await submit(api, auth, large)
    assert first["jobId"] == second["jobId"]
    await finish(pool)
    original = await poll(api, auth, first, 200)
    changed = await poll(api, auth, second, 200)
    cached = await submit(api, auth, large | {"Unit": "1 kg"}, 200)
    assert original["prdId"] == changed["prdId"] == cached["prdId"]
    assert [r["size"] for r in (original, changed, cached)] == [
        "200 g",
        "400 g",
        "1 kg",
    ]
    assert cached["jobId"] is None
    assert await pool.fetchval("SELECT array_agg(prd_size) FROM products") == ["200 g"]


@pytest.mark.parametrize(
    "change",
    [
        {"brand": "Other"},
        {"Ingredients": "Salt, Oats"},
        {"Ingredients": "Milk"},
    ],
)
async def test_same_title_conflicts_record_review_and_rollback(api, pool, change):
    auth = await register(api)
    original = await submit(api, auth, LABEL | {"brand": "Test"})
    conflict = await submit(
        api,
        auth,
        LABEL
        | {"brand": "Test", "productName": LABEL["productName"].upper(), "sku": "new"}
        | change,
        422,
    )
    assert conflict["code"] == "PRODUCT_NAME_CONFLICT"
    assert await pool.fetchval("SELECT count(*) FROM products") == 1
    assert await pool.fetchval("SELECT count(*) FROM ingredients") == 2
    review = await pool.fetchrow(
        "SELECT * FROM request_details WHERE match_decision='review'"
    )
    assert review["job_id"] is None and review["error_code"] == conflict["code"]
    assert (await submit(api, auth, LABEL | {"brand": "Test"}))["jobId"] == original[
        "jobId"
    ]


async def test_parallel_different_recipes_one_name_one_owner(api, pool):
    auth = await register(api)

    async def writer(ingredient):
        return await api.post(
            PATH,
            headers=auth,
            json=LABEL | {"Ingredients": ingredient, "sku": ingredient},
        )

    responses = await asyncio.gather(writer("Milk"), writer("Sugar"))
    assert sorted(r.status_code for r in responses) == [202, 422]
    assert (
        next(r.json()["code"] for r in responses if r.status_code == 422)
        == "PRODUCT_NAME_CONFLICT"
    )
    for table in ["products", "ingredients", "ingredient_alias"]:
        assert await pool.fetchval(f"SELECT count(*) FROM {table}") == 1
    assert (
        await pool.fetchval(
            "SELECT count(*) FROM request_details WHERE job_id IS NOT NULL"
        )
        == 1
    )

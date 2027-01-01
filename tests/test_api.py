import hashlib
from uuid import uuid4

import asyncpg
import httpx
import pytest
import pytest_asyncio

from app.config import Settings
from app.db.clients import PostgresClients
from app.main import create_app

pytestmark = pytest.mark.asyncio
VALID = {"productName": "Cereal", "Ingredients": "Oats"}


class MemoryClients:
    def __init__(self):
        self.rows = {}

    async def register(self, digest):
        self.rows[digest] = len(self.rows) + 1

    async def identify(self, digest):
        return self.rows.get(digest)


@pytest.fixture
def clients():
    return MemoryClients()


@pytest_asyncio.fixture
async def client(clients):
    app = create_app(Settings(registrations_per_minute=2), clients=clients)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as session,
    ):
        yield session


def problem(response, status, code):
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"].startswith("application/problem+json")
    data = response.json()
    assert (data["status"], data["code"]) == (status, code)
    assert data["requestId"] == response.headers["x-request-id"]
    assert data["instance"].startswith("/v1/")
    assert data["errors"] == []
    if status == 422:
        assert data["title"] == "Unprocessable Content"


async def test_registration(client, clients, caplog):
    first = await client.post("/v1/clients")
    second = await client.post("/v1/clients")
    assert first.status_code == second.status_code == 201
    assert set(first.json()) == {"token"}
    token = first.json()["token"]
    assert token and token != second.json()["token"]
    assert token not in caplog.text
    assert hashlib.sha256(token.encode()).digest() in clients.rows
    problem(await client.post("/v1/clients"), 429, "RATE_LIMITED")
    assert len(clients.rows) == 2


async def test_postgres_registration(pool):
    app = create_app(Settings(), clients=PostgresClients(pool))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as session,
    ):
        registered = await session.post("/v1/clients")
        assert registered.status_code == 201
        token = registered.json()["token"]
        digest = hashlib.sha256(token.encode()).hexdigest()
        row = await pool.fetchrow(
            "SELECT * FROM web_clients WHERE token_hash = $1", digest
        )
        assert row and token not in str(dict(row))
        session.headers["Authorization"] = f"Bearer {token}"
        problem(await session.post("/v1/analyse", json={}), 422, "VALIDATION_FAILED")
        assert await pool.fetchval("SELECT last_used_at FROM web_clients")
        await pool.execute("UPDATE web_clients SET revoked_at=now()")
        problem(await session.post("/v1/analyse", json=VALID), 401, "UNAUTHORIZED")
        await pool.execute("""UPDATE web_clients SET revoked_at=NULL,
                              created_at=now()-interval '1 day', expires_at=now()-interval '1 hour'""")
        problem(await session.post("/v1/analyse", json=VALID), 401, "UNAUTHORIZED")
        session.headers["Authorization"] = f"Bearer {token}x"
        problem(await session.post("/v1/analyse", json=VALID), 401, "UNAUTHORIZED")


@pytest.mark.parametrize("auth", ["", "Bearer invalid", "Basic foo", "Bearer "])
async def test_auth_precedes_lookup_and_validation(client, auth):
    headers = {"Authorization": auth} if auth else {}
    post = await client.post("/v1/analyse", headers=headers, json=VALID)
    poll = await client.get(
        f"/v1/analyse/{uuid4()}?requestId={uuid4()}", headers=headers
    )
    for response in (post, poll):
        problem(response, 401, "UNAUTHORIZED")
        assert response.headers["www-authenticate"] == "Bearer"


async def test_submission_boundary(client):
    token = (await client.post("/v1/clients")).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    path = "/v1/analyse"
    problem(await client.post(path, content="oops"), 415, "UNSUPPORTED_MEDIA_TYPE")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    problem(
        await client.post(path, content="{}", headers=headers), 422, "VALIDATION_FAILED"
    )
    problem(
        await client.post(path, content="{", headers=headers), 422, "VALIDATION_FAILED"
    )
    problem(await client.post(path, json=["bad"]), 422, "VALIDATION_FAILED")
    problem(await client.post(path, json={"x": "x" * 33000}), 413, "BODY_TOO_LARGE")
    for value in ["NA", "-", "  See pack ", None]:
        result = await client.post(path, json={**VALID, "Ingredients": value})
        problem(result, 422, "INGREDIENTS_MISSING")
    for payload in [
        dict(VALID, productName=" x "),
        dict(VALID, Ingredients="x" * 3001),
    ]:
        problem(await client.post(path, json=payload), 422, "VALIDATION_FAILED")
    problem(await client.get(f"{path}/{uuid4()}"), 422, "VALIDATION_FAILED")
    problem(
        await client.get(f"{path}/{uuid4()}?requestId={uuid4()}"), 404, "JOB_NOT_FOUND"
    )
    problem(await client.post(path, json=VALID), 503, "SERVICE_UNAVAILABLE")
    assert token not in result.text


@pytest.mark.parametrize(
    "failure,status,code",
    [
        (ConnectionError, 503, "SERVICE_UNAVAILABLE"),
        (asyncpg.CannotConnectNowError, 503, "SERVICE_UNAVAILABLE"),
        (asyncpg.TooManyConnectionsError, 503, "SERVICE_UNAVAILABLE"),
        (asyncpg.LockNotAvailableError, 503, "SERVICE_UNAVAILABLE"),
        (asyncpg.QueryCanceledError, 503, "SERVICE_UNAVAILABLE"),
        (TimeoutError, 503, "SERVICE_UNAVAILABLE"),
        (asyncpg.DeadlockDetectedError, 503, "SERVICE_UNAVAILABLE"),
        (asyncpg.SerializationError, 503, "SERVICE_UNAVAILABLE"),
        (RuntimeError, 500, "INTERNAL_ERROR"),
    ],
)
async def test_private_failure_details(
    client, clients, monkeypatch, caplog, failure, status, code
):
    async def unavailable(digest):
        raise failure("private backend details")

    monkeypatch.setattr(clients, "identify", unavailable)
    response = await client.post(
        "/v1/analyse", json=VALID, headers={"Authorization": "Bearer sample"}
    )
    problem(response, status, code)
    assert "private backend details" not in response.text + caplog.text


async def test_submission_rate_limit_is_per_installation(client):
    a = (await client.post("/v1/clients")).json()["token"]
    b = (await client.post("/v1/clients")).json()["token"]
    for _ in range(30):
        response = await client.post(
            "/v1/analyse", headers={"Authorization": f"Bearer {a}"}, json={}
        )
        assert response.status_code == 422
    problem(
        await client.post(
            "/v1/analyse", headers={"Authorization": f"Bearer {a}"}, json={}
        ),
        429,
        "RATE_LIMITED",
    )
    problem(
        await client.post(
            "/v1/analyse", headers={"Authorization": f"Bearer {b}"}, json={}
        ),
        422,
        "VALIDATION_FAILED",
    )


async def test_parsing_errors_are_private_and_count_only_distinct_keys(client, caplog):
    token = (await client.post("/v1/clients")).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    path = "/v1/analyse"

    async def submit(label):
        return await client.post(path, json={**VALID, "Ingredients": label})

    sixty = ", ".join(f"Ingredient {i}" for i in range(60))
    problem(await submit(sixty + ", INGREDIENT 0"), 503, "SERVICE_UNAVAILABLE")
    problem(await submit(sixty + ", Extra"), 422, "VALIDATION_FAILED")
    for label in ["Private label [milk", "May contain private label", ";;;"]:
        response = await submit(label)
        problem(response, 422, "INGREDIENTS_UNPARSEABLE")
        assert response.headers["x-request-id"] in caplog.text
        assert label not in response.text + caplog.text
    assert token not in caplog.text


async def test_unpaired_unicode_is_rejected_before_serialization(client):
    token = (await client.post("/v1/clients")).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    for escaped, status, code in [
        (r"\ud800", 422, "VALIDATION_FAILED"),
        (r"\ud83c\udf3e", 503, "SERVICE_UNAVAILABLE"),
    ]:
        body = '{"productName":"Cereal","Ingredients":"Oats' + escaped + '"}'
        response = await client.post(
            "/v1/analyse", content=body, headers={"Content-Type": "application/json"}
        )
        problem(response, status, code)


async def test_ambiguous_headers_and_poll_parameters_are_rejected(client):
    token = (await client.post("/v1/clients")).json()["token"]
    auth = ("Authorization", f"Bearer {token}")
    path = "/v1/analyse"
    for headers in ([auth, auth], [auth, ("Authorization", "Bearer other")]):
        problem(
            await client.post(path, headers=headers, json=VALID), 401, "UNAUTHORIZED"
        )
    headers = [
        auth,
        ("Content-Type", "application/json"),
        ("Content-Type", "text/plain"),
    ]
    problem(
        await client.post(path, headers=headers, json=VALID),
        415,
        "UNSUPPORTED_MEDIA_TYPE",
    )
    poll = f"{path}/{uuid4()}?requestId={uuid4()}&requestId={uuid4()}"
    problem(await client.get(poll, headers=[auth]), 422, "VALIDATION_FAILED")


async def test_malformed_bearer_skips_database(client, clients, monkeypatch):
    async def unexpected(digest):
        pytest.fail("Malformed authorization reached the client repository")

    monkeypatch.setattr(clients, "identify", unexpected)
    for credential in ["Bearer contains spaces", "Bearer a,b", "Bearer " + "x" * 129]:
        response = await client.get(
            "/v1/analyse/invalid", headers={"Authorization": credential}
        )
        problem(response, 401, "UNAUTHORIZED")


async def test_poll_limits_are_independent_of_submission_and_installation(clients):
    app = create_app(
        Settings(polls_per_minute=1, submissions_per_minute=1), clients=clients
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as session,
    ):
        a, b = [(await session.post("/v1/clients")).json()["token"] for _ in range(2)]
        path = f"/v1/analyse/{uuid4()}?requestId={uuid4()}"
        session.headers["Authorization"] = f"Bearer {a}"
        problem(await session.get(path), 404, "JOB_NOT_FOUND")
        limited = await session.get(path)
        problem(limited, 429, "RATE_LIMITED")
        assert 1 <= int(limited.headers["retry-after"]) <= 60
        problem(
            await session.post("/v1/analyse", json=VALID), 503, "SERVICE_UNAVAILABLE"
        )
        session.headers["Authorization"] = f"Bearer {b}"
        problem(await session.get("/v1/analyse/invalid"), 422, "VALIDATION_FAILED")
        problem(await session.get(path), 429, "RATE_LIMITED")


async def test_streamed_body_limit_and_invalid_json_values(client):
    token = (await client.post("/v1/clients")).json()["token"]
    client.headers.update(
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    )
    path = "/v1/analyse"

    async def chunks():
        yield b" " * 32768
        yield b"x"

    problem(await client.post(path, content=chunks()), 413, "BODY_TOO_LARGE")
    for extra in [
        r'{"unknown":"\ud800"}',
        r'{"\u0000":1}',
        r'"\u0000"',
        "1e400",
        "1e-16384",
        "-Infinity",
        "NaN",
    ]:
        payload = (
            '{"productName":"Cereal","Ingredients":"Oats","metadata":' + extra + "}"
        )
        problem(await client.post(path, content=payload), 422, "VALIDATION_FAILED")
    duplicate = '{"productName":"Cereal","Ingredients":"Oats","Ingredients":"Milk"}'
    problem(await client.post(path, content=duplicate), 422, "VALIDATION_FAILED")


async def test_http_error_preserves_allow_header_and_private_cache_policy(client):
    response = await client.get("/v1/clients")
    problem(response, 405, "HTTP_ERROR")
    assert response.headers["allow"] == "POST"
    assert response.headers["cache-control"] == "no-store"

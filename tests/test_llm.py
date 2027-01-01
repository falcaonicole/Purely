import asyncio
import json

import httpx
import httpx2
import pytest
from pydantic import BaseModel, ValidationError

from app.api.submission import parse_submission
from app.config import LLMSettings
from app.llm.base import ProviderError
from app.llm.factory import build_provider


class Batch(BaseModel):
    items: list[str]


INGREDIENTS = parse_submission(
    {
        "productName": "Private label",
        "Seller": "Sample Shop",
        "Ingredients": "Filling (Salt, Emulsifier (E322))",
    }
).parsed_ingredients


@pytest.fixture(params=["google_genai", "openai"])
def settings(request, monkeypatch):
    monkeypatch.setenv("PURELY_LLM_PROVIDER", request.param)
    monkeypatch.setenv("PURELY_LLM_MODEL", "test-model")
    monkeypatch.setenv("GOOGLE_API_KEY", "test-google")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "false")
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "false")
    return LLMSettings()


@pytest.fixture
def transport(monkeypatch):
    """Intercept the SDKs below LangChain, including any automatic retries."""

    def install(status, body, *, headers=None):
        calls = []

        async def send(client, request, **kwargs):
            calls.append(json.loads(request.content))
            response = (
                httpx.Response
                if isinstance(request, httpx.Request)
                else httpx2.Response
            )
            return response(status, json=body, headers=headers, request=request)

        for lib in (httpx, httpx2):
            monkeypatch.setattr(lib.AsyncClient, "send", send)
        return calls

    return install


def completion(provider, content, truncated=False):
    if provider == "google_genai":
        return {
            "candidates": [
                {
                    "content": {"role": "model", "parts": [{"text": content}]},
                    "finishReason": "MAX_TOKENS" if truncated else "STOP",
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 7,
                "candidatesTokenCount": 3,
                "totalTokenCount": 10,
            },
        }
    return {
        "id": "test",
        "model": "test-model",
        "created": 1,
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "length" if truncated else "stop",
            }
        ],
        "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
    }


@pytest.mark.asyncio
async def test_switch_provider_and_limit_data(settings, transport):
    calls = transport(200, completion(settings.provider, '{"items":["salt"]}'))
    provider = build_provider(settings, Batch)
    result = await provider.analyse("Only classify ingredients.", INGREDIENTS)
    assert result.parsed == Batch(items=["salt"])
    assert (result.input_tokens, result.output_tokens) == (7, 3)
    assert result.stop_reason.lower() == "stop"
    assert result.model == settings.model
    [body] = calls
    if settings.provider == "google_genai":
        message = body["contents"][0]["parts"][0]["text"]
        assert body["generationConfig"]["responseMimeType"] == "application/json"
    else:
        message = body["messages"][-1]["content"]
        assert body["response_format"]["type"] == "json_schema"
    assert json.loads(message) == [
        {"input_key": "name:salt", "name": "Salt"},
        {"input_key": "ins:322", "name": "E322"},
    ]
    assert "Private label" not in str(body) and "Sample Shop" not in str(body)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["rate_limit", "invalid_output", "truncation"])
async def test_no_implicit_retries_or_private_errors(settings, transport, kind):
    if kind == "rate_limit":
        calls = transport(
            429,
            {
                "error": {
                    "message": "private",
                    "code": 429,
                    "status": "RESOURCE_EXHAUSTED",
                }
            },
        )
    else:
        calls = transport(
            200,
            completion(settings.provider, '{"items":"private"}', kind == "truncation"),
        )
    with pytest.raises(ProviderError) as exc:
        await build_provider(settings, Batch).analyse("Classify", INGREDIENTS)
    assert len(calls) == 1
    assert exc.value.kind == kind
    assert "private" not in str(exc.value)


@pytest.mark.asyncio
async def test_service_unavailable_is_identified_without_hidden_retries(
    settings,
    transport,
):
    calls = transport(
        503,
        {"error": {"code": 503, "status": "UNAVAILABLE", "message": "private"}},
    )
    with pytest.raises(ProviderError) as exc:
        await build_provider(settings, Batch).analyse("Classify", INGREDIENTS)
    assert len(calls) == 1
    assert exc.value.kind == "service_unavailable"
    assert exc.value.http_status == 503
    assert "private" not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, kind, header, delay",
    [
        (400, "request_rejected", "90", 0),
        (401, "request_rejected", "90", 0),
        (403, "request_rejected", "90", 0),
        (404, "request_rejected", "90", 0),
        (429, "rate_limit", "87", 87),
        (429, "rate_limit", "00000000000123", 123),
        (429, "rate_limit", "9999999999999", 86400),
        (503, "service_unavailable", "72", 72),
        (504, "timeout", "bad-date", 0),
        (500, "provider_error", "Sun, 06 Nov 1994 08:49:37 GMT", 0),
    ],
)
async def test_http_failure_metadata(settings, transport, status, kind, header, delay):
    calls = transport(
        status,
        {"error": {"code": status, "message": "private", "status": "UNKNOWN"}},
        headers={"Retry-After": header},
    )
    with pytest.raises(ProviderError) as error:
        await build_provider(settings, Batch).analyse("Classify", INGREDIENTS)
    assert len(calls) == 1
    failure = error.value
    assert (failure.kind, failure.http_status) == (kind, status)
    assert failure.retry_after_seconds == delay
    assert failure.diagnostic == f"provider_failure={kind} http_status={status}"


@pytest.mark.asyncio
async def test_timeout(settings, monkeypatch):
    async def slow(*args, **kwargs):
        await asyncio.sleep(5)

    for lib in (httpx, httpx2):
        monkeypatch.setattr(lib.AsyncClient, "send", slow)
    settings.timeout_seconds = 0.05
    with pytest.raises(ProviderError, match="timeout"):
        await build_provider(settings, Batch).analyse("Classify", INGREDIENTS)


def test_no_implicit_provider_fallback():
    with pytest.raises(ValidationError):
        LLMSettings(provider="unknown", model="test")
    with pytest.raises(ValidationError):
        LLMSettings(model=" ")


def test_prompt_categories_match_the_worker_schema():
    from app.llm.schemas import AnalysisBatch, IngredientAnalysis
    from app.worker.graph import PROMPT

    schema = IngredientAnalysis.model_json_schema()
    properties = schema["properties"]
    product = AnalysisBatch.model_json_schema()["properties"]["prdProcessingCategory"]
    for field, choices in (
        ("prdProcessingCategory", product["anyOf"][0]["enum"]),
        ("analysisStatus", properties["analysisStatus"]["enum"]),
        ("ingHealthCategory", schema["$defs"]["Category"]["enum"]),
        ("processingCategory", properties["processingCategory"]["anyOf"][0]["enum"]),
    ):
        line = next(line for line in PROMPT.splitlines() if line.startswith(field))
        assert [json.loads(value) for value in line.split(": ", 1)[1].split("|")] == (
            choices + [None]
            if field in {"processingCategory", "prdProcessingCategory"}
            else choices
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        '{"items":["salt"',
        '{"items":["salt"]}suffix',
        '{"items":["oats"],"items":["salt"]}',
        r'{"items":["\u0000"]}',
    ],
)
async def test_reject_malformed_model_json(settings, transport, content):
    calls = transport(200, completion(settings.provider, content))
    with pytest.raises(ProviderError, match="invalid_output"):
        await build_provider(settings, Batch).analyse("Classify", INGREDIENTS)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_transport_timeout_is_classified_without_retry(settings, monkeypatch):
    attempts = 0

    async def fail(client, request, **kwargs):
        nonlocal attempts
        attempts += 1
        lib = httpx if isinstance(request, httpx.Request) else httpx2
        raise lib.ReadTimeout("private", request=request)

    for lib in (httpx, httpx2):
        monkeypatch.setattr(lib.AsyncClient, "send", fail)
    with pytest.raises(ProviderError, match="timeout"):
        await build_provider(settings, Batch).analyse("Classify", INGREDIENTS)
    assert attempts == 1


@pytest.mark.asyncio
async def test_worker_contract_sends_all_ingredients_in_one_http_request(
    settings, transport
):
    from app.llm.schemas import AnalysisBatch
    from app.worker.graph import PROMPT

    items = parse_submission(
        {
            "productName": "Private product",
            "Seller": "Private seller",
            "Ingredients": ", ".join(f"Grain {n}" for n in range(60)),
        }
    ).parsed_ingredients
    assert len(items) == 60
    content = json.dumps(
        {
            "prdProcessingCategory": "NOVA 3 - Processed Foods",
            "items": [
                {
                    "input_key": item.key,
                    "analysisStatus": "insufficient_evidence",
                    "ingStandardName": None,
                    "ingCanonicalNameList": [],
                    "ingType": None,
                    "ingUsage": None,
                    "ingHealthCategory": "Insufficient Evidence",
                    "ingRisks": None,
                    "diseaseLinkedToIng": None,
                    "studyLinks": [],
                    "processingCategory": None,
                }
                for item in items
            ],
        }
    )
    calls = transport(200, completion(settings.provider, content))
    result = await build_provider(settings, AnalysisBatch).analyse(PROMPT, items)
    [body] = calls
    message = (
        body["contents"][0]["parts"][0]["text"]
        if settings.provider == "google_genai"
        else body["messages"][-1]["content"]
    )
    assert json.loads(message) == [{"input_key": i.key, "name": i.name} for i in items]
    assert "Private" not in str(body)
    assert [r.input_key for r in result.parsed.items] == [i.key for i in items]
    if settings.provider == "openai":
        response_format = body["response_format"]["json_schema"]
        assert response_format["strict"] is True
        schema = response_format["schema"]
    else:
        schema = body["generationConfig"]["responseJsonSchema"]
    assert result.parsed.prd_processing_category == "NOVA 3 - Processed Foods"
    assert set(schema["required"]) == {"items", "prdProcessingCategory"}
    assert schema["additionalProperties"] is False
    item = schema["$defs"]["IngredientAnalysis"]
    assert item["additionalProperties"] is False
    assert set(item["required"]) == set(json.loads(content)["items"][0])


@pytest.mark.asyncio
async def test_cached_ingredients_only_provide_product_context(settings, transport):
    from app.llm.schemas import AnalysisBatch
    from app.worker.graph import PROMPT

    content = (
        '{"prdProcessingCategory":"NOVA 4 - Ultra-Processed Foods (UPFs)","items":[]}'
    )
    calls = transport(200, completion(settings.provider, content))
    result = await build_provider(settings, AnalysisBatch).analyse(
        PROMPT, INGREDIENTS[1:], product_ingredients=INGREDIENTS
    )
    [body] = calls
    message = (
        body["contents"][0]["parts"][0]["text"]
        if settings.provider == "google_genai"
        else body["messages"][-1]["content"]
    )
    assert json.loads(message) == [
        {"name": "Salt"},
        {"input_key": "ins:322", "name": "E322"},
    ]
    assert "Private label" not in str(body) and "Sample Shop" not in str(body)
    assert (
        result.parsed.prd_processing_category == "NOVA 4 - Ultra-Processed Foods (UPFs)"
    )

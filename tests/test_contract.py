"""Check the public response models and OpenAPI against the design examples."""

import json
import re
from pathlib import Path
from uuid import UUID

from app.api.errors import ProblemDetails
from app.api.submission import parse_submission
from app.domain.analysis import Accepted, AnalysisResult
from app.main import analysis_response, create_app

SPEC = (Path(__file__).parents[1] / "docs/spec.md").read_text(encoding="utf-8")


def example(heading):
    block = SPEC.split(heading, 1)[1].split("```json", 1)[1].split("```", 1)[0]
    return json.loads(block)


def columns(table):
    section = SPEC.split(f"### `{table}`\n", 1)[1].split("\n### ", 1)[0]
    return set(re.findall(r"^\| `(\w+)` \|", section, re.MULTILINE))


def test_documented_result_matches_schema_and_submission():
    label = parse_submission(example("**Submission**"))
    result = example("**Finished**")
    public_product = columns("product")
    assert set(result) == public_product | {
        "requestId",
        "jobId",
        "status",
        "reason",
        "warnings",
        "disclaimer",
        "ingredients",
    }
    assert result["prdName"] == label.name
    assert result["seller"] == label.seller
    assert result["country"] == label.country
    assert result["size"] == label.size
    assert result["nutrition"] == label.model_dump(mode="json")["measurements"]
    assert result["warnings"] == label.warnings
    assert result["prdHealthScore"] is None
    assert result["isPrdAnalysed"] is False
    assert result["ingredients_name_list"] == [i.name for i in label.parsed_ingredients]
    assert result["ingredients_table_id_list"] == [
        i["ingId"] for i in result["ingredients"]
    ]
    for ingredient, parsed in zip(
        result["ingredients"], label.parsed_ingredients, strict=True
    ):
        assert set(ingredient) == columns("ingredients") | {"labelText", "source"}
        assert ingredient["labelText"] == parsed.label_text
        assert ingredient["source"] == "ai_estimate"
        assert ingredient["analysisStatus"] == "insufficient_evidence"
        assert ingredient["ingHealthScore"] is None


def test_documented_poll_and_cached_partial_identifiers():
    accepted = example("**Accepted**")
    finished = example("**Finished**")
    assert set(accepted) == {"jobId", "requestId", "status"}
    assert accepted["status"] == "queued"
    job, request = UUID(accepted["jobId"]), UUID(accepted["requestId"])
    assert job != request
    assert f"GET /v1/analyse/{job}?requestId={request}" in SPEC
    assert UUID(finished["jobId"]) == job
    assert UUID(finished["requestId"]) == request
    changes = example("**Cached partial**")
    assert set(changes) == {"jobId", "requestId"}
    cached = finished | changes
    assert UUID(cached["requestId"]) != request
    assert cached["jobId"] is None
    assert cached["status"] == "partial" and cached["reason"]


def test_example_responses_round_trip_through_http_serializer():
    finished = example("**Finished**")
    for model, status, payload in (
        (Accepted, 202, example("**Accepted**")),
        (AnalysisResult, 200, finished),
        (AnalysisResult, 200, finished | example("**Cached partial**")),
    ):
        response = analysis_response(model.model_validate(payload))
        assert response.status_code == status
        assert json.loads(response.body) == payload


def test_openapi_matches_current_handlers_and_problem_example():
    spec = create_app().openapi()
    paths = spec["paths"]
    submit = paths["/v1/analyse"]["post"]
    poll = paths["/v1/analyse/{jobId}"]["get"]
    assert submit["security"] == poll["security"] == [{"InstallationToken": []}]
    assert "security" not in paths["/v1/clients"]["post"]
    assert "201" in paths["/v1/clients"]["post"]["responses"]
    request = submit["requestBody"]["content"]["application/json"]
    assert parse_submission(request["example"]).parsed_ingredients
    error = example("## Error format")
    assert set(error) == set(ProblemDetails.model_fields)
    for operation in (submit, poll):
        for status, name in (("200", "AnalysisResult"), ("202", "Accepted")):
            content = operation["responses"][status]["content"]
            assert (
                content["application/json"]["schema"]["$ref"]
                == f"#/components/schemas/{name}"
            )
        for status in ("401", "422", "429", "503"):
            content = operation["responses"][status]["content"]
            assert set(content) == {"application/problem+json"}
            assert set(
                content["application/problem+json"]["schema"]["required"]
            ) == set(error)

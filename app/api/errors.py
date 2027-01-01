from collections.abc import Mapping
from http import HTTPStatus

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

PROBLEM_MEDIA_TYPE = "application/problem+json"


class ProblemDetails(BaseModel):
    type: str
    title: str
    status: int
    detail: str
    instance: str
    code: str
    requestId: str
    errors: list[dict[str, str]]


class Problem(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        detail: str,
        *,
        headers: Mapping[str, str] | None = None,
    ):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail
        self.headers = headers or {}


def _title(status: int) -> str:
    return "Unprocessable Content" if status == 422 else HTTPStatus(status).phrase


def problem_responses(*statuses: int) -> dict[int | str, dict[str, object]]:
    """Describe the same error format used by the exception handlers in OpenAPI."""
    schema = ProblemDetails.model_json_schema()
    return {
        status: {
            "description": _title(status),
            "content": {PROBLEM_MEDIA_TYPE: {"schema": schema}},
        }
        for status in statuses
    }


def problem_response(request: Request, exc: Problem) -> JSONResponse:
    headers = dict(exc.headers)
    if exc.status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    body = ProblemDetails(
        type="about:blank",
        title=_title(exc.status),
        status=exc.status,
        detail=exc.detail,
        instance=request.url.path,
        code=exc.code,
        requestId=request.state.trace_id,
        errors=[],
    )
    return JSONResponse(
        body.model_dump(),
        status_code=exc.status,
        media_type=PROBLEM_MEDIA_TYPE,
        headers=headers,
    )

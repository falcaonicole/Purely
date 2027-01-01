import logging
import secrets
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID, uuid4

import asyncpg
import simplejson
from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field
from pydantic_core import to_jsonable_python
from starlette.exceptions import HTTPException

from app.api.access import Caller, MinuteLimit, digest
from app.api.body import read_body
from app.api.errors import Problem, problem_response, problem_responses
from app.api.submission import LABEL_BODY, parse_submission
from app.config.settings import Settings
from app.config.settings import settings as default_settings
from app.db import create_pool
from app.db.analysis import PostgresAnalysis
from app.db.clients import Clients, PostgresClients
from app.db.ingredients import ReviewRequired
from app.domain.analysis import Accepted, AnalysisResult

logger = logging.getLogger(__name__)


class Registration(BaseModel):
    token: str = Field(repr=False)


def analysis_response(result: Accepted | AnalysisResult) -> Response:
    # Keep Decimal prices as exact JSON numbers, including in previousResult.
    return Response(
        simplejson.dumps(
            result.model_dump(),
            default=to_jsonable_python,
            use_decimal=True,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ),
        media_type="application/json",
        status_code=202 if isinstance(result, Accepted) else 200,
    )


def create_app(
    settings: Settings | None = None,
    *,
    clients: Clients | None = None,
    analysis: PostgresAnalysis | None = None,
) -> FastAPI:
    config = settings or default_settings
    poll_limit = MinuteLimit(config.polls_per_minute)
    registration_limit = MinuteLimit(config.registrations_per_minute)
    submission_limit = MinuteLimit(config.submissions_per_minute)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if clients is not None:
            app.state.clients = clients
            app.state.analysis = analysis
            yield
            return
        async with create_pool(config, max_size=5) as pool:
            app.state.clients = PostgresClients(pool)
            app.state.analysis = analysis or PostgresAnalysis(pool, config)
            yield

    app = FastAPI(title=config.app_name, debug=config.debug, lifespan=lifespan)
    app.state.settings = config

    @app.exception_handler(Problem)
    async def handle_problem(request: Request, exc: Problem) -> Response:
        return problem_response(request, exc)

    @app.exception_handler(RequestValidationError)
    async def invalid_parameters(request: Request, exc: RequestValidationError):
        return problem_response(
            request, Problem(422, "VALIDATION_FAILED", "Invalid request parameters.")
        )

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        return problem_response(
            request,
            Problem(
                exc.status_code, "HTTP_ERROR", "Request rejected.", headers=exc.headers
            ),
        )

    @app.middleware("http")
    async def trace(request: Request, call_next):
        request.state.trace_id = str(uuid4())
        try:
            response = await call_next(request)
        except (
            asyncpg.PostgresConnectionError,
            asyncpg.CannotConnectNowError,
            asyncpg.TooManyConnectionsError,
            asyncpg.LockNotAvailableError,
            asyncpg.QueryCanceledError,
            asyncpg.DeadlockDetectedError,
            asyncpg.SerializationError,
            OSError,
        ):
            response = problem_response(
                request, Problem(503, "SERVICE_UNAVAILABLE", "Database unavailable.")
            )
        except Exception as exc:  # noqa: BLE001 - sanitize unexpected failures at the HTTP boundary
            logger.error(
                "Request %s failed (%s)", request.state.trace_id, type(exc).__name__
            )
            response = problem_response(
                request, Problem(500, "INTERNAL_ERROR", "An internal error occurred.")
            )
        response.headers["X-Request-ID"] = request.state.trace_id
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post(
        "/v1/clients", status_code=201, responses=problem_responses(429, 500, 503)
    )
    async def register(request: Request) -> Registration:
        registration_limit.check(request.client.host if request.client else "unknown")
        token = secrets.token_urlsafe(32)
        await request.app.state.clients.register(digest(token))
        return Registration(token=token)

    @app.post(
        "/v1/analyse",
        response_model=AnalysisResult,
        responses={
            202: {"model": Accepted},
            **problem_responses(401, 413, 415, 422, 429, 500, 503),
        },
        # Read the body manually to enforce auth and the byte limit before decoding.
        openapi_extra={"requestBody": LABEL_BODY},
    )
    async def submit(request: Request, caller: Caller) -> Response:
        """Return current ingredient data or queue the missing work atomically."""
        submission_limit.check(caller)
        raw = await read_body(request, config.max_body_bytes)
        try:
            label = parse_submission(raw)
        except Problem as exc:
            if exc.code == "INGREDIENTS_UNPARSEABLE":
                logger.warning(
                    "Request %s rejected: %s", request.state.trace_id, exc.code
                )
            raise
        repository: PostgresAnalysis | None = request.app.state.analysis
        if repository is None:
            raise Problem(503, "SERVICE_UNAVAILABLE", "Analysis storage unavailable.")
        try:
            result = await repository.submit(caller, raw, label)
        except ReviewRequired as exc:
            raise Problem(
                422, str(exc), "This label requires catalogue review."
            ) from None
        logger.info(
            "Analysis submitted trace=%s request=%s job=%s status=%s",
            request.state.trace_id,
            result.request_id,
            result.job_id,
            result.status,
        )
        return analysis_response(result)

    async def polling_caller(request: Request, caller: Caller) -> int:
        # Count authenticated polls even when a path or query UUID is malformed.
        poll_limit.check(caller)
        if len(request.query_params.getlist("requestId")) != 1:
            raise Problem(422, "VALIDATION_FAILED", "Expected one requestId.")
        return caller

    @app.get(
        "/v1/analyse/{jobId}",
        response_model=AnalysisResult,
        responses={
            202: {"model": Accepted},
            **problem_responses(401, 404, 422, 429, 500, 503),
        },
    )
    async def poll(
        request: Request,
        jobId: UUID,
        requestId: UUID,
        caller: Annotated[int, Depends(polling_caller)],
    ) -> Response:
        """Read one installation's submission and its shared job status."""
        repository: PostgresAnalysis | None = request.app.state.analysis
        result = await repository.poll(caller, jobId, requestId) if repository else None
        if result is None:
            raise Problem(404, "JOB_NOT_FOUND", "Analysis request not found.")
        return analysis_response(result)

    return app


app = create_app()

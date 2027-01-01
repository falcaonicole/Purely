from fastapi import Request

from app.api.errors import Problem
from app.domain.json_data import decode_json


async def read_body(request: Request, limit: int) -> dict[str, object]:
    media = request.headers.getlist("content-type")
    if (
        len(media) != 1
        or media[0].partition(";")[0].strip().lower() != "application/json"
    ):
        raise Problem(415, "UNSUPPORTED_MEDIA_TYPE", "Expected application/json.")

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise Problem(413, "BODY_TOO_LARGE", "Request exceeds the body size limit.")
        body.extend(chunk)
    try:
        raw = decode_json(body.decode("utf-8-sig"), exact_decimals=True)
    except (ValueError, RecursionError):
        raise Problem(422, "VALIDATION_FAILED", "Invalid JSON.") from None
    if not isinstance(raw, dict):
        raise Problem(422, "VALIDATION_FAILED", "Expected a JSON object.")
    return raw

import hashlib
import math
import re
from collections import OrderedDict, deque
from time import monotonic
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.api.errors import Problem

_bearer = HTTPBearer(auto_error=False, scheme_name="InstallationToken")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}")


def digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("ascii")).digest()


async def authenticate(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> int:
    if (
        credentials is not None
        and len(request.headers.getlist("authorization")) == 1
        and _TOKEN.fullmatch(credentials.credentials)
    ):
        caller = await request.app.state.clients.identify(
            digest(credentials.credentials)
        )
        if caller is not None:
            return caller
    raise Problem(401, "UNAUTHORIZED", "A valid installation token is required.")


Caller = Annotated[int, Depends(authenticate)]


class MinuteLimit:
    """Sliding window for one event loop. Use shared gateway limits across workers."""

    def __init__(self, limit: int):
        self.limit = limit
        self.windows: OrderedDict[str | int, deque[float]] = OrderedDict()

    def check(self, key: str | int) -> None:
        now = monotonic()
        cutoff = now - 60
        # Order by most recent accepted request so cleanup only visits expired keys.
        while self.windows and next(iter(self.windows.values()))[-1] <= cutoff:
            self.windows.popitem(last=False)
        window = self.windows.get(key)
        if window is None:
            window = self.windows[key] = deque()
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= self.limit:
            retry_after = max(1, math.ceil(window[0] - cutoff))
            raise Problem(
                429,
                "RATE_LIMITED",
                "Too many requests. Try again later.",
                headers={"Retry-After": str(retry_after)},
            )
        window.append(now)
        self.windows.move_to_end(key)

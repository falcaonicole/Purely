import pytest

from app.api.access import MinuteLimit
from app.api.errors import Problem


def test_sliding_window_expires_individual_requests_and_evicts_idle_keys(monkeypatch):
    now = 0.0
    monkeypatch.setattr("app.api.access.monotonic", lambda: now)
    limit = MinuteLimit(2)
    limit.check("active")
    limit.check("idle")
    now = 30
    limit.check("active")
    now = 59.9
    with pytest.raises(Problem) as error:
        limit.check("active")
    assert error.value.headers["Retry-After"] == "1"
    now = 60
    limit.check("active")
    assert list(limit.windows) == ["active"]
    with pytest.raises(Problem) as error:
        limit.check("active")
    assert error.value.headers["Retry-After"] == "30"

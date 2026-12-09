"""A request slower than it should be leaves one line naming its route, never its path."""

from __future__ import annotations

import asyncio
import logging

from app.main import SlowRequestLogMiddleware


class _Route:
    path = "/api/v1/payroll/runs/{run_id}/publish"


def _app(delay: float, *, routed: bool = True):
    async def app(scope, receive, send):
        if routed:
            scope["route"] = _Route()
        await asyncio.sleep(delay)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    return app


async def _call(middleware, path: str) -> None:
    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(_message):
        return None

    await middleware({"type": "http", "method": "POST", "path": path}, receive, send)


async def test_a_slow_request_is_logged_with_its_route(monkeypatch, caplog) -> None:
    monkeypatch.setattr(SlowRequestLogMiddleware, "THRESHOLD_SECONDS", 0.01)
    with caplog.at_level(logging.WARNING, logger="askmira.slow"):
        await _call(SlowRequestLogMiddleware(_app(0.03)), "/api/v1/payroll/runs/abc/publish")
    [line] = [r.getMessage() for r in caplog.records if r.name == "askmira.slow"]
    assert "POST /api/v1/payroll/runs/{run_id}/publish" in line
    assert "status 200" in line


async def test_a_quick_request_is_not_logged(monkeypatch, caplog) -> None:
    monkeypatch.setattr(SlowRequestLogMiddleware, "THRESHOLD_SECONDS", 5)
    with caplog.at_level(logging.WARNING, logger="askmira.slow"):
        await _call(SlowRequestLogMiddleware(_app(0)), "/api/v1/payroll/runs")
    assert not [r for r in caplog.records if r.name == "askmira.slow"]


async def test_a_token_in_the_path_never_reaches_the_log(monkeypatch, caplog) -> None:
    monkeypatch.setattr(SlowRequestLogMiddleware, "THRESHOLD_SECONDS", 0.01)
    with caplog.at_level(logging.WARNING, logger="askmira.slow"):
        await _call(
            SlowRequestLogMiddleware(_app(0.03, routed=False)), "/api/v1/letter-links/SECRET-TOKEN"
        )
    [line] = [r.getMessage() for r in caplog.records if r.name == "askmira.slow"]
    assert "SECRET-TOKEN" not in line
    assert "(no route)" in line


async def test_the_notification_stream_is_left_alone(monkeypatch, caplog) -> None:
    monkeypatch.setattr(SlowRequestLogMiddleware, "THRESHOLD_SECONDS", 0.01)
    with caplog.at_level(logging.WARNING, logger="askmira.slow"):
        await _call(SlowRequestLogMiddleware(_app(0.03)), "/api/v1/notifications/stream")
    assert not [r for r in caplog.records if r.name == "askmira.slow"]

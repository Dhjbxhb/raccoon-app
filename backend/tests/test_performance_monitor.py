import asyncio
import logging
import time
from unittest.mock import AsyncMock, Mock

import dotenv
from fastapi import FastAPI, HTTPException
import httpx
import pytest


pytestmark = pytest.mark.unit


@pytest.fixture
def server_module(monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "isolated-performance-test")
    monkeypatch.setattr(dotenv, "load_dotenv", Mock())
    import server
    return server


def test_performance_configuration(server_module, monkeypatch, caplog):
    monkeypatch.delenv("PERFORMANCE_MONITORING_ENABLED", raising=False)
    assert server_module.configure_performance_monitor() is None

    monkeypatch.setenv("PERFORMANCE_MONITORING_ENABLED", "true")
    monkeypatch.setenv("PERFORMANCE_REPORT_INTERVAL_SECONDS", "5")
    assert server_module.configure_performance_monitor().report_seconds == 5

    monkeypatch.setenv("PERFORMANCE_REPORT_INTERVAL_SECONDS", "0")
    assert server_module.configure_performance_monitor().report_seconds == 30
    assert "Invalid performance report interval" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_http_contract_and_safe_route_summaries(server_module, monkeypatch, caplog, enabled):
    caplog.set_level(logging.INFO, logger=server_module.logger.name)
    app = FastAPI()
    app.add_middleware(server_module.PerformanceMiddleware)
    monitor = server_module.PerformanceMonitor(report_seconds=30)
    app.state.performance_monitor = monitor if enabled else None
    monkeypatch.setattr(server_module, "MAX_HTTP_TIMING_GROUPS", 2)

    @app.get("/users/{account}")
    async def account_lookup(account: str):
        if account == "private-denied":
            raise HTTPException(403, "Denied")
        return {"ok": True}

    @app.get("/failure")
    async def failure():
        raise RuntimeError("private-exception")

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        success = await client.get(
            "/users/private-account?key=private-query",
            headers={"Authorization": "Bearer private-token"},
        )
        denied = await client.get("/users/private-denied")
        missing = await client.get("/private-unknown")
        error = await client.get("/failure")

    assert success.json() == {"ok": True}
    assert (success.status_code, denied.status_code, missing.status_code, error.status_code) == (
        200, 403, 404, 500
    )
    for response in (success, denied, missing):
        assert response.headers["X-Process-Time"].endswith("ms")
    if enabled:
        assert monitor.http[("/users/{account}", 200)].count == 1
        assert monitor.http[("/users/{account}", 403)].count == 1
        assert monitor.overflow.count == 2
    monitor.report()
    summaries = [
        record.getMessage() for record in caplog.records
        if record.name == server_module.logger.name
        and record.getMessage().startswith("performance_summary")
    ]
    assert len(summaries) == int(enabled)
    assert all("private-" not in summary for summary in summaries)
    assert not monitor.http
    assert monitor.overflow.count == 0


@pytest.mark.asyncio
async def test_sampler_observes_blocked_loop_and_stops_on_shutdown(
    server_module, monkeypatch, caplog
):
    from services import firebase_service
    from websocket import socket_handlers

    caplog.set_level(logging.INFO, logger=server_module.logger.name)
    monkeypatch.setenv("PERFORMANCE_MONITORING_ENABLED", "true")
    monkeypatch.setattr(server_module, "EVENT_LOOP_SAMPLE_SECONDS", 0.01)
    monkeypatch.setattr(server_module.DatabaseService, "open_db", Mock())
    monkeypatch.setattr(server_module.DatabaseService, "ping", AsyncMock())
    monkeypatch.setattr(server_module.DatabaseService, "close_db", AsyncMock())
    monkeypatch.setattr(server_module.sio, "shutdown", AsyncMock())
    monkeypatch.setattr(firebase_service, "init_firebase", Mock())
    monkeypatch.setattr(socket_handlers, "register_socket_handlers", AsyncMock(
        return_value=(AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock())
    ))
    app = server_module.app.other_asgi_app
    observed = asyncio.Event()
    samples = []
    async with server_module.lifespan(app):
        monitor = app.state.performance_monitor
        observe = monitor.loop_lag.observe

        def record(duration):
            samples.append(duration)
            observe(duration)
            observed.set()

        monkeypatch.setattr(monitor.loop_lag, "observe", record)
        await asyncio.wait_for(observed.wait(), timeout=1)
        observed.clear()
        time.sleep(0.06)  # Deliberately block the event loop to generate lag.
        await asyncio.wait_for(observed.wait(), timeout=1)
        assert samples[-1] >= 20
        sampler = next(
            task for task in asyncio.all_tasks()
            if task.get_coro().__qualname__ == "PerformanceMonitor.sample_event_loop"
        )

    assert sampler.cancelled()
    assert app.state.performance_monitor is None
    assert "event_loop_lag={'count': 2" in caplog.text

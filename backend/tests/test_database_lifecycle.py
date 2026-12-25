import asyncio
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest
import pytest_asyncio
from pymongo.errors import ConnectionFailure, InvalidName, OperationFailure

from services import db_service, game_service_v2


pytestmark = pytest.mark.unit
MONGO_URL = "mongodb://atlas.example.test:27017"
DB_NAME = "raccoon_isolated"


@pytest.fixture
def mongo(monkeypatch):
    monkeypatch.setenv("MONGO_URL", MONGO_URL)
    monkeypatch.setenv("DB_NAME", DB_NAME)
    service = db_service.DatabaseService
    monkeypatch.setattr(service, "client", None)
    monkeypatch.setattr(service, "db", None)
    database = Mock(command=AsyncMock())
    client = Mock()
    client.__getitem__ = Mock(return_value=database)
    constructor = Mock(return_value=client)
    monkeypatch.setattr(db_service, "AsyncIOMotorClient", constructor)
    return service, client, database, constructor


@pytest.mark.parametrize("setting", ["MONGO_URL", "DB_NAME"])
def test_missing_database_configuration_never_constructs_client(monkeypatch, mongo, setting):
    service, _, _, constructor = mongo
    monkeypatch.delenv(setting)

    with pytest.raises(RuntimeError, match="must both be configured"):
        service.open_db()
    constructor.assert_not_called()


def test_invalid_uri_is_rejected_before_opening_client(monkeypatch, mongo):
    service, _, _, constructor = mongo
    monkeypatch.setenv("MONGO_URL", "invalid URI")

    with pytest.raises(RuntimeError, match="must be a MongoDB connection URI"):
        service.open_db()
    constructor.assert_not_called()


def test_invalid_database_name_closes_partial_client(mongo):
    service, client, _, _ = mongo
    client.__getitem__.side_effect = InvalidName("invalid database")

    with pytest.raises(RuntimeError, match="Unable to initialize MongoDB"):
        service.open_db()

    client.close.assert_called_once_with()
    assert service.client is None


@pytest.mark.asyncio
async def test_explicit_local_configuration_and_pool_cleanup(monkeypatch, mongo):
    service, client, database, constructor = mongo
    local_uri = "mongodb://127.0.0.1:27017"
    monkeypatch.setenv("MONGO_URL", local_uri)
    service.open_db()
    service.open_db()
    assert all(handle is database for handle in await asyncio.gather(
        *(asyncio.to_thread(lambda: service.get_db()) for _ in range(4))
    ))
    constructor.assert_called_once_with(
        local_uri, connect=False, maxPoolSize=50, minPoolSize=10,
        maxIdleTimeMS=45000, waitQueueTimeoutMS=10000,
        serverSelectionTimeoutMS=5000, connectTimeoutMS=5000, socketTimeoutMS=30000,
    )
    client.__getitem__.assert_called_once_with(DB_NAME)

    await service.close_db()
    await service.close_db()
    client.close.assert_called_once_with()
    with pytest.raises(RuntimeError, match="outside its application lifecycle"):
        service.get_db()


@pytest.fixture
def app_server(monkeypatch):
    import dotenv

    monkeypatch.setenv("JWT_SECRET_KEY", "isolated-lifecycle-unit-test")
    monkeypatch.setattr(dotenv, "load_dotenv", Mock())
    import server
    from services import firebase_service
    from websocket import socket_handlers

    monkeypatch.setattr(firebase_service, "init_firebase", Mock())
    monkeypatch.setattr(socket_handlers, "register_socket_handlers", AsyncMock(
        return_value=(AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock())
    ))
    monkeypatch.setattr(server.sio, "shutdown", AsyncMock())
    return server


@pytest.mark.asyncio
async def test_unreachable_primary_keeps_same_client_and_can_recover(app_server, mongo):
    service, client, database, constructor = mongo
    database.command.side_effect = [ConnectionFailure("isolated outage"), {"ok": 1}]

    async with app_server.lifespan(app_server.app.other_asgi_app):
        assert service.client is client
        await service.ping(timeout=1)
        assert database.mock_calls == [
            # The startup probe and recovery check perform no provisioning.
            call.command("ping"),
            call.command("ping"),
        ]

    assert constructor.call_count == 1
    assert constructor.call_args.args == (MONGO_URL,)
    client.close.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [OperationFailure("probe rejected"), asyncio.CancelledError()])
async def test_startup_failure_closes_the_configured_client(app_server, mongo, failure):
    service, client, database, _ = mongo
    database.command.side_effect = failure
    expected_error = asyncio.CancelledError if isinstance(failure, asyncio.CancelledError) else RuntimeError

    with pytest.raises(expected_error):
        async with app_server.lifespan(app_server.app.other_asgi_app):
            pytest.fail("Startup unexpectedly succeeded")

    client.close.assert_called_once_with()
    assert service.client is None


@pytest.mark.asyncio
async def test_repeated_lifespan_uses_current_game_database(app_server, mongo):
    service, first_client, first_db, constructor = mongo
    second_db = Mock(command=AsyncMock())
    second_client = Mock()
    second_client.__getitem__ = Mock(return_value=second_db)
    constructor.side_effect = [first_client, second_client]

    async def assert_database_open_at_socket_shutdown():
        assert service.client is not None
        service.client.close.assert_not_called()

    app_server.sio.shutdown.side_effect = assert_database_open_at_socket_shutdown
    async with app_server.lifespan(app_server.app.other_asgi_app):
        assert game_service_v2.get_database() is first_db
    async with app_server.lifespan(app_server.app.other_asgi_app):
        assert game_service_v2.get_database() is second_db

    first_client.close.assert_called_once_with()
    second_client.close.assert_called_once_with()
    assert service.client is None
    assert app_server.sio.shutdown.await_count == 2


@pytest_asyncio.fixture
async def health_client(app_server):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_server.app), base_url="http://test"
    ) as client:
        yield client


@pytest.mark.asyncio
async def test_health_endpoints_distinguish_lifecycle_and_database_recovery(
    app_server, mongo, health_client, monkeypatch
):
    _, _, database, _ = mongo
    monkeypatch.setattr(app_server, "READINESS_RESULT_TTL_SECONDS", 0)
    database.command.side_effect = [
        ConnectionFailure("startup outage"),
        OperationFailure("private database error"),
        {"ok": 1},
    ]

    response = await health_client.get("/api/health/ready")
    assert response.status_code == 503
    database.command.assert_not_called()

    async with app_server.lifespan(app_server.app.other_asgi_app):
        legacy = await health_client.get("/api/health")
        live = await health_client.get("/api/health/live")
        assert legacy.status_code == 200
        assert legacy.json() == {"status": "healthy", "service": "raccoon-api"}
        assert live.status_code == 200
        assert live.json() == {"status": "alive"}
        assert live.headers["Cache-Control"] == "no-store"
        assert database.command.await_count == 1

        unavailable = await health_client.get("/api/health/ready")
        assert unavailable.status_code == 503
        assert unavailable.json() == {"status": "unready"}
        recovered = await health_client.get("/api/health/ready")
        assert recovered.status_code == 200
        assert recovered.json() == {"status": "ready"}
        assert recovered.headers["Cache-Control"] == "no-store"

    response = await health_client.get("/api/health/ready")
    assert response.status_code == 503
    assert database.command.await_count == 3


@pytest.mark.asyncio
async def test_concurrent_readiness_calls_share_bounded_ping(
    app_server, mongo, health_client, monkeypatch
):
    _, _, database, _ = mongo
    monkeypatch.setattr(app_server, "READINESS_PROBE_TIMEOUT_SECONDS", 0.03)
    async with app_server.lifespan(app_server.app.other_asgi_app):
        never_ready = asyncio.Event()

        async def stall(_command):
            await never_ready.wait()

        database.command.side_effect = stall
        responses = await asyncio.wait_for(asyncio.gather(*(
            health_client.get("/api/health/ready") for _ in range(8)
        )), timeout=1)

        assert all(response.status_code == 503 for response in responses)
        cached = await health_client.get("/api/health/ready")
        assert cached.status_code == 503
        assert database.command.await_count == 2


@pytest.mark.asyncio
async def test_shutdown_cancels_readiness_before_closing_client(app_server, mongo, health_client):
    _, client, database, _ = mongo
    started = asyncio.Event()
    cancelled = asyncio.Event()
    async with app_server.lifespan(app_server.app.other_asgi_app):
        async def stall(_command):
            started.set()
            try:
                await asyncio.Future()
            finally:
                client.close.assert_not_called()
                cancelled.set()

        database.command.side_effect = stall
        pending = asyncio.create_task(health_client.get("/api/health/ready"))
        await asyncio.wait_for(started.wait(), timeout=1)

    assert cancelled.is_set()
    response = await asyncio.wait_for(pending, timeout=1)
    assert response.status_code == 503
    client.close.assert_called_once_with()

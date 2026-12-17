import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
import struct
from unittest.mock import AsyncMock, MagicMock

from bson import BSON
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import monitoring
from pymongo.errors import AutoReconnect, ServerSelectionTimeoutError, WaitQueueTimeoutError
import pytest

from services.db_monitoring import MongoPerformanceMonitor, configure_mongo_monitor
from services.db_service import DatabaseService


@pytest.mark.unit
def test_monitor_configuration_and_safe_command_summary(monkeypatch, caplog):
    monkeypatch.delenv("MONGODB_PERFORMANCE_MONITORING_ENABLED", raising=False)
    assert configure_mongo_monitor() is None
    monkeypatch.setenv("MONGODB_PERFORMANCE_MONITORING_ENABLED", "true")
    monkeypatch.setenv("MONGODB_SLOW_COMMAND_MS", "5")
    monitor = configure_mongo_monitor()
    monitor.succeeded(monitoring.CommandSucceededEvent(
        timedelta(milliseconds=10), {"sensitive": "reply-value"}, "find", 1, ("private.host", 27017), 1
    ))
    monitor.failed(monitoring.CommandFailedEvent(
        timedelta(milliseconds=2), {"errmsg": "private-error"}, "private-name", 2, ("private.host", 27017), 2
    ))
    with caplog.at_level("INFO", logger="services.db_monitoring"):
        monitor.report()
    assert "private" not in caplog.text
    assert "reply-value" not in caplog.text
    assert "'command': 'find', 'outcome': 'ok', 'slow': 1" in caplog.text
    assert "'command': 'other', 'outcome': 'failed', 'slow': 0" in caplog.text
    assert monitor.snapshot()["commands"] == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_configured_client_attaches_monitor_and_records_ping_failures(monkeypatch):
    import services.db_service as db_service

    monitor = MongoPerformanceMonitor(slow_command_ms=100)
    for name in ("client", "db", "_monitor"):
        monkeypatch.setattr(DatabaseService, name, None)
    monkeypatch.setenv("MONGO_URL", "mongodb://127.0.0.1:27017")
    monkeypatch.setenv("DB_NAME", "synthetic")
    constructor = MagicMock()
    monkeypatch.setattr(db_service, "AsyncIOMotorClient", constructor)
    DatabaseService.open_db(monitor=monitor)
    assert constructor.call_args.kwargs["event_listeners"] == [monitor]
    assert constructor.call_args.kwargs["maxPoolSize"] == 50
    assert constructor.call_args.kwargs["minPoolSize"] == 10
    DatabaseService.db.command = AsyncMock(side_effect=[
        ServerSelectionTimeoutError("synthetic"), {"ok": 1}
    ])
    with pytest.raises(ServerSelectionTimeoutError):
        await DatabaseService.ping(timeout=1)
    await DatabaseService.ping(timeout=1)
    assert {status: row["count"] for status, row in monitor.snapshot()["ping_wall"].items()} == {
        "failed": 1, "ok": 1
    }
    await DatabaseService.close_db()
    assert DatabaseService._monitor is None
    constructor.return_value.close.assert_called_once()


class MongoWireStub:
    """A loopback hello/ping double for exercising the real driver's pool."""

    def __init__(self):
        self.ping_arrived = asyncio.Event()
        self.release_ping = asyncio.Event()
        self.release_ping.set()
        self.drop_next_ping = False
        self.writers = set()

    async def serve(self, reader, writer):
        self.writers.add(writer)
        try:
            while True:
                header = await reader.readexactly(16)
                length, request_id, _, opcode = struct.unpack("<iiii", header)
                body = await reader.readexactly(length - 16)
                if opcode == 2004 or "ping" not in BSON(body[5:]).decode():
                    reply = BSON.encode({
                        "ok": 1.0, "isWritablePrimary": True, "ismaster": True,
                        "minWireVersion": 0, "maxWireVersion": 17,
                    })
                else:
                    self.ping_arrived.set()
                    await self.release_ping.wait()
                    if self.drop_next_ping:
                        self.drop_next_ping = False
                        return
                    reply = BSON.encode({"ok": 1.0})

                if opcode == 2004:
                    response_opcode = 1  # OP_REPLY for a legacy hello.
                    payload = struct.pack("<iqii", 0, 0, 0, 1) + reply
                else:
                    response_opcode = 2013  # OP_MSG.
                    payload = bytes(5) + reply
                writer.write(struct.pack("<iiii", 16 + len(payload), 1, request_id, response_opcode) + payload)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            self.writers.discard(writer)


@asynccontextmanager
async def isolated_mongo_wire():
    stub = MongoWireStub()
    server = await asyncio.start_server(stub.serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        async with server:
            yield stub, f"mongodb://127.0.0.1:{port}"
    finally:
        stub.release_ping.set()
        for writer in tuple(stub.writers):
            writer.close()


@pytest.mark.asyncio
async def test_real_driver_checkout_timeout_and_reconnection_against_wire_stub(monkeypatch):
    monitor = MongoPerformanceMonitor(slow_command_ms=5)
    async with isolated_mongo_wire() as (stub, uri):
        client = AsyncIOMotorClient(
            uri, event_listeners=[monitor], maxPoolSize=1, waitQueueTimeoutMS=100,
            serverSelectionTimeoutMS=2000, heartbeatFrequencyMS=500,
        )
        monkeypatch.setattr(DatabaseService, "client", client)
        monkeypatch.setattr(DatabaseService, "db", client.synthetic)
        monkeypatch.setattr(DatabaseService, "_monitor", monitor)
        try:
            await client.synthetic.command("ping")
            stub.release_ping.clear()
            stub.ping_arrived.clear()
            first = asyncio.ensure_future(client.synthetic.command("ping"))
            try:
                await asyncio.wait_for(stub.ping_arrived.wait(), timeout=2)
                with pytest.raises(WaitQueueTimeoutError):
                    await client.synthetic.command("ping")
                summary = monitor.snapshot()
                assert summary["checked_out"] == 1
                assert summary["ready_connections"] == 1
                assert summary["peak_single_pool_utilization_pct"] == 100
                assert summary["checkout_failures_by_reason"] == {"timeout": 1}
                assert summary["checkout_failed"]["mean_ms"] >= 75
            finally:
                stub.release_ping.set()
                await first

            stub.drop_next_ping = True
            with pytest.raises(AutoReconnect):
                await client.synthetic.command("ping")
            await client.synthetic.command("ping")
            recovered = monitor.snapshot()
            assert recovered["pool_clears"] >= 1
            assert recovered["ready_connections"] == 1
            assert recovered["checked_out"] == 0
            assert {row["outcome"] for row in recovered["commands"]} == {"ok", "failed"}
            assert recovered["checkout_ok"]["count"] == 2
        finally:
            await DatabaseService.close_db()
        closed = monitor.snapshot()
        assert closed["pools"] == closed["ready_connections"] == closed["checked_out"] == 0

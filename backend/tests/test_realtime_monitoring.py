import asyncio
from contextlib import asynccontextmanager
import socket
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import dotenv
import pytest
import socketio
import uvicorn


@asynccontextmanager
async def isolated_server(monkeypatch, *, enabled):
    monkeypatch.setenv("JWT_SECRET_KEY", "isolated-realtime-monitoring-test-key")
    monkeypatch.setenv("PERFORMANCE_MONITORING_ENABLED", "true")
    monkeypatch.setenv("PERFORMANCE_REPORT_INTERVAL_SECONDS", "30")
    monkeypatch.setenv("REALTIME_PERFORMANCE_MONITORING_ENABLED", str(enabled).lower())
    monkeypatch.setattr(dotenv, "load_dotenv", Mock())
    import server
    from services import firebase_service
    from services.matching_service import MatchingQueue
    from websocket import socket_handlers as handlers

    # Use actual Socket.IO handlers with isolated collections and synthetic profiles.
    monkeypatch.setattr(handlers, "matching_queue", MatchingQueue())
    monkeypatch.setattr(handlers, "active_user_sockets", {})
    actors = Mock()

    async def find_actor(query, _projection):
        actor = query["guest_id"]
        return {
            "guest_id": actor,
            "username": actor,
            "gender": "male" if actor == "synthetic-one" else "female",
            "country_code": "US",
            "premium_status": True,
        }

    actors.find_one = AsyncMock(side_effect=find_actor)
    actors.update_one = AsyncMock(return_value=SimpleNamespace(matched_count=1))
    sessions = Mock(insert_one=AsyncMock())
    cleanup_completed = asyncio.Event()

    async def end_session(_query, update):
        if update["$set"].get("end_reason") == "disconnected":
            cleanup_completed.set()
        return SimpleNamespace(matched_count=1)

    sessions.update_one = AsyncMock(side_effect=end_session)
    messages = Mock()
    messages.find.return_value.sort.return_value.to_list = AsyncMock(return_value=[])
    monkeypatch.setattr(handlers, "get_guests_collection", lambda: actors)
    monkeypatch.setattr(handlers, "get_sessions_collection", lambda: sessions)
    monkeypatch.setattr(handlers, "get_messages_collection", lambda: messages)
    monkeypatch.setattr(handlers.ban_service, "check_ban_status", AsyncMock(return_value=(False, None, None)))
    monkeypatch.setattr(handlers.premium_guard, "check_premium_status", AsyncMock(return_value=(True, None)))
    monkeypatch.setattr(handlers, "stats_service", Mock(
        end_platform_session=AsyncMock(), end_match_session=AsyncMock(),
        detach_platform_session=Mock(return_value=0), detach_match_session=Mock(return_value=None),
        persist_disconnect_stats=AsyncMock(),
    ))
    monkeypatch.setattr(handlers.room_service, "get_player_room", lambda _user: None)
    monkeypatch.setattr(server.DatabaseService, "open_db", Mock())
    monkeypatch.setattr(server.DatabaseService, "ping", AsyncMock())
    monkeypatch.setattr(server.DatabaseService, "close_db", AsyncMock())
    monkeypatch.setattr(firebase_service, "init_firebase", Mock())

    sio = socketio.AsyncServer(async_mode="asgi", ping_interval=10, ping_timeout=20)
    monkeypatch.setattr(server, "sio", sio)
    api = server.app.other_asgi_app
    asgi_app = socketio.ASGIApp(sio, other_asgi_app=api, socketio_path="/api/socket.io")
    config = uvicorn.Config(asgi_app, lifespan="on", access_log=False, log_level="warning")
    local_server = uvicorn.Server(config)
    started = asyncio.Event()
    startup = local_server.startup

    async def signal_start(sockets=None):
        await startup(sockets=sockets)
        started.set()

    local_server.startup = signal_start
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        task = asyncio.create_task(local_server.serve(sockets=[listener]))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            yield address, api.state.performance_monitor, cleanup_completed, handlers.AuthService
        finally:
            local_server.should_exit = True
            await asyncio.wait_for(task, timeout=5)


async def paired_journey(address, cleanup_completed, auth, *, test_timeout=False):
    clients = [socketio.AsyncClient(reconnection=False) for _ in range(2)]
    events = [{}, {}]
    names = (
        "authenticated", "queue_joined", "queue_left", "match_found", "session_restored",
        "partner_reconnected", "session_ended", "partner_disconnected", "session_not_found",
    )
    for client, inbox in zip(clients, events):
        for name in names:
            queue = inbox[name] = asyncio.Queue()
            client.on(name, queue.put_nowait)

    async def receive(index, name, timeout=3):
        return await asyncio.wait_for(events[index][name].get(), timeout=timeout)

    async def connect(index):
        await clients[index].connect(
            address, socketio_path="api/socket.io", transports=["websocket"], wait_timeout=3
        )
        actor = ("synthetic-one", "synthetic-two")[index]
        await clients[index].emit("authenticate", {"token": auth.create_token(actor, is_guest=True)})
        assert (await receive(index, "authenticated"))["user_id"] == actor

    async def match(filters):
        await clients[0].emit("join_queue", filters)
        await receive(0, "queue_joined")
        started = perf_counter()
        await clients[1].emit("join_queue", {})
        left, right = await asyncio.gather(receive(0, "match_found"), receive(1, "match_found"))
        assert left["session_id"] == right["session_id"]
        assert left["partner"]["user_id"] == "synthetic-two"
        return left["session_id"], (perf_counter() - started) * 1000

    try:
        await asyncio.gather(connect(0), connect(1))
        await clients[0].emit("join_queue", {"gender_filter": "male"})
        await receive(0, "queue_joined")
        results = {}
        if test_timeout:
            started = perf_counter()
            with pytest.raises(asyncio.TimeoutError):
                await receive(0, "match_found", timeout=0.05)
            results["client_timeout"] = (perf_counter() - started) * 1000

        started = perf_counter()
        await clients[0].emit("leave_queue")
        assert (await receive(0, "queue_left"))["was_in_queue"]
        results["client_cancel"] = (perf_counter() - started) * 1000

        session_id, results["client_match"] = await match({"gender_filter": "female"})
        started = perf_counter()
        await clients[0].emit("rejoin_session", {"context_type": "match"})
        assert (await receive(0, "session_restored"))["session_id"] == session_id
        assert (await receive(1, "partner_reconnected")) == {"user_id": "synthetic-one"}
        results["client_rejoin"] = (perf_counter() - started) * 1000

        started = perf_counter()
        await clients[0].emit("skip_match")
        assert (await receive(0, "session_ended"))["reason"] == "skipped"
        assert (await receive(1, "session_ended"))["reason"] == "partner_skipped"
        results["client_skip"] = (perf_counter() - started) * 1000

        _, results["client_second_match"] = await match({})
        cleanup_completed.clear()
        started = perf_counter()
        await clients[0].disconnect()
        assert (await receive(1, "partner_disconnected"))["reason"] == "partner_disconnected"
        results["client_disconnect"] = (perf_counter() - started) * 1000
        await asyncio.wait_for(cleanup_completed.wait(), timeout=3)

        started = perf_counter()
        await connect(0)
        await clients[0].emit("rejoin_session", {"context_type": "match"})
        assert (await receive(0, "session_not_found"))["message"] == "No active session or room"
        results["client_reconnect"] = (perf_counter() - started) * 1000
        return results
    finally:
        await asyncio.gather(*(client.disconnect() for client in clients))


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_paired_realtime_monitoring(monkeypatch, enabled, caplog):
    async with isolated_server(monkeypatch, enabled=enabled) as (address, monitor, cleanup, auth):
        results = await paired_journey(address, cleanup, auth, test_timeout=True)
        assert results["client_timeout"] >= 50
        if enabled:
            counts = {stage: summary.count for stage, summary in monitor.realtime.items()}
            counts.pop("disconnect_cleanup_idle", None)
            counts.pop("disconnect_persistence_idle", None)
            assert counts == {
                "match_scan_waiting": 3, "match_scan_found": 2, "match_queue_wait": 2,
                "match_persistence": 2, "match_emit": 2, "queue_cancel": 1, "queue_cancel_wait": 1,
                "skip_partner_notification": 1, "skip_cleanup": 1, "rejoin_restored": 1,
                "disconnect_partner_notification": 1, "disconnect_cleanup_match": 1,
                "disconnect_persistence_match": 1,
                "rejoin_not_found": 1,
            }
        else:
            assert not monitor.realtime
        with caplog.at_level("INFO", logger="server"):
            monitor.report()
        summaries = [record.getMessage() for record in caplog.records
                     if record.msg.startswith("realtime_performance_summary")]
        assert len(summaries) == int(enabled)
        assert all("synthetic-" not in summary for summary in summaries)

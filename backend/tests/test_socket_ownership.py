import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import socketio

from test_realtime_monitoring import isolated_server


class Actor:
    def __init__(self):
        self.client = socketio.AsyncClient(reconnection=False)
        self.events = {}
        for name in (
            'authenticated', 'queue_joined', 'match_found', 'session_restored',
            'partner_reconnected', 'session_ended', 'partner_disconnected', 'session_not_found', 'error',
            'room_created', 'room_updated', 'room_left',
        ):
            queue = self.events[name] = asyncio.Queue()
            self.client.on(name, queue.put_nowait)

    async def connect(self, address):
        await self.client.connect(address, socketio_path='api/socket.io', transports=['websocket'])

    async def authenticate(self, token):
        await self.call('authenticate', {'token': token})
        return await self.receive('authenticated')

    async def call(self, name, data=None):
        await self.client.call(name, data, timeout=3)

    async def receive(self, name):
        return await asyncio.wait_for(self.events[name].get(), timeout=3)


@pytest.mark.asyncio
@pytest.mark.parametrize('disconnect_first', [False, True])
async def test_replacement_socket_owns_active_match(monkeypatch, disconnect_first):
    async with isolated_server(monkeypatch, enabled=False) as (address, _, cleanup, auth):
        import server
        from websocket import socket_handlers as handlers

        old, new, partner = Actor(), Actor(), Actor()
        token = auth.create_token('synthetic-one', is_guest=True)
        entered, release, old_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        join_entered, release_join = asyncio.Event(), asyncio.Event()
        old_join = None
        write_stats = handlers.stats_service.persist_disconnect_stats
        detach_match = handlers.stats_service.detach_match_session
        registered = server.sio.handlers['/']
        real_disconnect = registered['disconnect']
        old_sid = None

        async def observe_disconnect(sid):
            try:
                await real_disconnect(sid)
            finally:
                if sid == old_sid:
                    old_done.set()

        async def hold_old_cleanup(user_id, *_):
            if disconnect_first and user_id == 'synthetic-one' and not entered.is_set():
                entered.set()
                await release.wait()

        async def hold_old_join(*_):
            if not join_entered.is_set():
                join_entered.set()
                await release_join.wait()
            return False, None, None

        monkeypatch.setitem(registered, 'disconnect', observe_disconnect)
        write_stats.side_effect = hold_old_cleanup
        try:
            await asyncio.gather(old.connect(address), partner.connect(address))
            assert (await old.authenticate(token))['user_id'] == 'synthetic-one'
            await partner.authenticate(auth.create_token('synthetic-two', is_guest=True))
            old_sid = old.client.get_sid()
            await old.call('join_queue', {})
            await old.receive('queue_joined')
            await partner.call('join_queue', {})
            session_id = (await old.receive('match_found'))['session_id']
            assert (await partner.receive('match_found'))['session_id'] == session_id

            if disconnect_first:
                await old.client.disconnect()
                await asyncio.wait_for(entered.wait(), timeout=3)
                await real_disconnect(old_sid)
                assert (await partner.receive('session_ended'))['reason'] == 'partner_disconnected'
                await partner.receive('partner_disconnected')
                await new.connect(address)
                await new.authenticate(token)
                await new.call('rejoin_session', {'context_type': 'match'})
                assert (await new.receive('session_not_found'))['message'] == 'No active session or room'
                assert handlers.active_user_sockets['synthetic-one'].sid == new.client.get_sid()
                release.set()
                await asyncio.wait_for(old_done.wait(), timeout=3)
                await real_disconnect(old_sid)
                assert sorted(call.args[0] for call in write_stats.await_args_list) == ['synthetic-one', 'synthetic-two']
                assert cleanup.is_set()
                assert partner.events['partner_disconnected'].empty()
                return
            else:
                handlers.ban_service.check_ban_status.side_effect = hold_old_join
                old_join = asyncio.create_task(old.call('join_queue', {}))
                await asyncio.wait_for(join_entered.wait(), timeout=3)

            await new.connect(address)
            assert (await new.authenticate(token))['user_id'] == 'synthetic-one'
            await new.call('rejoin_session', {'context_type': 'match'})
            assert (await new.receive('session_restored'))['session_id'] == session_id
            assert (await partner.receive('partner_reconnected')) == {'user_id': 'synthetic-one'}

            if not disconnect_first:
                release_join.set()
                await old_join
                await old.call('authenticate', {'token': token})
                await old.call('rejoin_session', {'context_type': 'match'})
                await old.call('join_queue', {})
                await old.call('skip_match')
                await old.client.disconnect()
            release.set()
            await asyncio.wait_for(old_done.wait(), timeout=3)
            await real_disconnect(old_sid)
            write_stats.assert_not_awaited()
            detach_match.assert_not_called()
            assert not cleanup.is_set()
            assert old.events['session_restored'].empty()
            assert old.events['authenticated'].empty()

            # A partner round trip after the old handler finishes orders these
            # assertions after any terminal messages it could have sent.
            await partner.call('rejoin_session', {'context_type': 'match'})
            assert (await partner.receive('session_restored'))['session_id'] == session_id
            assert partner.events['session_ended'].empty()
            assert partner.events['partner_disconnected'].empty()

            new_sid = new.client.get_sid()
            await new.client.disconnect()
            assert (await partner.receive('session_ended')) == {
                'reason': 'partner_disconnected', 'success': True, 'can_rejoin': True,
            }
            assert (await partner.receive('partner_disconnected')) == {'reason': 'partner_disconnected'}
            await asyncio.wait_for(cleanup.wait(), timeout=3)
            await real_disconnect(new_sid)
            assert sorted(call.args[0] for call in write_stats.await_args_list) == ['synthetic-one', 'synthetic-two']
            assert handlers.matching_queue.get_session('synthetic-two') is None
            assert partner.events['partner_disconnected'].empty()
        finally:
            release.set()
            release_join.set()
            if old_join is not None:
                await asyncio.gather(old_join, return_exceptions=True)
            await asyncio.gather(*(actor.client.disconnect() for actor in (old, new, partner)))


@pytest.mark.asyncio
async def test_delayed_authentication_cannot_replace_newer_owner(monkeypatch):
    async with isolated_server(monkeypatch, enabled=False) as (address, _, _, auth):
        from websocket import socket_handlers as handlers

        older, newer = Actor(), Actor()
        entered, release = asyncio.Event(), asyncio.Event()
        old_attempt = None

        async def hold_first_check(*_):
            if not entered.is_set():
                entered.set()
                await release.wait()
            return False, None, None

        handlers.ban_service.check_ban_status.side_effect = hold_first_check
        try:
            await asyncio.gather(older.connect(address), newer.connect(address))
            token = auth.create_token('synthetic-one', is_guest=True)
            old_attempt = asyncio.create_task(older.call('authenticate', {'token': token}))
            await asyncio.wait_for(entered.wait(), timeout=3)
            await newer.authenticate(token)
            release.set()
            await old_attempt
            assert older.events['authenticated'].empty()
            assert handlers.active_user_sockets['synthetic-one'].sid == newer.client.get_sid()
            await newer.call('join_queue', {})
            await newer.receive('queue_joined')
        finally:
            release.set()
            if old_attempt is not None:
                await asyncio.gather(old_attempt, return_exceptions=True)
            await asyncio.gather(older.client.disconnect(), newer.client.disconnect())


@pytest.mark.unit
@pytest.mark.asyncio
async def test_disconnect_pointer_clear_is_conditional(monkeypatch):
    from websocket import socket_handlers as handlers

    update = AsyncMock()
    collection = SimpleNamespace(update_one=update)
    monkeypatch.setattr(handlers, 'get_guests_collection', lambda: collection)
    await handlers.set_current_session_id('a', True, None, expected_session_id='old-match')
    query, changes = update.await_args.args
    assert query == {'guest_id': 'a', 'currentSessionId': 'old-match'}
    assert changes['$set']['currentSessionId'] is None


@pytest.mark.asyncio
async def test_replacement_transfers_private_room_routing(monkeypatch):
    async with isolated_server(monkeypatch, enabled=False) as (address, _, _, auth):
        import server
        from websocket import socket_handlers as handlers

        rooms = handlers.room_service
        monkeypatch.setattr(rooms, 'active_rooms', {})
        monkeypatch.setattr(rooms, 'player_rooms', {})
        monkeypatch.setattr(handlers.premium_service, 'check_premium_status', AsyncMock(return_value=(True, None, None)))
        older, newer, partner = Actor(), Actor(), Actor()
        token = auth.create_token('synthetic-one', is_guest=True)
        try:
            await asyncio.gather(*(actor.connect(address) for actor in (older, newer, partner)))
            await older.authenticate(token)
            await partner.authenticate(auth.create_token('synthetic-two', is_guest=True))
            await older.call('create_room')
            room = await older.receive('room_created')
            await partner.call('join_room', {'code': room['code']})
            await older.receive('room_updated')
            await partner.receive('room_updated')
            await newer.authenticate(token)
            await newer.authenticate(token)

            socket_room = f"room_{room['code']}"
            assert socket_room not in server.sio.rooms(older.client.get_sid())
            assert socket_room in server.sio.rooms(newer.client.get_sid())
            await older.call('leave_room')
            assert rooms.get_player_room_code('synthetic-one') == room['code']
            await partner.call('leave_room')
            assert (await newer.receive('room_updated'))['code'] == room['code']
            assert older.events['room_updated'].empty()
        finally:
            await asyncio.gather(*(actor.client.disconnect() for actor in (older, newer, partner)))


@pytest.mark.unit
def test_queue_transfer_and_scoped_match_teardown():
    from services.matching_service import MatchingQueue

    queue = MatchingQueue()
    assert queue.add_to_queue('a', {'socket_id': 'old'}) is None
    queue.update_socket_id('a', 'new')
    assert queue.get_socket_id('a') == 'new'
    match = queue.add_to_queue('b', {'socket_id': 'partner'})
    assert queue.commit_reservation(match['session_id'])
    assert match['user2']['socket_id'] == 'new'
    assert queue.end_session('a', expected_session_id=match['session_id'], expected_socket_id='old') is None
    assert queue.end_session('a', expected_session_id='earlier-session', expected_socket_id='new') is None
    assert queue.get_session('b')['session_id'] == match['session_id']
    assert queue.end_session('a', expected_session_id=match['session_id'], expected_socket_id='new')
    assert queue.end_session('a', expected_session_id=match['session_id'], expected_socket_id='new') is None


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['end_platform_session', 'process_heartbeat'])
async def test_inflight_stats_write_keeps_replacement_heartbeat(monkeypatch, method):
    from services.stats_service import StatsService

    service = StatsService()
    service._platform_heartbeats['a'] = datetime.now(timezone.utc) - timedelta(seconds=10)
    entered, release = asyncio.Event(), asyncio.Event()

    async def persist(*_):
        entered.set()
        await release.wait()

    monkeypatch.setattr(service, 'add_time_spent', AsyncMock(side_effect=persist))
    operation = asyncio.create_task(getattr(service, method)('a', True))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        service.start_platform_session('a')
        replacement = service._platform_heartbeats['a']
    finally:
        release.set()
        await asyncio.wait_for(operation, timeout=2)
    assert service._platform_heartbeats['a'] is replacement

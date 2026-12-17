import asyncio
from contextlib import asynccontextmanager
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from test_realtime_monitoring import isolated_server
from test_socket_ownership import Actor


MONGO_URL = 'mongodb://reservation-mongo:27017/raccoon_reservation_test?directConnection=true'
ACTORS = ('synthetic-one', 'synthetic-two', 'synthetic-three')


class MemoryCollection:
    def __init__(self):
        self.documents = []

    def _find(self, query):
        def matches(row, key, expected):
            if isinstance(expected, dict) and '$ne' in expected:
                return row.get(key) != expected['$ne']
            return row.get(key) == expected

        return next((row for row in self.documents if all(matches(row, key, val) for key, val in query.items())), None)

    async def find_one(self, query, projection=None):
        row = self._find(query)
        return dict(row) if row is not None else None

    async def insert_one(self, doc):
        self.documents.append(dict(doc))

    async def update_one(self, query, changes):
        row = self._find(query)
        if row is not None:
            row.update(changes.get('$set', {}))
            for name, amount in changes.get('$inc', {}).items():
                row[name] = row.get(name, 0) + amount
        return SimpleNamespace(matched_count=int(row is not None), modified_count=int(row is not None))

    async def delete_one(self, query):
        row = self._find(query)
        if row is not None:
            self.documents.remove(row)

    async def count_documents(self, query):
        return sum(all(row.get(key) == value for key, value in query.items()) for row in self.documents)


@asynccontextmanager
async def storage():
    url = os.getenv('RACCOON_RESERVATION_TEST_MONGO')
    if not url:
        yield MemoryCollection(), MemoryCollection()
        return
    assert url == MONGO_URL, 'Reservation test database must be the isolated Docker fixture'
    from motor.motor_asyncio import AsyncIOMotorClient

    client = AsyncIOMotorClient(url, serverSelectionTimeoutMS=3000)
    try:
        db = client.get_default_database()
        await db.command('ping')
        suffix = uuid4().hex
        yield db[f'actors_{suffix}'], db[f'sessions_{suffix}']
    finally:
        client.close()


@asynccontextmanager
async def realtime(monkeypatch, count=2):
    async with storage() as (accounts, sessions):
        async with isolated_server(monkeypatch, enabled=False) as (address, _, _, auth):
            import server
            from websocket import socket_handlers as handlers

            for actor_id in ACTORS:
                await accounts.insert_one({'guest_id': actor_id, 'username': actor_id, 'country_code': 'US'})
            # Attribute setters on Motor collections cannot be used for fault injection.
            actor_ops = SimpleNamespace(find_one=accounts.find_one, update_one=accounts.update_one)
            session_ops = SimpleNamespace(
                insert_one=sessions.insert_one, update_one=sessions.update_one, delete_one=sessions.delete_one
            )
            monkeypatch.setattr(handlers, 'get_guests_collection', lambda: actor_ops)
            monkeypatch.setattr(handlers, 'get_sessions_collection', lambda: session_ops)
            clients = [Actor() for _ in range(count)]
            try:
                for actor_id, client in zip(ACTORS, clients):
                    for event in ('queue_left', 'skip_failed', 'room_error', 'private_room_match_started', 'group_matching_started'):
                        inbox = client.events[event] = asyncio.Queue()
                        client.client.on(event, inbox.put_nowait)
                    await client.connect(address)
                    await client.authenticate(auth.create_token(actor_id, is_guest=True))
                yield SimpleNamespace(
                    clients=clients, accounts=accounts, sessions=sessions, actor_ops=actor_ops,
                    session_ops=session_ops, handlers=handlers, sio=server.sio,
                )
            finally:
                await asyncio.gather(*(client.client.disconnect() for client in clients))


async def join_waiting(actor):
    await actor.call('join_queue', {})
    await actor.receive('queue_joined')


async def assert_clean(context):
    assert await context.sessions.count_documents({}) == 0
    for actor_id in ACTORS:
        account = await context.accounts.find_one({'guest_id': actor_id})
        assert account.get('currentSessionId') is None
        assert not context.handlers.matching_queue.get_reservation_id(actor_id)
        assert not context.handlers.matching_queue.get_session(actor_id)


async def assert_match(context, expected_id=None):
    a, b = context.clients[:2]
    session_id = (await a.receive('match_found'))['session_id']
    assert (await b.receive('match_found'))['session_id'] == session_id
    assert expected_id is None or expected_id == session_id
    assert await context.sessions.count_documents({'session_id': session_id, 'status': 'active'}) == 1
    for actor_id in ACTORS[:2]:
        assert (await context.accounts.find_one({'guest_id': actor_id}))['currentSessionId'] == session_id
    return session_id


@pytest.mark.asyncio
async def test_concurrent_join_reserves_once_and_duplicate_restores_match(monkeypatch):
    async with realtime(monkeypatch, count=3) as ctx:
        a, b, c = ctx.clients
        entered, release = asyncio.Event(), asyncio.Event()

        async def held_insert(row):
            await ctx.sessions.insert_one(row)
            entered.set()
            await release.wait()

        ctx.session_ops.insert_one = held_insert
        await join_waiting(a)
        pending = asyncio.create_task(b.call('join_queue', {}))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            assert await ctx.sessions.count_documents({'status': 'pending'}) == 1
            assert not ctx.handlers.matching_queue.get_session(ACTORS[0])
            await asyncio.gather(a.call('join_queue', {}), b.call('join_queue', {}), join_waiting(c))
            assert await ctx.sessions.count_documents({}) == 1
        finally:
            release.set()
            await pending

        session_id = await assert_match(ctx)
        await a.call('join_queue', {})
        assert (await a.receive('match_found'))['session_id'] == session_id
        assert b.events['session_ended'].empty()
        assert c.events['match_found'].empty()
        assert await ctx.sessions.count_documents({}) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['insert', 'insert_ack', 'partial', 'no_match', 'activation_ack'])
async def test_storage_failure_rolls_back_and_allows_another_match(monkeypatch, fault):
    async with realtime(monkeypatch) as ctx:
        a, b = ctx.clients
        failed = False

        async def insert(row):
            nonlocal failed
            if fault == 'insert' and not failed:
                failed = True
                raise RuntimeError('injected insert failure')
            await ctx.sessions.insert_one(row)
            if fault == 'insert_ack' and not failed:
                failed = True
                raise RuntimeError('injected lost insert acknowledgement')

        async def update_actor(query, update):
            nonlocal failed
            new_id = update['$set']['currentSessionId']
            if fault in ('partial', 'no_match') and new_id and query['guest_id'] == ACTORS[1] and not failed:
                failed = True
                if fault == 'no_match':
                    return SimpleNamespace(matched_count=0)
                await ctx.accounts.update_one(query, update)
                raise RuntimeError('injected ambiguous pointer failure')
            return await ctx.accounts.update_one(query, update)

        async def update_session(query, update):
            nonlocal failed
            outcome = await ctx.sessions.update_one(query, update)
            if fault == 'activation_ack' and update['$set']['status'] == 'active' and not failed:
                failed = True
                raise RuntimeError('injected lost activation acknowledgement')
            return outcome

        ctx.session_ops.insert_one = insert
        ctx.session_ops.update_one = update_session
        ctx.actor_ops.update_one = update_actor
        await join_waiting(a)
        await b.call('join_queue', {})
        assert failed
        assert (await b.receive('error'))['message'] == 'Failed to join queue'
        await b.receive('queue_left')
        await assert_clean(ctx)
        assert ctx.handlers.matching_queue.is_user_in_queue(ACTORS[0])
        assert not ctx.handlers.matching_queue.is_user_in_queue(ACTORS[1])
        await b.call('join_queue', {})
        await assert_match(ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['cancel', 'disconnect'])
async def test_cancel_during_storage_preserves_eligible_waiter(monkeypatch, action):
    async with realtime(monkeypatch) as ctx:
        a, b = ctx.clients
        entered, release, disconnected, compensated = (asyncio.Event() for _ in range(4))

        async def hold(row):
            await ctx.sessions.insert_one(row)
            entered.set()
            await release.wait()

        async def record_delete(query):
            result = await ctx.sessions.delete_one(query)
            compensated.set()
            return result

        async def record_disconnect(*_):
            disconnected.set()

        ctx.session_ops.insert_one = hold
        ctx.session_ops.delete_one = record_delete
        ctx.handlers.stats_service.persist_disconnect_stats.side_effect = record_disconnect
        await join_waiting(a)
        if action == 'disconnect':
            await b.client.emit('join_queue', {})
            pending = None
        else:
            pending = asyncio.create_task(b.call('join_queue', {}))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            if action == 'disconnect':
                await b.client.disconnect()
                await asyncio.wait_for(disconnected.wait(), 3)
            else:
                await b.call('leave_queue')
                assert (await b.receive('queue_left'))['was_in_queue']
        finally:
            release.set()
            if pending is not None:
                await pending
        await asyncio.wait_for(compensated.wait(), 3)
        if action == 'disconnect':
            # Disconnect has no client ACK for the original join handler.
            async with asyncio.timeout(3):
                while ctx.handlers.matching_queue.get_reservation_id(ACTORS[1]):
                    await asyncio.sleep(0)
        await assert_clean(ctx)
        assert ctx.handlers.matching_queue.is_user_in_queue(ACTORS[0])
        assert a.events['match_found'].empty()


@pytest.mark.asyncio
async def test_rollback_waits_for_other_pointer_write_to_settle(monkeypatch):
    async with realtime(monkeypatch) as ctx:
        a, b = ctx.clients
        rejected, release = asyncio.Event(), asyncio.Event()

        async def update_actor(query, changes):
            if changes['$set']['currentSessionId'] is not None:
                if query['guest_id'] == ACTORS[1]:
                    rejected.set()
                    raise RuntimeError('injected first pointer failure')
                await release.wait()
            return await ctx.accounts.update_one(query, changes)

        ctx.actor_ops.update_one = update_actor
        await join_waiting(a)
        pending = asyncio.create_task(b.call('join_queue', {}))
        try:
            await asyncio.wait_for(rejected.wait(), 3)
            assert await ctx.sessions.count_documents({'status': 'pending'}) == 1
            assert ctx.handlers.matching_queue.get_reservation_id(ACTORS[0])
        finally:
            release.set()
            await pending
        await assert_clean(ctx)


@pytest.mark.asyncio
async def test_notification_failure_keeps_commit_and_recovers_same_id(monkeypatch):
    async with realtime(monkeypatch) as ctx:
        a, b = ctx.clients
        original_emit = ctx.sio.emit
        b_sid = b.client.get_sid()
        failures = 0

        async def emit(event, payload, *, room=None):
            nonlocal failures
            if event == 'match_found' and room == b_sid:
                failures += 1
                raise RuntimeError('injected notification failure')
            await original_emit(event, payload, room=room)

        monkeypatch.setattr(ctx.sio, 'emit', emit)
        await join_waiting(a)
        await b.call('join_queue', {})
        session_id = (await a.receive('match_found'))['session_id']
        assert failures == 2
        await b.call('rejoin_session', {'context_type': 'match'})
        assert (await b.receive('session_restored'))['session_id'] == session_id
        assert await ctx.sessions.count_documents({'session_id': session_id, 'status': 'active'}) == 1
        for actor_id in ACTORS[:2]:
            assert (await ctx.accounts.find_one({'guest_id': actor_id}))['currentSessionId'] == session_id


@pytest.mark.asyncio
async def test_replacement_during_activation_invalidates_old_reservation(monkeypatch):
    async with realtime(monkeypatch, count=3) as ctx:
        a, b, replacement = ctx.clients
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold_activation(query, update):
            result = await ctx.sessions.update_one(query, update)
            if update['$set'].get('status') == 'active':
                entered.set()
                await release.wait()
            return result

        ctx.session_ops.update_one = hold_activation
        await join_waiting(a)
        pending = asyncio.create_task(b.call('join_queue', {}))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            assert await ctx.sessions.count_documents({'status': 'active'}) == 1
            await replacement.authenticate(ctx.handlers.AuthService.create_token(ACTORS[1], is_guest=True))
        finally:
            release.set()
            await pending
        await assert_clean(ctx)
        assert a.events['match_found'].empty()
        assert b.events['match_found'].empty()
        assert replacement.events['match_found'].empty()


@pytest.mark.asyncio
async def test_old_rollback_preserves_newer_durable_pointer(monkeypatch):
    async with realtime(monkeypatch) as ctx:
        a, b = ctx.clients

        async def fail_activation(_query, _update):
            await ctx.accounts.update_one({'guest_id': ACTORS[0]}, {'$set': {'currentSessionId': 'newer-session'}})
            raise RuntimeError('injected concurrent pointer replacement')

        ctx.session_ops.update_one = fail_activation
        await join_waiting(a)
        await b.call('join_queue', {})
        assert await ctx.sessions.count_documents({}) == 0
        assert (await ctx.accounts.find_one({'guest_id': ACTORS[0]}))['currentSessionId'] == 'newer-session'
        assert (await ctx.accounts.find_one({'guest_id': ACTORS[1]})).get('currentSessionId') is None
        assert not ctx.handlers.matching_queue.get_reservation_id(ACTORS[0])


@pytest.mark.asyncio
async def test_late_skip_write_error_cannot_end_a_newer_match(monkeypatch):
    async with realtime(monkeypatch, count=3) as ctx:
        a, b, c = ctx.clients
        await join_waiting(a)
        await b.call('join_queue', {})
        old_id = await assert_match(ctx)
        ended, release = asyncio.Event(), asyncio.Event()

        async def end_old_session(query, update):
            result = await ctx.sessions.update_one(query, update)
            if update['$set'].get('end_reason') == 'skipped':
                ended.set()
                await release.wait()
                raise RuntimeError('injected lost ending acknowledgement')
            return result

        ctx.session_ops.update_one = end_old_session
        old_skip = asyncio.create_task(a.call('skip_match'))
        try:
            await asyncio.wait_for(ended.wait(), 3)
            await join_waiting(a)
            await c.call('join_queue', {})
            new_id = (await a.receive('match_found'))['session_id']
            assert (await c.receive('match_found'))['session_id'] == new_id
            assert old_id != new_id
        finally:
            release.set()
            await old_skip
        assert a.events['skip_failed'].empty()
        assert ctx.handlers.matching_queue.get_session(ACTORS[0])['session_id'] == new_id
        assert (await ctx.accounts.find_one({'guest_id': ACTORS[0]}))['currentSessionId'] == new_id
        assert await ctx.sessions.count_documents({'status': 'active'}) == 1


@pytest.mark.asyncio
async def test_room_reservation_restores_waiting_after_failure_and_retry_is_idempotent(monkeypatch):
    async with realtime(monkeypatch) as ctx:
        a, b = ctx.clients
        rooms = ctx.handlers.room_service
        monkeypatch.setattr(rooms, 'get_player_room', lambda user: rooms.get_room(rooms.get_player_room_code(user)))
        monkeypatch.setattr(rooms, 'active_rooms', {})
        monkeypatch.setattr(rooms, 'player_rooms', {})
        monkeypatch.setattr(ctx.handlers.premium_service, 'check_premium_status', AsyncMock(return_value=(True, None, None)))
        ctx.session_ops.insert_one = AsyncMock(side_effect=RuntimeError('injected room insert failure'))

        await a.call('create_room')
        room_code = (await a.receive('room_created'))['code']
        await b.call('join_room', {'code': room_code})
        await a.receive('room_updated')
        await a.call('start_group_matching')
        assert (await a.receive('room_updated'))['status'] == 'waiting'
        await assert_clean(ctx)

        ctx.session_ops.insert_one = ctx.sessions.insert_one
        await a.call('start_group_matching')
        session_id = (await a.receive('private_room_match_started'))['session_id']
        assert (await b.receive('private_room_match_started'))['session_id'] == session_id
        await a.call('start_group_matching')
        assert (await a.receive('private_room_match_started'))['session_id'] == session_id
        assert await ctx.sessions.count_documents({'status': 'active'}) == 1


@pytest.mark.unit
def test_stale_reservation_cannot_remove_newer_match_or_room_claim():
    from services.matching_service import MatchingQueue

    queue = MatchingQueue()
    actor_a = {'user_id': 'a', 'socket_id': 'sid-a'}
    actor_b = {'user_id': 'b', 'socket_id': 'sid-b'}
    old_id = queue.create_direct_session(actor_a, actor_b)['session_id']
    assert queue.create_direct_session(actor_a, actor_b) is None
    assert not queue.cancel_reservation('a', 'old-sid', session_id=old_id)
    queue.rollback_reservation(old_id, set())
    new_id = queue.create_direct_session(actor_a, actor_b)['session_id']
    assert not queue.cancel_reservation('a', 'sid-a', session_id=old_id)
    assert queue.commit_reservation(new_id)
    queue.rollback_reservation(old_id, {'a', 'b'})
    assert queue.get_session('a')['session_id'] == new_id
    assert queue.get_session('b')['session_id'] == new_id

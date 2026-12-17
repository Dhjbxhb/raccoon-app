import asyncio
from datetime import datetime, timedelta, timezone
import json
from statistics import median
from time import perf_counter
from unittest.mock import AsyncMock

import pytest

from test_match_reservations import ACTORS, assert_match, join_waiting, realtime


def use_real_stats(monkeypatch, ctx):
    from services import stats_service as stats_module

    stats = stats_module.StatsService()
    monkeypatch.setattr(ctx.handlers, 'stats_service', stats)
    monkeypatch.setattr(stats_module, 'get_guests_collection', lambda: ctx.actor_ops)
    stats._platform_heartbeats[ACTORS[0]] = datetime.now(timezone.utc) - timedelta(seconds=5)
    return stats


def track_disconnect(monkeypatch, ctx):
    callback = ctx.sio.handlers['/']['disconnect']
    sid = ctx.clients[0].client.get_sid()
    finished = asyncio.Event()

    async def observed(socket_id):
        try:
            await callback(socket_id)
        finally:
            if socket_id == sid:
                finished.set()

    monkeypatch.setitem(ctx.sio.handlers['/'], 'disconnect', observed)
    return callback, sid, finished


@pytest.mark.asyncio
@pytest.mark.parametrize('delay', [0.0, 0.2])
async def test_disconnect_timings(monkeypatch, delay):
    samples = []
    for _ in range(5):
        with monkeypatch.context() as isolated:
            async with realtime(isolated) as ctx:
                a, b = ctx.clients
                use_real_stats(isolated, ctx)
                await join_waiting(a)
                await b.call('join_queue', {})
                session_id = await assert_match(ctx)
                queue = ctx.handlers.matching_queue
                end_session = queue.end_session
                disconnect = ctx.sio.handlers['/']['disconnect']
                sid = a.client.get_sid()
                finished = asyncio.Event()
                local_finished = None

                def observe_cleanup(user_id, *args, **kwargs):
                    nonlocal local_finished
                    result = end_session(user_id, *args, **kwargs)
                    if result and user_id == ACTORS[0]:
                        local_finished = perf_counter()
                    return result

                async def write_stats(query, update):
                    if query.get('guest_id') == ACTORS[0] and '$inc' in update:
                        await asyncio.sleep(delay)
                    return await ctx.accounts.update_one(query, update)

                async def observe_disconnect(socket_id):
                    try:
                        await disconnect(socket_id)
                    finally:
                        if socket_id == sid:
                            finished.set()

                isolated.setattr(queue, 'end_session', observe_cleanup)
                isolated.setitem(ctx.sio.handlers['/'], 'disconnect', observe_disconnect)
                ctx.actor_ops.update_one = write_stats
                started = perf_counter()
                await a.client.disconnect()
                await b.receive('partner_disconnected')
                notified = perf_counter()
                assert local_finished is not None
                await asyncio.wait_for(finished.wait(), 3)
                assert (await ctx.sessions.find_one({'session_id': session_id}))['status'] == 'ended'
                samples.append({
                    'local_ms': round((local_finished - started) * 1000, 3),
                    'notify_ms': round((notified - started) * 1000, 3),
                })
    print(json.dumps({
        'injected_stats_delay_ms': delay * 1000,
        'samples': samples,
        'median_local_ms': median(row['local_ms'] for row in samples),
        'median_notification_ms': median(row['notify_ms'] for row in samples),
    }))


@pytest.mark.asyncio
@pytest.mark.parametrize('applied', [False, True])
async def test_stats_failure_does_not_block_required_writes_or_retry_increment(monkeypatch, caplog, applied):
    async with realtime(monkeypatch) as ctx:
        a, b = ctx.clients
        use_real_stats(monkeypatch, ctx)
        await join_waiting(a)
        await b.call('join_queue', {})
        session_id = await assert_match(ctx)
        duplicate, sid, finished = track_disconnect(monkeypatch, ctx)
        attempted = []
        finalizations = []

        async def write_actor(query, update):
            if query.get('guest_id') == ACTORS[0] and '$inc' in update:
                attempted.append(update['$inc'])
                if applied:
                    await ctx.accounts.update_one(query, update)
                raise RuntimeError('Injected disconnect statistics failure')
            return await ctx.accounts.update_one(query, update)

        async def write_session(query, update):
            if update['$set'].get('end_reason') == 'disconnected':
                finalizations.append(dict(update['$set']))
                if len(finalizations) == 1:
                    raise RuntimeError('Injected transient finalization failure')
            return await ctx.sessions.update_one(query, update)

        ctx.actor_ops.update_one = write_actor
        ctx.session_ops.update_one = write_session
        await a.client.disconnect()
        await b.receive('session_ended')
        await b.receive('partner_disconnected')
        await duplicate(sid)
        await asyncio.wait_for(finished.wait(), 3)
        await duplicate(sid)

        session = await ctx.sessions.find_one({'session_id': session_id})
        assert session['status'] == 'ended' and session['end_reason'] == 'disconnected'
        assert len(finalizations) == 2 and finalizations[0] == finalizations[1]
        departing, partner = [await ctx.accounts.find_one({'guest_id': user}) for user in ACTORS[:2]]
        assert departing.get('currentSessionId') is None and partner.get('currentSessionId') is None
        assert len(attempted) == 1 and departing.get('total_sessions', 0) == int(applied)
        assert partner['total_sessions'] == 1
        assert 'Disconnect statistics update failed' in caplog.text and session_id in caplog.text
        assert b.events['session_ended'].empty() and b.events['partner_disconnected'].empty()


@pytest.mark.asyncio
async def test_persistent_finalization_failure_is_bounded_and_reports_recovery_context(monkeypatch, caplog):
    async with realtime(monkeypatch) as ctx:
        a, b = ctx.clients
        use_real_stats(monkeypatch, ctx)
        await join_waiting(a)
        await b.call('join_queue', {})
        session_id = await assert_match(ctx)
        _, _, finished = track_disconnect(monkeypatch, ctx)
        finalization = AsyncMock(side_effect=RuntimeError('Injected ongoing session write failure'))
        ctx.session_ops.update_one = finalization
        await a.client.disconnect()
        await b.receive('session_ended')
        await b.receive('partner_disconnected')
        await asyncio.wait_for(finished.wait(), 3)

        assert finalization.await_count == 2
        assert f'session_id={session_id}' in caplog.text and 'ended_at=' in caplog.text
        session = await ctx.sessions.find_one({'session_id': session_id})
        ended_side = 'user1' if session['user1_id'] == ACTORS[0] else 'user2'
        assert f'ended_side={ended_side}' in caplog.text
        assert 'Disconnect session finalization failed' in caplog.text
        assert not ctx.handlers.matching_queue.get_session(ACTORS[0])
        assert session['status'] == 'active'
        for actor_id in ACTORS[:2]:
            assert (await ctx.accounts.find_one({'guest_id': actor_id})).get('currentSessionId') is None


@pytest.mark.asyncio
async def test_partner_can_rematch_while_old_stats_and_pointer_writes_are_pending(monkeypatch):
    async with realtime(monkeypatch, count=3) as ctx:
        a, b, c = ctx.clients
        stats = use_real_stats(monkeypatch, ctx)
        await join_waiting(a)
        await b.call('join_queue', {})
        old_id = await assert_match(ctx)
        _, _, finished = track_disconnect(monkeypatch, ctx)
        stats_entered, pointer_entered, release = (asyncio.Event() for _ in range(3))

        async def write_actor(query, update):
            is_departing_stats = query.get('guest_id') == ACTORS[0] and '$inc' in update
            is_partner_clear = query.get('guest_id') == ACTORS[1] and query.get('currentSessionId') == old_id
            if is_departing_stats:
                stats_entered.set()
                await release.wait()
            elif is_partner_clear and not pointer_entered.is_set():
                pointer_entered.set()
                await release.wait()
            return await ctx.accounts.update_one(query, update)

        ctx.actor_ops.update_one = write_actor
        try:
            await a.client.disconnect()
            await asyncio.wait_for(asyncio.gather(stats_entered.wait(), pointer_entered.wait()), 3)
            assert not ctx.handlers.matching_queue.get_session(ACTORS[1])
            await b.receive('session_ended')
            await b.receive('partner_disconnected')
            await join_waiting(b)
            await c.call('join_queue', {})
            new_id = (await b.receive('match_found'))['session_id']
            assert new_id != old_id and (await c.receive('match_found'))['session_id'] == new_id
            new_tracker = stats._active_sessions[ACTORS[1]]
        finally:
            release.set()
            await asyncio.wait_for(finished.wait(), 3)

        assert stats._active_sessions[ACTORS[1]] is new_tracker
        assert ctx.handlers.matching_queue.get_session(ACTORS[1])['session_id'] == new_id
        assert (await ctx.accounts.find_one({'guest_id': ACTORS[1]}))['currentSessionId'] == new_id
        assert (await ctx.sessions.find_one({'session_id': old_id}))['status'] == 'ended'
        assert b.events['partner_disconnected'].empty()


@pytest.mark.asyncio
async def test_shutdown_drains_pending_disconnect_after_transport_task_cancels(monkeypatch):
    import server

    manager = realtime(monkeypatch)
    ctx = await manager.__aenter__()
    shutdown = None
    pending = None
    entered, draining, release, closed = (asyncio.Event() for _ in range(4))
    try:
        a, b = ctx.clients
        use_real_stats(monkeypatch, ctx)
        await join_waiting(a)
        await b.call('join_queue', {})
        session_id = await assert_match(ctx)

        async def write_actor(query, update):
            if query.get('guest_id') == ACTORS[0] and '$inc' in update:
                entered.set()
                await release.wait()
            return await ctx.accounts.update_one(query, update)

        socket_shutdown = ctx.sio.shutdown

        async def record_socket_shutdown():
            await socket_shutdown()
            draining.set()

        async def check_close():
            departing = await ctx.accounts.find_one({'guest_id': ACTORS[0]})
            session = await ctx.sessions.find_one({'session_id': session_id})
            assert departing['total_sessions'] == 1
            assert departing.get('currentSessionId') is None and session['status'] == 'ended'
            closed.set()

        monkeypatch.setattr(ctx.sio, 'shutdown', record_socket_shutdown)
        monkeypatch.setattr(server.DatabaseService, 'close_db', AsyncMock(side_effect=check_close))
        ctx.actor_ops.update_one = write_actor
        pending = asyncio.create_task(ctx.sio.handlers['/']['disconnect'](a.client.get_sid()))
        await asyncio.wait_for(entered.wait(), 3)
        await b.receive('partner_disconnected')
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending

        shutdown = asyncio.create_task(manager.__aexit__(None, None, None))
        await asyncio.wait_for(draining.wait(), 3)
        assert not closed.is_set()
    finally:
        release.set()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        if shutdown is None:
            await manager.__aexit__(None, None, None)
        else:
            await asyncio.wait_for(shutdown, 5)
    assert closed.is_set()


@pytest.mark.asyncio
async def test_room_disconnect_releases_presence_and_game(monkeypatch):
    async with realtime(monkeypatch) as ctx:
        from services.uno_service import uno_service

        a, b = ctx.clients
        rooms = ctx.handlers.room_service
        monkeypatch.setattr(rooms, 'get_player_room', lambda user: rooms.get_room(rooms.get_player_room_code(user)))
        monkeypatch.setattr(rooms, 'active_rooms', {})
        monkeypatch.setattr(rooms, 'player_rooms', {})
        monkeypatch.setattr(ctx.handlers.premium_service, 'check_premium_status', AsyncMock(return_value=(True, None, None)))
        inbox = b.events['player_left'] = asyncio.Queue()
        b.client.on('player_left', inbox.put_nowait)
        game_ended = b.events['room_game_ended'] = asyncio.Queue()
        b.client.on('room_game_ended', game_ended.put_nowait)

        await a.call('create_room')
        room = await a.receive('room_created')
        await b.call('join_room', {'code': room['code']})
        await b.receive('room_updated')
        assert rooms.start_room_game(room['code'], 'uno', ACTORS[0])['success']
        uno_service.create_game(room['room_id'], *ACTORS[:2])
        await a.client.disconnect()
        assert (await b.receive('player_left'))['player_id'] == ACTORS[0]
        state = await b.receive('room_updated')
        assert state['status'] == 'waiting' and state['player_count'] == 1
        assert (await b.receive('room_game_ended')) == state
        assert not rooms.get_player_room_code(ACTORS[0])
        assert not uno_service.get_game(room['room_id'])

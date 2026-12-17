import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest

from test_match_reservations import ACTORS, assert_match, join_waiting, realtime


@asynccontextmanager
async def uno_realtime(monkeypatch, *, count=2, matched=True):
    from services import stats_service as stats_module
    from services.uno_service import uno_service

    async with realtime(monkeypatch, count=count) as ctx:
        monkeypatch.setattr(uno_service, 'active_games', {})
        monkeypatch.setattr(uno_service, 'uno_called', {})
        monkeypatch.setattr(ctx.handlers, 'stats_service', stats_module.StatsService())
        monkeypatch.setattr(stats_module, 'get_guests_collection', lambda: ctx.actor_ops)
        premium = AsyncMock(return_value=(True, None, None))
        monkeypatch.setattr(ctx.handlers.premium_service, 'check_premium_status', premium)
        for client in ctx.clients:
            for event in ('uno_game_started', 'uno_error', 'premium_required', 'game_closed',
                          'room_game_started', 'room_game_ended', 'feud_error'):
                inbox = client.events[event] = asyncio.Queue()
                client.client.on(event, inbox.put_nowait)
        session_id = None
        if matched:
            a, b = ctx.clients[:2]
            await join_waiting(a)
            await b.call('join_queue', {})
            session_id = await assert_match(ctx)
        yield ctx, uno_service, session_id, premium


async def counts(ctx):
    accounts = [await ctx.accounts.find_one({'guest_id': actor}) for actor in ACTORS[:2]]
    return [account.get('games_played', 0) for account in accounts]


async def receive_deal(a, b, session_id):
    left = (await a.receive('uno_game_started'))['game_state']
    right = (await b.receive('uno_game_started'))['game_state']
    assert left['session_id'] == right['session_id'] == session_id
    assert left['game_id'] == right['game_id']
    assert left['opponent_id'] == ACTORS[1] and right['opponent_id'] == ACTORS[0]
    assert len(left['my_hand']) == len(right['my_hand']) == 7
    assert {card['id'] for card in left['my_hand']}.isdisjoint(card['id'] for card in right['my_hand'])
    return left['game_id']


@pytest.mark.asyncio
async def test_two_players_start_simultaneously_once_then_can_start_again(monkeypatch):
    async with uno_realtime(monkeypatch) as (ctx, engine, session_id, premium):
        a, b = ctx.clients
        ready, release = asyncio.Event(), asyncio.Event()

        async def synchronize(*_):
            if premium.await_count == 2:
                ready.set()
            await release.wait()
            return True, None, None

        premium.side_effect = synchronize
        create = Mock(wraps=engine.create_game)
        monkeypatch.setattr(engine, 'create_game', create)
        starts = asyncio.gather(a.call('start_uno_game'), b.call('start_uno_game'))
        try:
            await asyncio.wait_for(ready.wait(), 3)
        finally:
            release.set()
            await starts
        first = await receive_deal(a, b, session_id)
        await asyncio.gather(a.call('start_uno_game'), a.call('start_uno_game'), b.call('start_uno_game'))
        assert create.call_count == 1 and await counts(ctx) == [1, 1]
        assert a.events['uno_game_started'].empty() and b.events['uno_game_started'].empty()

        await a.call('end_current_game')
        await a.receive('game_closed')
        await b.receive('game_closed')
        assert ctx.handlers.matching_queue.get_session(ACTORS[0])['session_id'] == session_id
        await b.call('start_uno_game')
        assert await receive_deal(a, b, session_id) != first
        assert create.call_count == 2 and await counts(ctx) == [2, 2]


@pytest.mark.asyncio
async def test_failed_deal_has_no_effect_and_retry_succeeds(monkeypatch):
    from services import uno_service as module

    async with uno_realtime(monkeypatch) as (ctx, engine, session_id, _):
        a, b = ctx.clients
        make_deck = module.create_uno_deck
        monkeypatch.setattr(module, 'create_uno_deck', Mock(side_effect=RuntimeError('Synthetic deal failure')))
        await a.call('start_uno_game')
        assert (await a.receive('uno_error'))['message'] == 'Failed to start game'
        assert engine.get_game(session_id) is None and await counts(ctx) == [0, 0]
        assert b.events['uno_game_started'].empty()

        monkeypatch.setattr(module, 'create_uno_deck', make_deck)
        await a.call('start_uno_game')
        await receive_deal(a, b, session_id)
        assert await counts(ctx) == [1, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['disconnect', 'rematch', 'end_and_restart'])
async def test_stale_authorization_cannot_deal_after_context_changes(monkeypatch, action):
    async with uno_realtime(monkeypatch, count=3) as (ctx, engine, first_id, premium):
        a, b, c = ctx.clients
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(*_):
            if not entered.is_set():
                entered.set()
                await release.wait()
            return True, None, None

        premium.side_effect = delayed
        pending = None
        done = asyncio.Event()
        if action == 'disconnect':
            registered = ctx.sio.handlers['/']
            handler = registered['start_uno_game']

            async def tracked(sid):
                try:
                    await handler(sid)
                finally:
                    done.set()

            monkeypatch.setitem(registered, 'start_uno_game', tracked)
            await a.client.emit('start_uno_game')
        else:
            pending = asyncio.create_task(a.call('start_uno_game'))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            if action == 'disconnect':
                await a.client.disconnect()
                await b.receive('partner_disconnected')
            elif action == 'rematch':
                await a.call('skip_match')
                await join_waiting(a)
                await c.call('join_queue', {})
                newer = (await a.receive('match_found'))['session_id']
                assert newer != first_id
            else:
                await b.call('start_uno_game')
                first_game = await receive_deal(a, b, first_id)
                await b.call('end_current_game')
                await a.receive('game_closed')
                await b.receive('game_closed')
                await b.call('start_uno_game')
                newer_game = await receive_deal(a, b, first_id)
                assert newer_game != first_game
        finally:
            release.set()
            if pending is not None:
                await pending
            else:
                await asyncio.wait_for(done.wait(), 3)
        if action == 'end_and_restart':
            assert engine.get_game(first_id)['game_id'] == newer_game
            assert await counts(ctx) == [2, 2]
        else:
            assert engine.get_game(first_id) is None and await counts(ctx) == [0, 0]
            if action == 'rematch':
                assert engine.get_game(newer) is None
        assert b.events['uno_game_started'].empty()


@pytest.mark.asyncio
async def test_stats_acknowledgment_failure_does_not_retry_or_redeal(monkeypatch):
    async with uno_realtime(monkeypatch) as (ctx, engine, session_id, _):
        a, b = ctx.clients
        calls = []

        async def update_actor(query, changes):
            result = await ctx.accounts.update_one(query, changes)
            if '$inc' in changes and 'games_played' in changes['$inc']:
                calls.append(query['guest_id'])
                if query['guest_id'] == ACTORS[0]:
                    raise RuntimeError('Synthetic lost acknowledgment')
            return result

        ctx.actor_ops.update_one = update_actor
        await a.call('start_uno_game')
        game_id = await receive_deal(a, b, session_id)
        await a.call('start_uno_game')
        assert sorted(calls) == sorted(ACTORS[:2])
        assert engine.get_game(session_id)['game_id'] == game_id and await counts(ctx) == [1, 1]
        assert a.events['uno_game_started'].empty()


@pytest.mark.asyncio
async def test_pending_competing_match_start_blocks_uno_without_uno_stats(monkeypatch):
    async with uno_realtime(monkeypatch) as (ctx, engine, session_id, _):
        a, b = ctx.clients
        entered, release = asyncio.Event(), asyncio.Event()
        monkeypatch.setattr(ctx.handlers.premium_guard, 'validate_game_access', AsyncMock(return_value=(True, None)))
        original = ctx.handlers.stats_service.increment_games_played

        async def paused(*args):
            entered.set()
            await release.wait()
            return await original(*args)

        monkeypatch.setattr(ctx.handlers.stats_service, 'increment_games_played', paused)
        feud = asyncio.create_task(a.call('start_feud_game'))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await b.call('start_uno_game')
            assert (await b.receive('uno_error'))['message'] == 'Another game is already starting or active'
            assert engine.get_game(session_id) is None and await counts(ctx) == [0, 0]
        finally:
            release.set()
            await feud
        assert engine.get_game(session_id) is None and await counts(ctx) == [1, 1]


@pytest.mark.asyncio
async def test_ambiguous_delivery_stays_once_per_socket_and_replacement_gets_same_game(monkeypatch):
    async with uno_realtime(monkeypatch, count=3) as (ctx, engine, session_id, _):
        a, b, replacement = ctx.clients
        original_emit = ctx.sio.emit
        b_sid = b.client.get_sid()
        attempted = []

        async def emit(event, payload, *, room=None):
            if event == 'uno_game_started' and room == b_sid:
                attempted.append(payload['game_state']['game_id'])
                raise RuntimeError('Synthetic ambiguous delivery')
            await original_emit(event, payload, room=room)

        monkeypatch.setattr(ctx.sio, 'emit', emit)
        await a.call('start_uno_game')
        game_id = (await a.receive('uno_game_started'))['game_state']['game_id']
        await b.call('start_uno_game')
        assert attempted == [game_id]

        await replacement.authenticate(ctx.handlers.AuthService.create_token(ACTORS[1], is_guest=True))
        await replacement.call('start_uno_game')
        restored = (await replacement.receive('uno_game_started'))['game_state']
        assert restored['game_id'] == engine.get_game(session_id)['game_id'] == game_id
        assert restored['opponent_id'] == ACTORS[0] and len(restored['my_hand']) == 7
        assert a.events['uno_game_started'].empty() and await counts(ctx) == [1, 1]


@pytest.mark.asyncio
async def test_room_checks_permission_before_publish_and_duplicate_keeps_same_deal(monkeypatch):
    async with uno_realtime(monkeypatch, matched=False) as (ctx, engine, _, premium):
        a, b = ctx.clients
        rooms = ctx.handlers.room_service
        monkeypatch.setattr(rooms, 'get_player_room', lambda user: rooms.get_room(rooms.get_player_room_code(user)))
        monkeypatch.setattr(rooms, 'active_rooms', {})
        monkeypatch.setattr(rooms, 'player_rooms', {})
        await a.call('create_room')
        room = await a.receive('room_created')
        await b.call('join_room', {'code': room['code']})
        await a.receive('room_updated')
        await b.call('start_room_game', {'game_type': 'uno'})
        assert (await b.receive('room_error'))['message'] == 'Only room creator can start games'

        premium.return_value = (False, None, None)
        await a.call('start_room_game', {'game_type': 'uno'})
        await a.receive('premium_required')
        assert a.events['room_game_started'].empty()
        assert rooms.get_room(room['code'])['status'] == 'waiting'

        premium.return_value = (True, None, None)
        await asyncio.gather(*(a.call('start_room_game', {'game_type': 'uno'}) for _ in range(2)))
        first = await receive_deal(a, b, room['room_id'])
        await a.receive('room_game_started')
        await b.receive('room_game_started')
        await a.call('start_room_game', {'game_type': 'feud'})
        assert (await a.receive('room_error'))['message'] == 'UNO is already active'
        assert a.events['room_game_started'].empty() and b.events['room_game_started'].empty()
        assert a.events['uno_game_started'].empty() and b.events['uno_game_started'].empty()
        assert await counts(ctx) == [0, 0]

        await a.call('end_room_game')
        await a.receive('room_game_ended')
        assert engine.get_game(room['room_id']) is None
        await a.call('start_room_game', {'game_type': 'uno'})
        assert await receive_deal(a, b, room['room_id']) != first

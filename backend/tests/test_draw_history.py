import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from services import draw_game_service as drawing
from test_match_reservations import ACTORS, assert_match, join_waiting, realtime
from test_socket_ownership import Actor


PLAYERS = [{'user_id': actor_id, 'username': actor_id} for actor_id in ACTORS[:2]]
STROKE = {'points': [[10.5, 20], [13.5, 23]], 'color': '#3b82f6', 'width': 8, 'tool': 'pen'}
DRAW_EVENTS = (
    'draw_game_started', 'draw_stroke_received', 'draw_error', 'draw_undo',
    'draw_canvas_cleared', 'room_game_started', 'room_game_ended', 'room_error',
)


@pytest.mark.unit
def test_canvas_keeps_only_canonical_stroke_and_snapshots_are_stable():
    engine = drawing.DrawGameService()
    drawer = engine.create_game('match', PLAYERS)['current_drawer_id']
    first = {**STROKE, 'id': 'fake-id', 'timestamp': 'fake-time', 'extra': 'x' * 100000}
    accepted = engine.add_stroke('match', drawer, first)['stroke']
    assert accepted['id'] != 'fake-id' and accepted['timestamp'] != 'fake-time'
    assert accepted == {**STROKE, 'id': accepted['id'], 'timestamp': accepted['timestamp']}
    snapshot = engine.get_player_state('match', drawer)
    assert 'canvas_lock' not in snapshot and 'canvas_points' not in snapshot
    assert engine.clear_canvas('match', drawer)['success']
    assert snapshot['canvas_data'] == [accepted]
    assert engine.get_game('match')['canvas_data'] == []


@pytest.mark.unit
@pytest.mark.parametrize('bad', [
    None,
    {**STROKE, 'points': [[0, 0]] * (drawing.MAX_POINTS_PER_STROKE + 1)},
    {**STROKE, 'points': [[0, 0], [float('nan'), 2]]},
    {**STROKE, 'points': [[0, 0], [float('inf'), 2]]},
    {**STROKE, 'points': [[0, 0], [True, 2]]},
    {**STROKE, 'points': [[0, 0, 0], [1, 1]]},
    {**STROKE, 'points': [[0, 0], [drawing.MAX_COORDINATE + 1, 1]]},
    {**STROKE, 'color': '#fff' * 300},
    {**STROKE, 'width': True},
    {**STROKE, 'tool': 'other'},
])
def test_invalid_input_cannot_mutate_history(bad):
    engine = drawing.DrawGameService()
    drawer = engine.create_game('match', PLAYERS)['current_drawer_id']
    assert engine.add_stroke('match', drawer, STROKE)['success']
    snapshot = engine.get_game('match')['canvas_data']
    assert 'error' in engine.add_stroke('match', drawer, bad)
    assert engine.get_game('match')['canvas_data'] == snapshot
    assert engine.active_games['match']['canvas_points'] == len(STROKE['points'])


@pytest.mark.unit
def test_history_budgets_reject_without_evicting_and_recover_on_clear_undo_and_new_round():
    engine = drawing.DrawGameService()
    drawer = engine.create_game('match', PLAYERS)['current_drawer_id']
    other_drawer = engine.create_game('other', PLAYERS)['current_drawer_id']
    long = {**STROKE, 'points': [[10, 20], [14, 23]] * (drawing.MAX_POINTS_PER_STROKE // 2)}
    for _ in range(drawing.MAX_POINTS_PER_CANVAS // drawing.MAX_POINTS_PER_STROKE):
        assert engine.add_stroke('match', drawer, long)['success']
    history = engine.get_game('match')['canvas_data']
    for _ in range(100):
        assert 'Canvas is full' in engine.add_stroke('match', drawer, STROKE)['error']
    assert engine.get_game('match')['canvas_data'] == history
    assert engine.add_stroke('other', other_drawer, STROKE)['success']
    assert engine.undo_stroke('match', drawer)['removed_stroke_id'] == history[-1]['id']
    assert engine.add_stroke('match', drawer, STROKE)['success']
    assert engine.clear_canvas('match', drawer)['success']

    for _ in range(drawing.MAX_STROKES_PER_CANVAS):
        assert engine.add_stroke('match', drawer, STROKE)['success']
    assert 'Canvas is full' in engine.add_stroke('match', drawer, STROKE)['error']
    engine.end_round('match')
    round_two = engine.next_round('match')
    assert round_two['game_state']['canvas_data'] == []
    assert engine.add_stroke('match', round_two['drawer_id'], STROKE)['success']
    assert engine.end_round('match')['game_state']['canvas_data'] == []
    assert engine.end_game('match')['canvas_data'] == []
    assert engine.get_game('match') is None
    assert len(engine.get_game('other')['canvas_data']) == 1


def register_draw_events(actor):
    for event in DRAW_EVENTS:
        inbox = actor.events[event] = asyncio.Queue()
        actor.client.on(event, inbox.put_nowait)


@asynccontextmanager
async def draw_realtime(monkeypatch, matched=True):
    async with realtime(monkeypatch) as ctx:
        engine = drawing.draw_game_service
        monkeypatch.setattr(engine, 'active_games', {})
        monkeypatch.setattr(ctx.handlers.premium_service, 'check_premium_status',
                            AsyncMock(return_value=(True, None, None)))
        monkeypatch.setattr(ctx.handlers.premium_guard, 'validate_game_access',
                            AsyncMock(return_value=(True, None)))
        ctx.handlers.stats_service.increment_games_played = AsyncMock()
        for actor in ctx.clients:
            register_draw_events(actor)
        if matched:
            await join_waiting(ctx.clients[0])
            await ctx.clients[1].call('join_queue', {})
            session_id = await assert_match(ctx)
            await ctx.clients[0].call('start_draw_game')
        else:
            rooms = ctx.handlers.room_service
            monkeypatch.setattr(rooms, 'active_rooms', {})
            monkeypatch.setattr(rooms, 'player_rooms', {})
            monkeypatch.setattr(rooms, 'get_player_room', lambda user: rooms.get_room(rooms.get_player_room_code(user)))
            a, b = ctx.clients
            await a.call('create_room')
            code = (await a.receive('room_created'))['code']
            await b.call('join_room', {'code': code})
            session_id = rooms.get_room(code)['room_id']
            await a.call('start_room_game', {'game_type': 'draw'})
        states = [(await actor.receive('draw_game_started'))['game_state'] for actor in ctx.clients]
        assert all(s['session_id'] == session_id for s in states)
        drawer = ctx.clients[0] if states[0]['is_drawer'] else ctx.clients[1]
        guesser = ctx.clients[1] if states[0]['is_drawer'] else ctx.clients[0]
        yield ctx, engine, session_id, drawer, guesser


@pytest.mark.asyncio
@pytest.mark.parametrize('matched', [True, False])
async def test_peers_reconnect_with_same_canvas_and_cleanup(monkeypatch, matched):
    monkeypatch.setattr(drawing, 'MAX_STROKES_PER_CANVAS', 2)
    async with draw_realtime(monkeypatch, matched) as (ctx, engine, session_id, drawer, guesser):
        for _ in range(2):
            await drawer.call('draw_stroke', {'stroke': STROKE})
            assert await drawer.receive('draw_stroke_received') == await guesser.receive('draw_stroke_received')
        await drawer.call('draw_stroke', {'stroke': STROKE})
        assert 'Canvas is full' in (await drawer.receive('draw_error'))['message']
        assert guesser.events['draw_stroke_received'].empty()
        await drawer.call('draw_undo')
        assert await drawer.receive('draw_undo') == await guesser.receive('draw_undo')
        assert len(engine.get_game(session_id)['canvas_data']) == 1

        replacement = Actor()
        register_draw_events(replacement)
        try:
            await replacement.connect(drawer.client.connection_url)
            user_id = ACTORS[ctx.clients.index(drawer)]
            await replacement.authenticate(ctx.handlers.AuthService.create_token(user_id, is_guest=True))
            await replacement.call('rejoin_session', {'context_type': 'match' if matched else 'room'})
            await replacement.receive('session_restored')
            restored = (await replacement.receive('draw_game_started'))['game_state']
            assert restored['canvas_data'] == engine.get_game(session_id)['canvas_data']
            await drawer.client.disconnect()
            assert engine.get_game(session_id) is not None
            await replacement.call('draw_clear')
            await replacement.receive('draw_canvas_cleared')
            await guesser.receive('draw_canvas_cleared')
            await replacement.call('draw_stroke', {'stroke': STROKE})
            await replacement.receive('draw_stroke_received')
            await guesser.receive('draw_stroke_received')

            if matched:
                await replacement.call('skip_match')
            else:
                await replacement.call('leave_room', {})
                await guesser.receive('room_game_ended')
            assert engine.get_game(session_id) is None
        finally:
            await replacement.client.disconnect()


@pytest.mark.asyncio
async def test_disconnected_owner_tears_down_canvas(monkeypatch):
    async with draw_realtime(monkeypatch) as (ctx, engine, session_id, drawer, guesser):
        await drawer.call('draw_stroke', {'stroke': STROKE})
        await guesser.receive('draw_stroke_received')
        await drawer.client.disconnect()
        await guesser.receive('partner_disconnected')
        assert engine.get_game(session_id) is None


@pytest.mark.asyncio
async def test_waiting_clear_cannot_modify_replacement_game(monkeypatch):
    async with draw_realtime(monkeypatch) as (ctx, engine, session_id, drawer, _):
        old = engine.active_games[session_id]
        async with old['canvas_lock']:
            clear = asyncio.create_task(drawer.call('draw_clear'))
            async with asyncio.timeout(2):
                while old['pending_canvas_changes'] == 0:
                    await asyncio.sleep(0)
            engine.end_game(session_id)
            new = engine.create_game(session_id, PLAYERS)
            assert engine.add_stroke(session_id, new['current_drawer_id'], STROKE)['success']
        await clear
        assert old['canvas_data'] == []
        assert len(engine.get_game(session_id)['canvas_data']) == 1
        assert drawer.events['draw_canvas_cleared'].empty()


@pytest.mark.asyncio
async def test_stale_room_end_cannot_remove_a_new_game(monkeypatch):
    async with draw_realtime(monkeypatch, matched=False) as (ctx, engine, session_id, drawer, _):
        read_started = asyncio.Event()
        release_read = asyncio.Event()
        find_actor = ctx.actor_ops.find_one

        async def delayed_read(*args, **kwargs):
            read_started.set()
            await release_read.wait()
            return await find_actor(*args, **kwargs)

        monkeypatch.setattr(ctx.actor_ops, 'find_one', delayed_read)
        ending = asyncio.create_task(drawer.call('end_draw_game'))
        try:
            await asyncio.wait_for(read_started.wait(), 2)
            engine.end_game(session_id)
            new = engine.create_game(session_id, PLAYERS)
            assert engine.add_stroke(session_id, new['current_drawer_id'], STROKE)['success']
        finally:
            release_read.set()
            await ending
        assert engine.get_game(session_id)['game_id'] == new['game_id']
        assert len(engine.get_game(session_id)['canvas_data']) == 1


@pytest.mark.asyncio
async def test_explicit_room_end_releases_canvas(monkeypatch):
    async with draw_realtime(monkeypatch, matched=False) as (ctx, engine, session_id, drawer, guesser):
        await drawer.call('draw_stroke', {'stroke': STROKE})
        await guesser.receive('draw_stroke_received')
        await ctx.clients[0].call('end_room_game')
        await guesser.receive('room_game_ended')
        assert engine.get_game(session_id) is None


@pytest.mark.asyncio
async def test_pending_canvas_changes_have_a_bounded_queue(monkeypatch):
    async with draw_realtime(monkeypatch) as (ctx, engine, session_id, drawer, _):
        game = engine.active_games[session_id]
        handler = ctx.sio.handlers['/']['draw_stroke']
        sid = drawer.client.get_sid()
        async with game['canvas_lock']:
            pending = [asyncio.create_task(handler(sid, {'stroke': STROKE}))
                       for _ in range(drawing.MAX_PENDING_CANVAS_CHANGES)]
            async with asyncio.timeout(2):
                while game['pending_canvas_changes'] < drawing.MAX_PENDING_CANVAS_CHANGES:
                    await asyncio.sleep(0)
            await handler(sid, {'stroke': STROKE})
            assert 'catching up' in (await drawer.receive('draw_error'))['message']
        await asyncio.gather(*pending)
        assert game['pending_canvas_changes'] == 0
        assert len(game['canvas_data']) == drawing.MAX_PENDING_CANVAS_CHANGES

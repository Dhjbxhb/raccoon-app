import asyncio

import pytest

from test_match_reservations import ACTORS, realtime


def isolate_rooms(ctx, monkeypatch):
    rooms = ctx.handlers.room_service
    monkeypatch.setattr(rooms, 'active_rooms', {})
    monkeypatch.setattr(rooms, 'player_rooms', {})
    def get_player_room(uid):
        code = rooms.get_player_room_code(uid)
        return rooms.get_room(code) if code else None

    monkeypatch.setattr(rooms, 'get_player_room', get_player_room)
    monkeypatch.setattr(ctx.handlers.feud_service, 'active_games', {})
    for actor in ctx.clients:
        actor.events['room_game_ended'] = asyncio.Queue()
        actor.client.on('room_game_ended', actor.events['room_game_ended'].put_nowait)
    return rooms


async def start_room(ctx, rooms):
    a, b = ctx.clients
    code = rooms.create_room(ACTORS[0], 'Synthetic One', True)['room']['code']
    rooms.join_room(code, ACTORS[1], 'Synthetic Two')
    assert rooms.start_room_game(code, 'feud', ACTORS[0])['success']
    for actor in (a, b):
        await ctx.sio.enter_room(actor.client.get_sid(), f'room_{code}')
    room = rooms.get_room(code)
    engine = ctx.handlers.feud_service
    assert 'error' not in engine.create_game(room['room_id'], *ACTORS[:2])
    return room, engine.active_games[room['room_id']]


@pytest.mark.asyncio
@pytest.mark.parametrize('first_to_leave', [0, 1])
async def test_repeated_room_teardown_clears_feud_and_keeps_survivor(monkeypatch, first_to_leave):
    async with realtime(monkeypatch) as ctx:
        rooms = isolate_rooms(ctx, monkeypatch)
        first, remaining = ctx.clients[first_to_leave], ctx.clients[1 - first_to_leave]
        for _ in range(5):
            room, _ = await start_room(ctx, rooms)
            await first.call('leave_room')
            assert (await first.receive('room_left'))['success']
            waiting = await remaining.receive('room_game_ended')
            assert waiting['status'] == 'waiting' and waiting['current_game'] is None
            assert [player['id'] for player in waiting['players']] == [ACTORS[1 - first_to_leave]]
            assert waiting['players'][0]['is_creator']
            assert room['room_id'] not in ctx.handlers.feud_service.active_games
            await remaining.call('leave_room')
            assert not rooms.active_rooms and not rooms.player_rooms
            assert not ctx.handlers.feud_service.active_games


@pytest.mark.asyncio
async def test_concurrent_room_leave_and_disconnect_clear_only_the_old_room(monkeypatch):
    async with realtime(monkeypatch) as ctx:
        rooms = isolate_rooms(ctx, monkeypatch)
        a, b = ctx.clients
        old, _ = await start_room(ctx, rooms)
        entered, release = asyncio.Event(), asyncio.Event()
        leave_socket_room = ctx.sio.leave_room

        async def delay_leave(sid, room, *args, **kwargs):
            await leave_socket_room(sid, room, *args, **kwargs)
            if sid == a.client.get_sid() and room == f"room_{old['code']}":
                entered.set()
                await release.wait()

        monkeypatch.setattr(ctx.sio, 'leave_room', delay_leave)
        leaving = asyncio.create_task(a.call('leave_room'))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await ctx.sio.handlers['/']['disconnect'](b.client.get_sid())
            assert rooms.get_room(old['code']) is None

            # A replacement room can start while the transport operation for the old leave is suspended.
            code = rooms.create_room(ACTORS[0], 'Synthetic One', True)['room']['code']
            rooms.join_room(code, ACTORS[2], 'Synthetic Three')
            assert rooms.start_room_game(code, 'feud', ACTORS[0])['success']
            new_room = rooms.get_room(code)
            engine = ctx.handlers.feud_service
            engine.create_game(new_room['room_id'], ACTORS[0], ACTORS[2])
            new_game = engine.active_games[new_room['room_id']]
        finally:
            release.set()
            await leaving

        assert list(engine.active_games) == [new_room['room_id']]
        assert engine.active_games[new_room['room_id']] is new_game
        assert rooms.get_player_room(ACTORS[0]) is new_room
        assert a.events['room_left'].empty() and a.events['room_game_ended'].empty()

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pymongo.errors import AutoReconnect

from test_match_reservations import ACTORS, join_waiting, realtime


async def start_match(ctx, first=0, second=1):
    a, b = ctx.clients[first], ctx.clients[second]
    await join_waiting(a)
    await b.call('join_queue', {})
    match_id = (await a.receive('match_found'))['session_id']
    assert (await b.receive('match_found'))['session_id'] == match_id
    return match_id


def start_feud(ctx, match_id, first=0, second=1):
    engine = ctx.handlers.feud_service
    assert 'error' not in engine.create_game(match_id, ACTORS[first], ACTORS[second])
    return engine.active_games[match_id]


@pytest.mark.asyncio
@pytest.mark.parametrize('event', ['skip_match', 'block_user'])
async def test_match_teardown_releases_feud_through_repeated_matches(monkeypatch, event):
    async with realtime(monkeypatch) as ctx:
        engine = ctx.handlers.feud_service
        monkeypatch.setattr(engine, 'active_games', {})
        blocks = SimpleNamespace(insert_one=AsyncMock())
        monkeypatch.setattr(ctx.handlers, 'get_blocked_users_collection', lambda: blocks)
        a, b = ctx.clients
        for _ in range(5):
            match_id = await start_match(ctx)
            start_feud(ctx, match_id)
            await a.call(event, {'blocked_id': ACTORS[1]} if event == 'block_user' else None)
            assert (await a.receive('session_ended'))['reason'] in ('skipped', 'blocked')
            assert (await b.receive('session_ended'))['reason'] in ('partner_skipped', 'partner_blocked')
            assert not engine.active_games
            assert (await ctx.sessions.find_one({'session_id': match_id}))['status'] == 'ended'
        await a.call(event, {'blocked_id': ACTORS[1]} if event == 'block_user' else None)
        assert not engine.active_games


@pytest.mark.asyncio
async def test_delayed_block_write_can_only_end_the_original_match(monkeypatch):
    async with realtime(monkeypatch, count=3) as ctx:
        engine = ctx.handlers.feud_service
        monkeypatch.setattr(engine, 'active_games', {})
        a, b, c = ctx.clients
        old_id = await start_match(ctx)
        start_feud(ctx, old_id)
        entered, release = asyncio.Event(), asyncio.Event()

        async def write_block(_doc):
            entered.set()
            await release.wait()

        monkeypatch.setattr(ctx.handlers, 'get_blocked_users_collection',
                            lambda: SimpleNamespace(insert_one=write_block))
        delayed = asyncio.create_task(a.call('block_user', {'blocked_id': ACTORS[1]}))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await b.call('skip_match')
            await a.receive('session_ended')
            await b.receive('session_ended')
            new_id = await start_match(ctx, second=2)
            new_game = start_feud(ctx, new_id, second=2)
        finally:
            release.set()
            await delayed

        assert old_id not in engine.active_games
        assert engine.active_games[new_id] is new_game
        assert ctx.handlers.matching_queue.get_session(ACTORS[0])['session_id'] == new_id
        assert a.events['session_ended'].empty() and c.events['session_ended'].empty()


@pytest.mark.asyncio
async def test_failed_block_write_leaves_current_feud_running(monkeypatch):
    async with realtime(monkeypatch) as ctx:
        engine = ctx.handlers.feud_service
        monkeypatch.setattr(engine, 'active_games', {})
        a, b = ctx.clients
        match_id = await start_match(ctx)
        game = start_feud(ctx, match_id)
        failed = SimpleNamespace(insert_one=AsyncMock(side_effect=AutoReconnect('synthetic write failure')))
        monkeypatch.setattr(ctx.handlers, 'get_blocked_users_collection', lambda: failed)
        await a.call('block_user', {'blocked_id': ACTORS[1]})
        assert engine.active_games[match_id] is game
        assert (await ctx.sessions.find_one({'session_id': match_id}))['status'] == 'active'
        assert a.events['session_ended'].empty() and b.events['session_ended'].empty()

import asyncio
from unittest.mock import AsyncMock

import pytest
from pymongo.errors import AutoReconnect

from test_match_reservations import ACTORS, join_waiting, realtime


@pytest.mark.asyncio
@pytest.mark.parametrize('lost_acknowledgement', [False, True])
async def test_graceful_shutdown_rolls_back_reservation_before_database_close(
    monkeypatch, lost_acknowledgement,
):
    import server

    manager = realtime(monkeypatch)
    ctx = await manager.__aenter__()
    entered, release, draining, sampled = (asyncio.Event() for _ in range(4))
    state_at_close = {}
    shutdown = None
    joining = None
    early_close = None
    try:
        a, b = ctx.clients
        await join_waiting(a)
        reservation_id = None

        async def hold_activation(query, update):
            nonlocal reservation_id
            result = await ctx.sessions.update_one(query, update)
            if update['$set'].get('status') == 'active':
                reservation_id = query['session_id']
                entered.set()
                await release.wait()
                if lost_acknowledgement:
                    raise AutoReconnect('synthetic activation acknowledgement loss')
            return result

        socket_shutdown = ctx.sio.shutdown

        async def record_shutdown():
            await socket_shutdown()
            draining.set()

        async def record_database_close():
            state_at_close['sessions'] = await ctx.sessions.count_documents({'session_id': reservation_id})
            state_at_close['pointers'] = [
                (await ctx.accounts.find_one({'guest_id': actor})).get('currentSessionId')
                for actor in ACTORS[:2]
            ]
            state_at_close['reservations'] = [
                ctx.handlers.matching_queue.get_reservation_id(actor) for actor in ACTORS[:2]
            ]
            sampled.set()

        ctx.session_ops.update_one = hold_activation
        monkeypatch.setattr(ctx.sio, 'shutdown', record_shutdown)
        close_db = AsyncMock(side_effect=record_database_close)
        monkeypatch.setattr(server.DatabaseService, 'close_db', close_db)
        joining = asyncio.create_task(ctx.sio.handlers['/']['join_queue'](b.client.get_sid(), {}))
        await asyncio.wait_for(entered.wait(), 3)
        assert await ctx.sessions.count_documents({'session_id': reservation_id, 'status': 'active'}) == 1
        for actor in ACTORS[:2]:
            assert (await ctx.accounts.find_one({'guest_id': actor}))['currentSessionId'] == reservation_id

        shutdown = asyncio.create_task(manager.__aexit__(None, None, None))
        await asyncio.wait_for(draining.wait(), 3)
        early_close = close_db.await_count > 0
        if early_close:
            await asyncio.wait_for(sampled.wait(), 3)
    finally:
        release.set()
        if joining is not None:
            await asyncio.wait_for(joining, 5)
        if shutdown is None:
            await manager.__aexit__(None, None, None)
        else:
            await asyncio.wait_for(shutdown, 5)

    assert not early_close, state_at_close
    assert state_at_close == {'sessions': 0, 'pointers': [None, None], 'reservations': [None, None]}

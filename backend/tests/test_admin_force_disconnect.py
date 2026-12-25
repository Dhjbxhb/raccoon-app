import os
os.environ.setdefault('JWT_SECRET_KEY', 'unit-test-only')
import asyncio
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pymongo.errors import AutoReconnect

from services.admin_log_service import AdminLogService
from services import ban_service
from test_match_reservations import MONGO_URL
from test_socket_token_revocation import GUEST, MEMBER, headers, revocation_server


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.getenv('RACCOON_RESERVATION_TEST_MONGO') != MONGO_URL,
                       reason='Requires isolated real MongoDB and loopback Socket.IO'),
]
ADMIN = 'synthetic-admin'


@asynccontextmanager
async def fixture(monkeypatch):
    async with revocation_server(monkeypatch) as ctx:
        from routes import admin

        monkeypatch.setattr(admin, 'get_users_collection', lambda: ctx.accounts)
        await ctx.accounts.insert_one({'user_id': ADMIN, 'username': 'Admin', 'is_admin': True})
        logs = ctx.sessions.database[f'admin_logs_{uuid4().hex}']
        monkeypatch.setattr(AdminLogService, 'get_collection', staticmethod(lambda: logs))
        ctx.logs = logs
        yield ctx


async def start_match(ctx, member, guest):
    await member.call('join_queue', {})
    await member.receive('queue_joined')
    await guest.call('join_queue', {})
    session_id = (await member.receive('match_found'))['session_id']
    assert (await guest.receive('match_found'))['session_id'] == session_id
    return session_id


async def terminate(ctx, session_id, user_id=ADMIN):
    return await ctx.http.post(
        f'/api/admin/sessions/{session_id}/disconnect', headers=headers(ctx.auth.create_token(user_id)),
    )


async def connect_pair(ctx):
    member, guest = await ctx.connect(), await ctx.connect()
    await member.authenticate(ctx.auth.create_token(MEMBER))
    await guest.authenticate(ctx.auth.create_token(GUEST, is_guest=True))
    return member, guest


async def assert_admin_ended(ctx, member, guest, session_id):
    for actor in member, guest:
        notice = await actor.receive('session_ended')
        assert notice == {'reason': 'admin_disconnect', 'success': True, 'can_rejoin': True}
        assert actor.client.connected
    row = await ctx.sessions.find_one({'session_id': session_id})
    assert row['status'] == 'ended' and row['end_reason'] == 'admin_disconnect'
    assert row['ended_by'] == ADMIN and row['end_time'] == row['ended_at']
    for account_key in ({'user_id': MEMBER}, {'guest_id': GUEST}):
        assert (await ctx.accounts.find_one(account_key)).get('currentSessionId') is None
    assert await ctx.logs.count_documents({'target_id': session_id, 'action_type': 'session_terminate'}) == 1


async def test_force_end_claims_once_and_leaves_new_match_intact(monkeypatch):
    async with fixture(monkeypatch) as ctx:
        member, guest = await connect_pair(ctx)
        session_id = await start_match(ctx, member, guest)
        assert (await terminate(ctx, session_id, MEMBER)).status_code == 403
        assert (await ctx.sessions.find_one({'session_id': session_id}))['status'] == 'active'

        replies = await asyncio.gather(terminate(ctx, session_id), terminate(ctx, session_id))
        assert all(r.status_code == 200 and r.json() == {'success': True, 'session_id': session_id} for r in replies)
        await assert_admin_ended(ctx, member, guest, session_id)
        assert ctx.handlers.stats_service.persist_disconnect_stats.await_count == 2
        assert all(actor.events['session_ended'].empty() for actor in (member, guest))

        new_session = await start_match(ctx, member, guest)
        assert new_session != session_id
        assert (await terminate(ctx, session_id)).status_code == 200
        assert ctx.handlers.matching_queue.get_session(MEMBER)['session_id'] == new_session
        assert (await ctx.accounts.find_one({'user_id': MEMBER}))['currentSessionId'] == new_session
        assert await ctx.logs.count_documents({'target_id': session_id}) == 1


async def test_force_end_recovers_lost_database_acknowledgement(monkeypatch):
    async with fixture(monkeypatch) as ctx:
        member, guest = await connect_pair(ctx)
        session_id = await start_match(ctx, member, guest)
        original = ctx.sessions.find_one_and_update

        async def interrupt(*args, **kwargs):
            await original(*args, **kwargs)
            raise AutoReconnect('synthetic acknowledgement loss')

        store = SimpleNamespace(find_one_and_update=interrupt)
        monkeypatch.setattr(ctx.handlers, 'get_sessions_collection', lambda: store)
        assert (await terminate(ctx, session_id)).status_code == 500
        monkeypatch.setattr(ctx.handlers, 'get_sessions_collection', lambda: ctx.sessions)
        assert (await terminate(ctx, session_id)).status_code == 200
        await assert_admin_ended(ctx, member, guest, session_id)


async def test_force_end_retries_audit_without_duplicate_events(monkeypatch):
    async with fixture(monkeypatch) as ctx:
        member, guest = await connect_pair(ctx)
        session_id = await start_match(ctx, member, guest)

        async def fail_audit(_record):
            raise AutoReconnect('synthetic audit failure')

        store = SimpleNamespace(find_one=ctx.logs.find_one, insert_one=fail_audit)
        monkeypatch.setattr(AdminLogService, 'get_collection', staticmethod(lambda: store))
        assert (await terminate(ctx, session_id)).status_code == 500
        monkeypatch.setattr(AdminLogService, 'get_collection', staticmethod(lambda: ctx.logs))
        assert (await terminate(ctx, session_id)).status_code == 200
        await assert_admin_ended(ctx, member, guest, session_id)
        assert all(actor.events['session_ended'].empty() for actor in (member, guest))
        assert ctx.handlers.stats_service.persist_disconnect_stats.await_count == 2


async def test_force_end_preserves_pending_and_previously_ended_rows(monkeypatch):
    async with fixture(monkeypatch) as ctx:
        await ctx.sessions.insert_many([
            {'session_id': 'pending', 'status': 'pending'},
            {'session_id': 'ended', 'status': 'ended', 'end_reason': 'disconnected'},
        ])
        assert (await terminate(ctx, 'missing')).status_code == 404
        assert (await terminate(ctx, 'pending')).status_code == 404
        assert (await terminate(ctx, 'ended')).status_code == 200
        assert (await ctx.sessions.find_one({'session_id': 'pending'}))['status'] == 'pending'
        assert (await ctx.sessions.find_one({'session_id': 'ended'}))['end_reason'] == 'disconnected'
        assert await ctx.logs.count_documents({}) == 0


async def test_socket_disconnect_does_not_overwrite_admin_finalization(monkeypatch):
    async with fixture(monkeypatch) as ctx:
        member, guest = await connect_pair(ctx)
        session_id = await start_match(ctx, member, guest)
        admin_committed, release, disconnect_persisted = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def delay_admin_ack(*args, **kwargs):
            result = await ctx.sessions.find_one_and_update(*args, **kwargs)
            admin_committed.set()
            await asyncio.wait_for(release.wait(), 5)
            return result

        async def record_normal_update(where, values):
            result = await ctx.sessions.update_one(where, values)
            if values.get('$set', {}).get('end_reason') == 'disconnected':
                disconnect_persisted.set()
            return result

        store = SimpleNamespace(find_one_and_update=delay_admin_ack, update_one=record_normal_update,
                                find_one=ctx.sessions.find_one)
        monkeypatch.setattr(ctx.handlers, 'get_sessions_collection', lambda: store)
        pending = asyncio.create_task(terminate(ctx, session_id))
        try:
            await asyncio.wait_for(admin_committed.wait(), 3)
            await member.client.disconnect()
            await asyncio.wait_for(disconnect_persisted.wait(), 3)
        finally:
            release.set()
            response = await pending
        assert response.status_code == 200
        assert (await ctx.sessions.find_one({'session_id': session_id}))['end_reason'] == 'admin_disconnect'
        assert await ctx.logs.count_documents({'target_id': session_id}) == 1


async def test_admin_ban_disconnects_live_socket_immediately(monkeypatch):
    async with fixture(monkeypatch) as ctx:
        monkeypatch.setattr(ban_service, 'get_users_collection', lambda: ctx.accounts)
        member, guest = await connect_pair(ctx)
        session_id = await start_match(ctx, member, guest)

        response = await ctx.http.post(
            f'/api/admin/users/{MEMBER}/ban',
            json={'is_banned': True, 'reason': 'test violation'},
            headers=headers(ctx.auth.create_token(ADMIN)),
        )
        assert response.status_code == 200

        notice = await member.receive('user_banned')
        assert notice['reason'] == 'test violation'
        assert notice['expires_at'] is None

        await asyncio.wait_for(member.closed.wait(), 3)
        assert not member.client.connected

        for event, payload in (
            ('session_ended', {'reason': 'partner_disconnected', 'success': True, 'can_rejoin': True}),
            ('partner_disconnected', {'reason': 'partner_disconnected'}),
        ):
            assert await guest.receive(event) == payload

        row = await ctx.sessions.find_one({'session_id': session_id})
        assert row['end_reason'] == 'disconnected'
        assert (await ctx.accounts.find_one({'user_id': MEMBER})).get('is_banned') is True


async def test_admin_ban_is_a_no_op_for_an_offline_user(monkeypatch):
    async with fixture(monkeypatch) as ctx:
        monkeypatch.setattr(ban_service, 'get_users_collection', lambda: ctx.accounts)
        response = await ctx.http.post(
            f'/api/admin/users/{MEMBER}/ban',
            json={'is_banned': True, 'reason': 'offline ban'},
            headers=headers(ctx.auth.create_token(ADMIN)),
        )
        assert response.status_code == 200
        assert (await ctx.accounts.find_one({'user_id': MEMBER})).get('is_banned') is True


async def test_real_database_ban_expiry_preserves_concurrent_permanent_ban(monkeypatch):
    async with fixture(monkeypatch) as ctx:
        now = datetime.now(timezone.utc)
        await ctx.accounts.update_one({'user_id': MEMBER}, {'$set': {
            'is_banned': True, 'ban_expires_at': (now - timedelta(hours=1)).isoformat(),
            'banned_at': (now - timedelta(hours=2)).isoformat(),
        }})

        async def replace_then_try_expiry(where, update):
            await ctx.accounts.update_one({'user_id': MEMBER}, {'$set': {
                'is_banned': True, 'ban_expires_at': None,
                'banned_at': now.isoformat(), 'ban_reason': 'newer',
            }})
            return await ctx.accounts.update_one(where, update)

        store = SimpleNamespace(find_one=ctx.accounts.find_one, update_one=replace_then_try_expiry)
        monkeypatch.setattr(ban_service, 'get_users_collection', lambda: store)
        assert await ban_service.BanService.check_ban_status(MEMBER) == (True, 'newer', None)

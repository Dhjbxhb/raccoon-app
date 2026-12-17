import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest

from test_match_reservations import MemoryCollection, storage
from test_realtime_monitoring import isolated_server
from test_socket_ownership import Actor


MEMBER = 'synthetic-one'
GUEST = 'synthetic-two'
EMAIL = 'revocation@example.com'


@asynccontextmanager
async def revocation_server(monkeypatch):
    async with storage() as (accounts, sessions):
        async with isolated_server(monkeypatch, enabled=False) as (address, _, _, auth):
            import server
            from middleware import auth_middleware
            from routes import auth as auth_routes
            from websocket import socket_handlers as handlers

            async def update_account(query, changes):
                if isinstance(accounts, MemoryCollection):
                    attempt_limit = query.get('$or')
                    deadline = query.get('$expr')
                    query = {key: value for key, value in query.items() if not key.startswith('$')}
                    account = accounts._find(query)
                    if account is not None:
                        if attempt_limit:
                            max_attempts = attempt_limit[0]['password_reset_attempts']['$lt']
                            if account.get('password_reset_attempts', 0) >= max_attempts:
                                return SimpleNamespace(matched_count=0, modified_count=0)
                        if deadline and datetime.now(timezone.utc).timestamp() * 1000 >= deadline['$lt'][1]:
                            return SimpleNamespace(matched_count=0, modified_count=0)
                        result = await accounts.update_one(query, changes)
                        for field, cutoff in changes.get('$max', {}).items():
                            account[field] = max(cutoff, account.get(field, 0))
                        for field in changes.get('$unset', {}):
                            account.pop(field, None)
                        return result
                return await accounts.update_one(query, changes)

            actor_ops = SimpleNamespace(find_one=accounts.find_one, update_one=update_account)
            for module in (auth_middleware, auth_routes, handlers):
                monkeypatch.setattr(module, 'get_users_collection', lambda: actor_ops)
                monkeypatch.setattr(module, 'get_guests_collection', lambda: actor_ops)
            monkeypatch.setattr(handlers, 'get_sessions_collection', lambda: sessions)
            monkeypatch.setattr(handlers.premium_service, 'check_premium_status', AsyncMock(
                return_value=(False, 'free', None)
            ))
            monkeypatch.setattr(type(handlers.premium_guard), 'check_premium_status', staticmethod(
                AsyncMock(return_value=(False, None))
            ))
            await accounts.insert_one({
                'user_id': MEMBER, 'username': 'Member', 'email': EMAIL,
                'gender': 'male', 'country_code': 'US',
            })
            await accounts.insert_one({
                'guest_id': GUEST, 'username': 'Guest', 'gender': 'female', 'country_code': 'US',
            })
            clients = []

            async def connect():
                actor = Actor()
                actor.closed = asyncio.Event()
                actor.client.on('disconnect', actor.closed.set)
                await actor.connect(address)
                clients.append(actor)
                return actor

            async with httpx.AsyncClient(base_url=address, trust_env=False) as http:
                try:
                    yield SimpleNamespace(
                        connect=connect, http=http, auth=auth, routes=auth_routes, handlers=handlers,
                        accounts=accounts, actor_ops=actor_ops, sessions=sessions, sio=server.sio,
                    )
                finally:
                    await asyncio.gather(*(a.client.disconnect() for a in clients if a.client.connected))


def headers(token):
    return {'Authorization': f'Bearer {token}'}


async def assert_rejected(actor, token, message='Invalid token'):
    await actor.call('authenticate', {'token': token})
    assert (await actor.receive('error'))['message'] == message
    assert actor.events['authenticated'].empty()


@pytest.mark.asyncio
@pytest.mark.parametrize('is_guest', [False, True])
async def test_valid_token_and_same_second_replacement(monkeypatch, is_guest):
    from services import auth_service

    async with revocation_server(monkeypatch) as ctx:
        user_id = GUEST if is_guest else MEMBER
        actor = await ctx.connect()
        now = int(datetime.now(timezone.utc).timestamp())
        # A logout in the same JWT iat second distinguishes the two issuances.
        monkeypatch.setattr(ctx.routes, 'new_revocation_cutoff', lambda: now + 0.2)

        def sign(issued_at):
            return jwt.encode({
                'user_id': user_id, 'is_guest': is_guest, 'iat': now,
                'issued_at': issued_at, 'exp': now + 60,
            }, auth_service.SECRET_KEY, algorithm=auth_service.ALGORITHM)

        old_token, new_token = sign(now + 0.1), sign(now + 0.3)
        assert (await actor.authenticate(old_token))['is_guest'] == is_guest
        assert (await ctx.http.post('/api/auth/logout', headers=headers(old_token))).status_code == 200
        await asyncio.wait_for(actor.closed.wait(), 3)
        assert (await ctx.http.post('/api/auth/logout', headers=headers(old_token))).status_code == 401
        replacement = await ctx.connect()
        await assert_rejected(replacement, old_token)
        assert (await replacement.authenticate(new_token))['user_id'] == user_id


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['expired', 'malformed', 'missing-account', 'bad-cutoff', 'database-failure'])
async def test_socket_authentication_fails_closed(monkeypatch, caplog, case):
    async with revocation_server(monkeypatch) as ctx:
        actor = await ctx.connect()
        token = ctx.auth.create_token(MEMBER)
        message = 'Invalid token'
        if case == 'expired':
            token = ctx.auth.create_token(MEMBER, days=-1)
        elif case == 'malformed':
            token = 'synthetic-malformed-token'
        elif case == 'missing-account':
            token = ctx.auth.create_token('missing-account')
        elif case == 'bad-cutoff':
            await ctx.accounts.update_one({'user_id': MEMBER}, {'$set': {'token_valid_after': 'unusable'}})
        else:
            # A driver exception may contain sensitive context in its text.
            ctx.actor_ops.find_one = AsyncMock(side_effect=RuntimeError(token))
            message = 'Authentication failed'
        await assert_rejected(actor, token, message)
        assert not ctx.handlers.active_user_sockets
        assert token not in caplog.text


@pytest.mark.asyncio
async def test_password_reset_revokes_connected_member_and_disallows_reconnect(monkeypatch):
    async with revocation_server(monkeypatch) as ctx:
        code, code_hash = ctx.routes._generate_code_pair()
        await ctx.accounts.update_one({'user_id': MEMBER}, {'$set': {
            'password_reset_code_hash': code_hash,
            'password_reset_expires_at': int(datetime.now(timezone.utc).timestamp()) + 60,
        }})
        old_token = ctx.auth.create_token(MEMBER)
        actor = await ctx.connect()
        await actor.authenticate(old_token)
        response = await ctx.http.post('/api/auth/reset-password', json={
            'email': EMAIL, 'code': code, 'new_password': 'NewSynthetic-Password7',
        })
        assert response.status_code == 200
        await asyncio.wait_for(actor.closed.wait(), 3)
        assert MEMBER not in ctx.handlers.active_user_sockets
        assert (await ctx.http.post('/api/auth/logout', headers=headers(old_token))).status_code == 401
        replacement = await ctx.connect()
        await assert_rejected(replacement, old_token)
        assert (await replacement.authenticate(ctx.auth.create_token(MEMBER)))['user_id'] == MEMBER


@pytest.mark.asyncio
async def test_logout_detaches_active_match_and_notifies_partner_once(monkeypatch):
    async with revocation_server(monkeypatch) as ctx:
        actor, partner = await ctx.connect(), await ctx.connect()
        token = ctx.auth.create_token(MEMBER)
        await actor.authenticate(token)
        await partner.authenticate(ctx.auth.create_token(GUEST, is_guest=True))
        await actor.call('join_queue', {})
        await actor.receive('queue_joined')
        await partner.call('join_queue', {})
        session_id = (await actor.receive('match_found'))['session_id']
        assert (await partner.receive('match_found'))['session_id'] == session_id
        assert (await ctx.http.post('/api/auth/logout', headers=headers(token))).status_code == 200
        await asyncio.wait_for(actor.closed.wait(), 3)
        assert (await partner.receive('session_ended'))['reason'] == 'partner_disconnected'
        await partner.receive('partner_disconnected')
        assert partner.events['partner_disconnected'].empty()
        assert ctx.handlers.matching_queue.get_session(MEMBER) is None
        session = await ctx.sessions.find_one({'session_id': session_id})
        assert session['status'] == 'ended'
        for query in ({'user_id': MEMBER}, {'guest_id': GUEST}):
            assert (await ctx.accounts.find_one(query)).get('currentSessionId') is None


@pytest.mark.asyncio
async def test_logout_blocks_authentication_with_stale_database_snapshot(monkeypatch):
    async with revocation_server(monkeypatch) as ctx:
        old, replacement, pending = await ctx.connect(), await ctx.connect(), await ctx.connect()
        token = ctx.auth.create_token(MEMBER)
        await old.authenticate(token)
        reached_premium, resume = asyncio.Event(), asyncio.Event()
        original = ctx.handlers.premium_service.check_premium_status

        async def hold_first_lookup(user_id):
            if not reached_premium.is_set():
                reached_premium.set()
                await resume.wait()
            return await original(user_id)

        monkeypatch.setattr(ctx.handlers.premium_service, 'check_premium_status', hold_first_lookup)
        attempt = asyncio.create_task(assert_rejected(pending, token))
        try:
            await asyncio.wait_for(reached_premium.wait(), 3)
            assert (await ctx.http.post('/api/auth/logout', headers=headers(token))).status_code == 200
            await replacement.authenticate(ctx.auth.create_token(MEMBER))
        finally:
            resume.set()
            await attempt
        assert ctx.handlers.active_user_sockets[MEMBER].sid == replacement.client.get_sid()


@pytest.mark.asyncio
async def test_delayed_logout_hook_keeps_new_owner(monkeypatch):
    async with revocation_server(monkeypatch) as ctx:
        old, replacement = await ctx.connect(), await ctx.connect()
        token = ctx.auth.create_token(MEMBER)
        await old.authenticate(token)
        reached_hook, resume = asyncio.Event(), asyncio.Event()
        original = ctx.routes.revoke_connected_sockets

        async def hold_hook(*args):
            reached_hook.set()
            await resume.wait()
            await original(*args)

        monkeypatch.setattr(ctx.routes, 'revoke_connected_sockets', hold_hook)
        logout = asyncio.create_task(ctx.http.post('/api/auth/logout', headers=headers(token)))
        try:
            await asyncio.wait_for(reached_hook.wait(), 3)
            await replacement.authenticate(ctx.auth.create_token(MEMBER))
        finally:
            resume.set()
            response = await logout
        assert response.status_code == 200
        assert ctx.handlers.active_user_sockets[MEMBER].sid == replacement.client.get_sid()


@pytest.mark.unit
def test_token_timestamp_compatibility():
    from services.auth_service import token_is_current, token_issued_at

    legacy = {'iat': 100}
    current = {'iat': 100, 'issued_at': 100.3}
    assert token_is_current(token_issued_at(legacy), 100)
    assert not token_is_current(token_issued_at(legacy), 100.2)
    assert token_is_current(token_issued_at(current), 100.2)
    assert not token_is_current(token_issued_at(current), float('nan'))

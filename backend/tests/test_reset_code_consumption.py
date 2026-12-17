import asyncio
import hashlib
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import pytest
from pymongo.errors import AutoReconnect

from test_match_reservations import MONGO_URL
from test_socket_token_revocation import EMAIL, MEMBER, assert_rejected, headers, revocation_server


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        os.getenv('RACCOON_RESERVATION_TEST_MONGO') != MONGO_URL,
        reason='Requires the isolated real MongoDB fixture',
    ),
]
OLD_CODE = '671302'
NEW_CODE = '831406'
OLD_PASSWORD_HASH = 'synthetic-existing-password-hash'
PASSWORDS = ('FirstSynthetic-Password7', 'SecondSynthetic-Password8')
BAD_CODE = {'detail': 'Invalid or expired code'}


def digest(code):
    return hashlib.sha256(code.encode()).hexdigest()


@asynccontextmanager
async def reset_server(monkeypatch, **challenge):
    async with revocation_server(monkeypatch) as ctx:
        monkeypatch.setattr(ctx.routes, 'send_password_reset_email', AsyncMock())
        await ctx.accounts.update_one({'user_id': MEMBER}, {'$set': {
            'password_hash': OLD_PASSWORD_HASH,
            'password_reset_code_hash': digest(OLD_CODE),
            'password_reset_expires_at': int(datetime.now(timezone.utc).timestamp()) + 60,
            **challenge,
        }})
        yield ctx


async def reset(ctx, code=OLD_CODE, password=PASSWORDS[0]):
    return await ctx.http.post('/api/auth/reset-password', json={
        'email': EMAIL, 'code': code, 'new_password': password,
    })


async def account(ctx):
    return await ctx.accounts.find_one({'user_id': MEMBER})


def assert_consumed(record):
    assert all(field not in record for field in (
        'password_reset_code_hash', 'password_reset_expires_at', 'password_reset_attempts',
    ))
    assert record['token_valid_after'] > 0


async def test_normal_reset_is_single_use_and_evicts_connected_owner(monkeypatch):
    async with reset_server(monkeypatch) as ctx:
        old_token = ctx.auth.create_token(MEMBER)
        owner = await ctx.connect()
        await owner.authenticate(old_token)
        accepted = await reset(ctx)
        assert accepted.status_code == 200
        assert 'successfully' in accepted.json()['message']
        await asyncio.wait_for(owner.closed.wait(), 3)
        assert MEMBER not in ctx.handlers.active_user_sockets
        record = await account(ctx)
        assert_consumed(record)
        assert ctx.auth.verify_password(PASSWORDS[0], record['password_hash'])
        assert (await ctx.http.post('/api/auth/logout', headers=headers(old_token))).status_code == 401
        replacement = await ctx.connect()
        await assert_rejected(replacement, old_token)
        repeated = await reset(ctx, password=PASSWORDS[1])
        assert repeated.status_code == 400 and repeated.json() == BAD_CODE
        assert await account(ctx) == record


async def test_concurrent_reset_commits_only_one_password_and_cutoff(monkeypatch):
    async with reset_server(monkeypatch) as ctx:
        both_at_write = asyncio.Event()
        updates = []
        original = ctx.actor_ops.update_one

        async def concurrent_commit(where, values):
            updates.append(values)
            if len(updates) == 2:
                both_at_write.set()
            await asyncio.wait_for(both_at_write.wait(), 5)
            return await original(where, values)

        ctx.actor_ops.update_one = concurrent_commit
        responses = await asyncio.gather(*(reset(ctx, password=password) for password in PASSWORDS))
        assert sorted(response.status_code for response in responses) == [200, 400]
        winner = next(i for i, response in enumerate(responses) if response.status_code == 200)
        assert responses[1 - winner].json() == BAD_CODE
        record = await account(ctx)
        assert_consumed(record)
        assert ctx.auth.verify_password(PASSWORDS[winner], record['password_hash'])
        matching_update = next(update for update in updates if update['$set']['password_hash'] == record['password_hash'])
        assert matching_update['$max']['token_valid_after'] == record['token_valid_after']


@pytest.mark.parametrize('case', ['invalid', 'expired', 'locked'])
async def test_ineligible_codes_leave_password_and_cutoff_unchanged(monkeypatch, case):
    challenge = {
        'expired': {'password_reset_expires_at': int(datetime.now(timezone.utc).timestamp()) - 10},
        'locked': {'password_reset_attempts': 5},
    }.get(case, {})
    async with reset_server(monkeypatch, **challenge) as ctx:
        response = await reset(ctx, NEW_CODE if case == 'invalid' else OLD_CODE)
        assert response.status_code == 400
        record = await account(ctx)
        assert record['password_hash'] == OLD_PASSWORD_HASH
        assert record['password_reset_code_hash'] == digest(OLD_CODE)
        assert 'token_valid_after' not in record
        if case == 'invalid':
            assert record['password_reset_attempts'] == 1


@pytest.mark.parametrize('reset_first', [False, True])
async def test_concurrent_issue_and_consumption_respect_commit_order(monkeypatch, reset_first):
    async with reset_server(monkeypatch, password_reset_attempts=0) as ctx:
        new_pair = (NEW_CODE, digest(NEW_CODE))
        # An identical draw must not reissue the code already present on the account.
        monkeypatch.setattr(ctx.routes, '_generate_code_pair', Mock(side_effect=[(OLD_CODE, digest(OLD_CODE)), new_pair]))
        at_write, release = asyncio.Event(), asyncio.Event()
        original = ctx.actor_ops.update_one

        async def ordered_update(where, values):
            is_reset_write = 'password_hash' in values.get('$set', {})
            if is_reset_write != reset_first:
                at_write.set()
                await asyncio.wait_for(release.wait(), 5)
            return await original(where, values)

        ctx.actor_ops.update_one = ordered_update

        async def issue():
            return await ctx.http.post('/api/auth/forgot-password', json={'email': EMAIL})

        waiting = asyncio.create_task(issue() if reset_first else reset(ctx))
        try:
            await asyncio.wait_for(at_write.wait(), 5)
            completed = await (reset(ctx) if reset_first else issue())
            assert completed.status_code == 200
        finally:
            release.set()
            delayed = await waiting

        assert delayed.status_code == (200 if reset_first else 400)
        ctx.routes.send_password_reset_email.assert_awaited_once_with(EMAIL, NEW_CODE)
        stored = (await account(ctx))['password_reset_code_hash']
        assert stored.partition(':')[0] == digest(NEW_CODE)
        ctx.actor_ops.update_one = original
        assert (await reset(ctx, OLD_CODE)).status_code == 400
        assert (await reset(ctx, NEW_CODE)).status_code == 200
        assert_consumed(await account(ctx))


async def test_expiry_is_rechecked_by_mongodb_at_commit(monkeypatch):
    expiry = int(datetime.now(timezone.utc).timestamp()) - 2
    async with reset_server(monkeypatch, password_reset_expires_at=expiry) as ctx:
        # Model an application read at the inclusive expiry boundary.
        # MongoDB still evaluates the deadline using its own current clock.
        clock = Mock(wraps=datetime)
        clock.now.return_value = datetime.fromtimestamp(expiry, timezone.utc)
        monkeypatch.setattr(ctx.routes, 'datetime', clock)
        response = await reset(ctx)
        assert response.status_code == 400 and response.json() == BAD_CODE
        record = await account(ctx)
        assert record['password_hash'] == OLD_PASSWORD_HASH
        assert 'token_valid_after' not in record


async def test_attempt_limit_is_rechecked_at_commit(monkeypatch):
    async with reset_server(monkeypatch, password_reset_attempts=4) as ctx:
        original = ctx.actor_ops.update_one

        async def reach_limit_before_commit(where, values):
            await ctx.accounts.update_one({'user_id': MEMBER}, {'$inc': {'password_reset_attempts': 1}})
            return await original(where, values)

        ctx.actor_ops.update_one = reach_limit_before_commit
        response = await reset(ctx)
        assert response.status_code == 400 and response.json() == BAD_CODE
        record = await account(ctx)
        assert record['password_reset_attempts'] == 5
        assert record['password_hash'] == OLD_PASSWORD_HASH
        assert 'token_valid_after' not in record


@pytest.mark.parametrize('commit_before_error', [False, True])
async def test_database_failure_never_leaves_half_updated_account(monkeypatch, caplog, commit_before_error):
    async with reset_server(monkeypatch) as ctx:
        original = ctx.actor_ops.update_one
        sensitive = 'isolated-driver-detail'
        old_token = ctx.auth.create_token(MEMBER)

        async def interrupted_write(where, values):
            if commit_before_error:
                await original(where, values)
            raise AutoReconnect(sensitive)

        ctx.actor_ops.update_one = interrupted_write
        response = await reset(ctx)
        assert response.status_code == 500 and response.text == 'Internal Server Error'
        assert sensitive not in caplog.text
        record = await account(ctx)
        ctx.actor_ops.update_one = original
        if commit_before_error:
            assert_consumed(record)
            assert ctx.auth.verify_password(PASSWORDS[0], record['password_hash'])
            assert (await ctx.http.post('/api/auth/logout', headers=headers(old_token))).status_code == 401
            assert (await reset(ctx)).status_code == 400
        else:
            assert record['password_hash'] == OLD_PASSWORD_HASH
            assert record['password_reset_code_hash'] == digest(OLD_CODE)
            assert 'token_valid_after' not in record
            assert (await reset(ctx)).status_code == 200

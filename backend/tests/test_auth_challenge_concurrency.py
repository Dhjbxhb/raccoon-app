import asyncio
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import pytest
from pymongo.errors import AutoReconnect

from test_match_reservations import MONGO_URL
from test_reset_code_consumption import BAD_CODE, NEW_CODE, OLD_CODE, account, digest
from test_socket_token_revocation import EMAIL, MEMBER, headers, revocation_server


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        os.getenv('RACCOON_RESERVATION_TEST_MONGO') != MONGO_URL,
        reason='Requires the isolated real MongoDB fixture',
    ),
]
VERIFIED = {'message': 'Email verified successfully'}
ALREADY_VERIFIED = {'message': 'Email already verified'}
LOCKED = {'detail': 'Too many incorrect attempts. Please request a new code.'}


@asynccontextmanager
async def challenge_server(monkeypatch, **fields):
    async with revocation_server(monkeypatch) as ctx:
        ctx.headers = headers(ctx.auth.create_token(MEMBER))
        monkeypatch.setattr(ctx.routes, 'send_verification_email', AsyncMock())
        monkeypatch.setattr(ctx.routes, 'send_password_reset_email', AsyncMock())
        expires_at = int(datetime.now(timezone.utc).timestamp()) + 60
        await ctx.accounts.update_one({'user_id': MEMBER}, {'$set': {
            'email_verified': False,
            'email_verification_code_hash': digest(OLD_CODE),
            'email_verification_expires_at': expires_at,
            'email_verification_attempts': 0,
            'password_reset_code_hash': digest(OLD_CODE),
            'password_reset_expires_at': expires_at,
            'password_reset_attempts': 0,
            **fields,
        }})
        yield ctx


async def verify_email(ctx, code=OLD_CODE):
    return await ctx.http.post('/api/auth/verify-email', json={'code': code}, headers=ctx.headers)


async def resend_email(ctx):
    return await ctx.http.post('/api/auth/resend-verification-email', headers=ctx.headers)


async def check_code(ctx, prefix, code):
    if prefix == 'email_verification':
        return await verify_email(ctx, code)
    return await ctx.http.post('/api/auth/verify-reset-code', json={'email': EMAIL, 'code': code})


async def issue_code(ctx, prefix):
    if prefix == 'email_verification':
        return await resend_email(ctx)
    return await ctx.http.post('/api/auth/forgot-password', json={'email': EMAIL})


async def test_concurrent_email_verification_consumes_only_once(monkeypatch):
    async with challenge_server(monkeypatch) as ctx:
        update = ctx.actor_ops.update_one
        both_ready = asyncio.Event()
        calls = 0

        async def simultaneous_write(query, changes):
            nonlocal calls
            calls += 1
            if calls == 2:
                both_ready.set()
            await asyncio.wait_for(both_ready.wait(), 5)
            return await update(query, changes)

        ctx.actor_ops.update_one = simultaneous_write
        responses = await asyncio.gather(verify_email(ctx), verify_email(ctx))
        assert all(response.status_code == 200 for response in responses)
        assert [response.json() for response in responses].count(VERIFIED) == 1
        assert [response.json() for response in responses].count(ALREADY_VERIFIED) == 1
        record = await account(ctx)
        assert record['email_verified'] is True
        assert not any(field.startswith('email_verification_') for field in record)
        assert (await verify_email(ctx)).json() == ALREADY_VERIFIED


async def test_email_verification_cannot_consume_a_replacement(monkeypatch):
    async with challenge_server(monkeypatch) as ctx:
        at_write, resume = asyncio.Event(), asyncio.Event()
        update = ctx.actor_ops.update_one

        async def delayed_write(query, changes):
            if changes.get('$set', {}).get('email_verified'):
                at_write.set()
                await asyncio.wait_for(resume.wait(), 5)
            return await update(query, changes)

        ctx.actor_ops.update_one = delayed_write
        monkeypatch.setattr(ctx.routes, '_generate_code_pair', lambda: (NEW_CODE, digest(NEW_CODE)))
        old = asyncio.create_task(verify_email(ctx))
        try:
            await asyncio.wait_for(at_write.wait(), 5)
            assert (await resend_email(ctx)).status_code == 200
        finally:
            resume.set()
        stale = await old
        assert stale.status_code == 400
        assert stale.json() == BAD_CODE
        assert (await account(ctx))['email_verified'] is False
        assert (await verify_email(ctx, NEW_CODE)).json() == VERIFIED


@pytest.mark.parametrize('case', ['invalid', 'expired', 'locked', 'expires_at_write', 'locks_at_write'])
async def test_email_verification_eligibility(monkeypatch, case):
    fields = {
        'expired': {'email_verification_expires_at': int(datetime.now(timezone.utc).timestamp()) - 2},
        'locked': {'email_verification_attempts': 5},
    }.get(case, {})
    async with challenge_server(monkeypatch, **fields) as ctx:
        update = ctx.actor_ops.update_one
        if case == 'locks_at_write':
            async def lock_then_write(query, changes):
                await ctx.accounts.update_one({'user_id': MEMBER}, {'$set': {'email_verification_attempts': 5}})
                return await update(query, changes)

            ctx.actor_ops.update_one = lock_then_write
        elif case == 'expires_at_write':
            # Give the application an older time while MongoDB uses its own clock.
            from datetime import timedelta

            class EarlierTime(datetime):
                @classmethod
                def now(cls, tz=None):
                    return datetime.now(tz) - timedelta(minutes=2)

            await ctx.accounts.update_one({'user_id': MEMBER}, {'$set': {
                'email_verification_expires_at': int(datetime.now(timezone.utc).timestamp()) - 2,
            }})
            monkeypatch.setattr(ctx.routes, 'datetime', EarlierTime)

        result = await verify_email(ctx, NEW_CODE if case == 'invalid' else OLD_CODE)
        assert result.status_code == 400
        assert result.json() == (LOCKED if case == 'locked' else BAD_CODE)
        assert not (await account(ctx))['email_verified']


@pytest.mark.parametrize('prefix', ['email_verification', 'password_reset'])
async def test_delayed_failed_attempt_leaves_replacement_unchanged(monkeypatch, prefix):
    async with challenge_server(monkeypatch) as ctx:
        at_write, resume = asyncio.Event(), asyncio.Event()
        update = ctx.actor_ops.update_one
        attempts = f'{prefix}_attempts'

        async def delayed_increment(query, changes):
            if attempts in changes.get('$inc', {}):
                at_write.set()
                await asyncio.wait_for(resume.wait(), 5)
            return await update(query, changes)

        ctx.actor_ops.update_one = delayed_increment
        invalid = asyncio.create_task(check_code(ctx, prefix, 'incorrect'))
        try:
            await asyncio.wait_for(at_write.wait(), 5)
            await ctx.accounts.update_one({'user_id': MEMBER}, {'$set': {
                f'{prefix}_code_hash': digest(NEW_CODE),
                attempts: 0,
            }})
        finally:
            resume.set()
        assert (await invalid).json() == BAD_CODE
        assert (await account(ctx))[attempts] == 0


@pytest.mark.parametrize('prefix', ['email_verification', 'password_reset'])
async def test_concurrent_invalid_attempts_cannot_exceed_limit(monkeypatch, prefix):
    attempts = f'{prefix}_attempts'
    async with challenge_server(monkeypatch, **{attempts: 4}) as ctx:
        ready = asyncio.Event()
        update = ctx.actor_ops.update_one
        pending = 0

        async def simultaneous_increments(query, changes):
            nonlocal pending
            pending += 1
            if pending == 4:
                ready.set()
            await asyncio.wait_for(ready.wait(), 5)
            return await update(query, changes)

        ctx.actor_ops.update_one = simultaneous_increments
        responses = await asyncio.gather(*(check_code(ctx, prefix, 'incorrect') for _ in range(4)))
        assert all(response.status_code == 400 and response.json() == BAD_CODE for response in responses)
        assert (await account(ctx))[attempts] == 5
        assert (await check_code(ctx, prefix, OLD_CODE)).json() == LOCKED


async def test_resend_waiting_at_write_cannot_add_a_code_after_verification(monkeypatch):
    async with challenge_server(monkeypatch) as ctx:
        at_write, resume = asyncio.Event(), asyncio.Event()
        update = ctx.actor_ops.update_one

        async def delayed_resend(query, changes):
            if 'email_verification_code_hash' in changes.get('$set', {}):
                at_write.set()
                await asyncio.wait_for(resume.wait(), 5)
            return await update(query, changes)

        ctx.actor_ops.update_one = delayed_resend
        monkeypatch.setattr(ctx.routes, '_generate_code_pair', lambda: (NEW_CODE, digest(NEW_CODE)))
        resend = asyncio.create_task(resend_email(ctx))
        try:
            await asyncio.wait_for(at_write.wait(), 5)
            assert (await verify_email(ctx)).json() == VERIFIED
        finally:
            resume.set()
        assert (await resend).json() == ALREADY_VERIFIED
        assert not any(field.startswith('email_verification_') for field in await account(ctx))
        ctx.routes.send_verification_email.assert_not_awaited()


@pytest.mark.parametrize('prefix', ['email_verification', 'password_reset'])
async def test_delayed_resend_does_not_overwrite_concurrent_resend(monkeypatch, prefix):
    async with challenge_server(monkeypatch) as ctx:
        at_write, resume = asyncio.Event(), asyncio.Event()
        update = ctx.actor_ops.update_one
        field = f'{prefix}_code_hash'
        monkeypatch.setattr(ctx.routes, '_generate_code_pair', Mock(side_effect=[
            (NEW_CODE, digest(NEW_CODE)), ('192863', digest('192863')),
        ]))

        async def delayed_first(query, changes):
            if changes.get('$set', {}).get(field, '').partition(':')[0] == digest(NEW_CODE):
                at_write.set()
                await asyncio.wait_for(resume.wait(), 5)
            return await update(query, changes)

        ctx.actor_ops.update_one = delayed_first
        first = asyncio.create_task(issue_code(ctx, prefix))
        try:
            await asyncio.wait_for(at_write.wait(), 5)
            assert (await issue_code(ctx, prefix)).status_code == 200
        finally:
            resume.set()
        assert (await first).status_code == 200
        assert (await account(ctx))[field].partition(':')[0] == digest('192863')
        sender = ctx.routes.send_verification_email if prefix == 'email_verification' else ctx.routes.send_password_reset_email
        sender.assert_awaited_once_with(EMAIL, '192863')


@pytest.mark.parametrize('prefix', ['email_verification', 'password_reset'])
async def test_reissued_digest_and_expiry_do_not_revive_stale_attempt(monkeypatch, prefix):
    class SameSecond(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed

    fixed = datetime.now(timezone.utc)
    async with challenge_server(monkeypatch) as ctx:
        monkeypatch.setattr(ctx.routes, 'datetime', SameSecond)
        monkeypatch.setattr(ctx.routes, '_generate_code_pair', Mock(side_effect=[
            (NEW_CODE, digest(NEW_CODE)), (OLD_CODE, digest(OLD_CODE)), (NEW_CODE, digest(NEW_CODE)),
        ]))
        # First issue A using the current issuer so both instances of A have the same format and expiry.
        assert (await issue_code(ctx, prefix)).status_code == 200
        field = f'{prefix}_code_hash'
        before = await account(ctx)
        at_write, resume = asyncio.Event(), asyncio.Event()
        update = ctx.actor_ops.update_one

        async def delayed_increment(query, changes):
            if '$inc' in changes:
                at_write.set()
                await asyncio.wait_for(resume.wait(), 5)
            return await update(query, changes)

        ctx.actor_ops.update_one = delayed_increment
        old = asyncio.create_task(check_code(ctx, prefix, 'incorrect'))
        try:
            await asyncio.wait_for(at_write.wait(), 5)
            assert (await issue_code(ctx, prefix)).status_code == 200
            assert (await issue_code(ctx, prefix)).status_code == 200
        finally:
            resume.set()
        assert (await old).json() == BAD_CODE
        current = await account(ctx)
        assert current[f'{prefix}_expires_at'] == before[f'{prefix}_expires_at']
        assert current[field].partition(':')[0] == before[field].partition(':')[0]
        assert current[f'{prefix}_attempts'] == 0
        assert current[field] != before[field]


@pytest.mark.parametrize('operation', ['verification', 'failed_attempt', 'resend', 'reset_attempt', 'reset_resend'])
@pytest.mark.parametrize('applied', [False, True])
async def test_challenge_write_database_failure_is_safe(monkeypatch, caplog, operation, applied):
    marker = 'synthetic-private-driver-details'
    async with challenge_server(monkeypatch) as ctx:
        update = ctx.actor_ops.update_one
        before = await account(ctx)

        async def failing_write(query, changes):
            if applied:
                await update(query, changes)
            raise AutoReconnect(marker)

        monkeypatch.setattr(ctx.routes, '_generate_code_pair', lambda: (NEW_CODE, digest(NEW_CODE)))
        ctx.actor_ops.update_one = failing_write
        if operation == 'verification':
            response = await verify_email(ctx)
        elif operation == 'failed_attempt':
            response = await verify_email(ctx, 'incorrect')
        elif operation == 'reset_attempt':
            response = await check_code(ctx, 'password_reset', 'incorrect')
        else:
            prefix = 'password_reset' if operation == 'reset_resend' else 'email_verification'
            response = await issue_code(ctx, prefix)
        assert response.status_code == 500
        assert response.text == 'Internal Server Error'
        assert marker not in caplog.text
        ctx.routes.send_verification_email.assert_not_awaited()
        ctx.routes.send_password_reset_email.assert_not_awaited()
        current = await account(ctx)
        if not applied:
            assert current == before
        elif operation == 'verification':
            assert current['email_verified'] is True
            assert not any(field.startswith('email_verification_') for field in current)
        elif operation in {'failed_attempt', 'reset_attempt'}:
            attempts = 'email_verification_attempts' if operation == 'failed_attempt' else 'password_reset_attempts'
            assert current[attempts] == 1
        else:
            assert current[f'{prefix}_code_hash'].partition(':')[0] == digest(NEW_CODE)
        ctx.actor_ops.update_one = update
        if operation == 'verification':
            assert (await verify_email(ctx)).json() == (ALREADY_VERIFIED if applied else VERIFIED)


@pytest.mark.parametrize('operation', [verify_email, resend_email])
async def test_challenge_routes_sanitize_authentication_database_failure(monkeypatch, caplog, operation):
    async with challenge_server(monkeypatch) as ctx:
        detail = 'synthetic-private-authentication-database-details'
        ctx.actor_ops.find_one = AsyncMock(side_effect=AutoReconnect(detail))
        response = await operation(ctx)
        assert response.status_code == 500
        assert response.text == 'Internal Server Error'
        assert detail not in caplog.text


async def test_normal_challenge_command_counts(monkeypatch):
    async with challenge_server(monkeypatch) as ctx:
        async def counts():
            commands = (await ctx.accounts.database.command('serverStatus'))['metrics']['commands']
            return tuple(commands[name]['total'] for name in ('find', 'update'))

        async def check(operation, code, expected):
            before = await counts()
            response = await operation
            assert response.status_code == code
            assert tuple(after - start for start, after in zip(before, await counts())) == expected

        monkeypatch.setattr(ctx.routes, '_generate_code_pair', lambda: (NEW_CODE, digest(NEW_CODE)))
        await check(verify_email(ctx, 'incorrect'), 400, (2, 1))
        await check(resend_email(ctx), 200, (2, 1))
        await check(verify_email(ctx, NEW_CODE), 200, (2, 1))
        await check(verify_email(ctx, NEW_CODE), 200, (2, 0))
        await check(check_code(ctx, 'password_reset', 'incorrect'), 400, (1, 1))
        await check(issue_code(ctx, 'password_reset'), 200, (1, 1))
        await check(check_code(ctx, 'password_reset', NEW_CODE), 200, (1, 0))


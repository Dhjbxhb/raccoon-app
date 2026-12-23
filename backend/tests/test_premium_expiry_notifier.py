import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services import premium_expiry_notifier

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


class _Users:
    def __init__(self, docs=None):
        self.docs = list(docs or [])
        self.updates = []

    def find(self, query, projection=None):
        return SimpleNamespace(to_list=AsyncMock(return_value=list(self.docs)))

    async def update_one(self, query, update):
        self.updates.append((query, update))


async def test_expiring_soon_pushes_once_and_marks_the_flag(monkeypatch):
    users = _Users()
    monkeypatch.setattr(premium_expiry_notifier, 'get_users_collection', lambda: users)
    get_expiring = AsyncMock(return_value=[{'user_id': 'user-1'}])
    monkeypatch.setattr(premium_expiry_notifier.premium_service, 'get_expiring_soon', get_expiring)
    push = AsyncMock()
    monkeypatch.setattr(premium_expiry_notifier.push_service, 'send_push', push)

    await premium_expiry_notifier._notify_expiring_soon()

    push.assert_awaited_once()
    assert push.await_args.args[0] == 'user-1'
    assert users.updates[0][0] == {'user_id': 'user-1'}
    assert users.updates[0][1]['$set']['premium_expiry_notice_sent'] is True


async def test_expiring_soon_skips_a_user_already_notified(monkeypatch):
    users = _Users()
    monkeypatch.setattr(premium_expiry_notifier, 'get_users_collection', lambda: users)
    get_expiring = AsyncMock(return_value=[{'user_id': 'user-1', 'premium_expiry_notice_sent': True}])
    monkeypatch.setattr(premium_expiry_notifier.premium_service, 'get_expiring_soon', get_expiring)
    push = AsyncMock()
    monkeypatch.setattr(premium_expiry_notifier.push_service, 'send_push', push)

    await premium_expiry_notifier._notify_expiring_soon()

    push.assert_not_awaited()
    assert users.updates == []


async def test_expired_pushes_each_affected_user_and_then_processes_them(monkeypatch):
    users = _Users(docs=[{'user_id': 'user-1'}, {'user_id': 'user-2'}])
    monkeypatch.setattr(premium_expiry_notifier, 'get_users_collection', lambda: users)
    process = AsyncMock(return_value=2)
    monkeypatch.setattr(premium_expiry_notifier.premium_service, 'process_expired_premiums', process)
    push = AsyncMock()
    monkeypatch.setattr(premium_expiry_notifier.push_service, 'send_push', push)

    await premium_expiry_notifier._notify_expired()

    process.assert_awaited_once()
    assert push.await_count == 2
    assert {c.args[0] for c in push.await_args_list} == {'user-1', 'user-2'}


async def test_a_failing_cycle_does_not_crash_the_loop(monkeypatch):
    calls = {'n': 0}

    async def _boom():
        calls['n'] += 1
        raise RuntimeError('db down')

    async def _fast_sleep(_seconds):
        if calls['n'] >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(premium_expiry_notifier, 'check_premium_expiry', _boom)
    monkeypatch.setattr(premium_expiry_notifier.asyncio, 'sleep', _fast_sleep)

    with pytest.raises(asyncio.CancelledError):
        await premium_expiry_notifier.run_premium_expiry_notifier()

    assert calls['n'] == 2

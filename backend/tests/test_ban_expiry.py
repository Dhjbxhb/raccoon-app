from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pymongo.errors import AutoReconnect

from services import ban_service


pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.mark.parametrize('is_guest', [False, True])
@pytest.mark.parametrize('replacement', ['none', 'permanent', 'temporary', 'unbanned'])
async def test_expiry_respects_current_ban(monkeypatch, is_guest, replacement):
    now = datetime.now(timezone.utc)
    expired = {
        'is_banned': True, 'ban_reason': 'older',
        'ban_expires_at': (now - timedelta(seconds=1)).isoformat(),
        'banned_at': (now - timedelta(hours=1)).isoformat(),
    }
    newer = {
        'is_banned': replacement != 'unbanned', 'ban_reason': 'newer',
        'ban_expires_at': (now + timedelta(hours=1)).isoformat() if replacement == 'temporary' else None,
    }
    collection = SimpleNamespace(
        find_one=AsyncMock(side_effect=[expired, newer]),
        update_one=AsyncMock(return_value=SimpleNamespace(matched_count=int(replacement == 'none'))),
    )
    getter = 'get_guests_collection' if is_guest else 'get_users_collection'
    monkeypatch.setattr(ban_service, getter, lambda: collection)

    result = await ban_service.BanService.check_ban_status('synthetic-account', is_guest)

    account_key = 'guest_id' if is_guest else 'user_id'
    assert collection.update_one.await_args.args[0] == {
        account_key: 'synthetic-account', 'is_banned': True,
        'ban_expires_at': expired['ban_expires_at'], 'banned_at': expired['banned_at'],
    }
    assert collection.find_one.await_count == (1 if replacement == 'none' else 2)
    expected = (True, 'newer', newer['ban_expires_at']) if replacement in ('permanent', 'temporary') else (
        False, None, None,
    )
    assert result == expected


@pytest.mark.parametrize('expiry', [None, 'invalid', '2000-01-01T12:00:00'])
async def test_expiry_check_leaves_permanent_or_malformed_ban_in_place(monkeypatch, expiry):
    collection = SimpleNamespace(
        find_one=AsyncMock(return_value={'is_banned': True, 'ban_expires_at': expiry}),
        update_one=AsyncMock(),
    )
    monkeypatch.setattr(ban_service, 'get_users_collection', lambda: collection)
    assert await ban_service.BanService.check_ban_status('synthetic-account') == (True, None, expiry)
    collection.update_one.assert_not_awaited()


async def test_failed_expiry_write_does_not_report_unbanned(monkeypatch):
    collection = SimpleNamespace(
        find_one=AsyncMock(return_value={'is_banned': True, 'ban_expires_at': '2000-01-01T12:00:00Z'}),
        update_one=AsyncMock(side_effect=AutoReconnect('synthetic failure')),
    )
    monkeypatch.setattr(ban_service, 'get_users_collection', lambda: collection)
    with pytest.raises(AutoReconnect):
        await ban_service.BanService.check_ban_status('synthetic-account')


# --- ban_user push notification ----------------------------------------------

async def test_ban_user_pushes_a_notification_to_a_registered_account(monkeypatch):
    collection = SimpleNamespace(update_one=AsyncMock(return_value=SimpleNamespace(modified_count=1)))
    monkeypatch.setattr(ban_service, 'get_users_collection', lambda: collection)
    push = AsyncMock()
    monkeypatch.setattr(ban_service.push_service, 'send_push', push)

    result = await ban_service.BanService.ban_user('user-1', reason='spam', duration_hours=24)

    assert result['ban_type'] == 'temporary'
    push.assert_awaited_once()
    assert push.await_args.args[0] == 'user-1'


async def test_ban_user_does_not_push_for_a_guest(monkeypatch):
    collection = SimpleNamespace(update_one=AsyncMock(return_value=SimpleNamespace(modified_count=1)))
    monkeypatch.setattr(ban_service, 'get_guests_collection', lambda: collection)
    push = AsyncMock()
    monkeypatch.setattr(ban_service.push_service, 'send_push', push)

    await ban_service.BanService.ban_user('guest-1', reason='spam', is_guest=True)

    push.assert_not_awaited()


async def test_ban_user_does_not_push_when_nothing_was_modified(monkeypatch):
    collection = SimpleNamespace(update_one=AsyncMock(return_value=SimpleNamespace(modified_count=0)))
    monkeypatch.setattr(ban_service, 'get_users_collection', lambda: collection)
    push = AsyncMock()
    monkeypatch.setattr(ban_service.push_service, 'send_push', push)

    await ban_service.BanService.ban_user('user-1', reason='spam')

    push.assert_not_awaited()

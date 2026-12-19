import os
os.environ.setdefault('JWT_SECRET_KEY', 'unit-test-only')
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from routes import admin as admin_routes
from services import admin_access, admin_notifier, ban_service

_COLLECTION = None


pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _users(account):
    return SimpleNamespace(find_one=AsyncMock(return_value=account))


def _setup(monkeypatch, payload, account, current=True, banned=False):
    global _COLLECTION
    _COLLECTION = _users(account)
    monkeypatch.setattr(admin_access.AuthService, 'decode_token', lambda token: payload)
    monkeypatch.setattr(admin_access, 'token_is_current', lambda issued, valid_after: current)
    monkeypatch.setattr(ban_service.ban_service, 'member_ban_active', AsyncMock(return_value=banned))


ADMIN = {'user_id': 'admin-1', 'is_admin': True, 'username': 'boss'}
PAYLOAD = {'user_id': 'admin-1', 'is_guest': False, 'iat': 1}


async def test_active_admin_token_is_accepted(monkeypatch):
    _setup(monkeypatch, PAYLOAD, ADMIN)
    payload = await admin_access.verify_admin_token('token', _COLLECTION)
    assert payload['username'] == 'boss'


async def test_invalid_token_is_rejected(monkeypatch):
    monkeypatch.setattr(admin_access.AuthService, 'decode_token', lambda token: None)
    with pytest.raises(admin_access.AdminAccessError) as e:
        await admin_access.verify_admin_token('bad', _COLLECTION)
    assert e.value.status_code == 401


async def test_guest_token_is_rejected(monkeypatch):
    _setup(monkeypatch, {'user_id': 'g', 'is_guest': True}, ADMIN)
    with pytest.raises(admin_access.AdminAccessError) as e:
        await admin_access.verify_admin_token('token', _COLLECTION)
    assert e.value.status_code == 403


async def test_non_admin_account_is_rejected(monkeypatch):
    _setup(monkeypatch, PAYLOAD, {'user_id': 'admin-1', 'is_admin': False})
    with pytest.raises(admin_access.AdminAccessError) as e:
        await admin_access.verify_admin_token('token', _COLLECTION)
    assert e.value.status_code == 403


async def test_logged_out_token_is_rejected(monkeypatch):
    _setup(monkeypatch, PAYLOAD, ADMIN, current=False)
    with pytest.raises(admin_access.AdminAccessError) as e:
        await admin_access.verify_admin_token('token', _COLLECTION)
    assert e.value.status_code == 401


async def test_banned_admin_is_rejected(monkeypatch):
    _setup(monkeypatch, PAYLOAD, ADMIN, banned=True)
    with pytest.raises(admin_access.AdminAccessError) as e:
        await admin_access.verify_admin_token('token', _COLLECTION)
    assert e.value.detail == 'Account is banned'


async def test_open_subscription_is_dropped_after_logout(monkeypatch):
    _setup(monkeypatch, PAYLOAD, ADMIN, current=True)
    assert await admin_access.still_admin('admin-1', 1, _COLLECTION) is True
    monkeypatch.setattr(admin_access, 'token_is_current', lambda issued, valid_after: False)
    assert await admin_access.still_admin('admin-1', 1, _COLLECTION) is False


async def test_http_dependency_maps_admin_errors_to_status(monkeypatch):
    _setup(monkeypatch, {'user_id': 'g', 'is_guest': True}, ADMIN)
    monkeypatch.setattr(admin_routes, 'get_users_collection', lambda: _COLLECTION)
    with pytest.raises(HTTPException) as e:
        await admin_routes.get_current_admin('Bearer token')
    assert e.value.status_code == 403


async def test_missing_bearer_header_is_unauthorized():
    with pytest.raises(HTTPException) as e:
        await admin_routes.get_current_admin(None)
    assert e.value.status_code == 401


async def test_notify_admins_delivers_to_registered_sender(monkeypatch):
    sender = AsyncMock()
    monkeypatch.setattr(admin_notifier, '_notifier', sender)
    await admin_notifier.notify_admins('report_created', {'report_id': 'r1'})
    sender.assert_awaited_once_with('report_created', {'report_id': 'r1'})


async def test_notify_admins_failure_does_not_fail_the_caller(monkeypatch):
    monkeypatch.setattr(admin_notifier, '_notifier', AsyncMock(side_effect=RuntimeError('socket down')))
    await admin_notifier.notify_admins('report_created', {})  # must not raise

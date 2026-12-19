import os
os.environ.setdefault('JWT_SECRET_KEY', 'unit-test-only')
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from pymongo.errors import AutoReconnect


pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
LIVE_URL = '/api/admin/sessions/live'


@pytest.fixture
def live_routes(monkeypatch):
    from routes import admin

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            assert tz == timezone.utc
            return datetime(1970, 1, 1, 1, tzinfo=timezone.utc)

    rows = AsyncMock(return_value=[])
    collection = SimpleNamespace(aggregate=Mock(return_value=SimpleNamespace(to_list=rows)))
    account = AsyncMock(return_value={'is_admin': True})
    monkeypatch.setattr(admin, 'datetime', Clock)
    monkeypatch.setattr(admin, 'get_sessions_collection', lambda: collection)
    monkeypatch.setattr(admin, 'get_users_collection', lambda: SimpleNamespace(find_one=account))
    app = FastAPI()
    app.include_router(admin.router, prefix='/api')
    return admin, app, collection, rows, account


@pytest.mark.parametrize(('fields', 'epoch_microseconds', 'duration'), [
    ({'start_time': '1970-01-01T00:49:30Z'}, 2_970_000_000, 10.5),
    ({'started_at': '1970-01-01T06:29:00+05:30'}, 3_540_000_000, 1.0),
    ({'start_time': '1970-01-01T00:50:00Z', 'started_at': '1970-01-01T00:59:00Z'}, 3_000_000_000, 10.0),
    ({'start_time': '1969-12-31T23:59:59.000001Z'}, -999_999, 60.0),
    ({'start_time': '1970-01-01T01:01:00Z'}, 3_660_000_000, 0.0),
    ({'start_time': ['invalid']}, None, 0),
    ({}, None, None),
])
async def test_duration_uses_resolved_timestamp_and_preserves_session_payload(live_routes, fields, epoch_microseconds, duration):
    admin, _, collection, rows, _ = live_routes
    session = {'session_id': 'synthetic', 'status': 'active', **fields}
    expected = session.copy()
    if duration is not None:
        expected['duration_minutes'] = duration
    rows.return_value = [{'session': session, 'start_microseconds': epoch_microseconds}]

    assert await admin.get_live_sessions({}, 5) == {'sessions': [expected], 'count': 1}
    pipeline, = collection.aggregate.call_args.args
    assert pipeline[0] == {'$match': {'status': {'$in': ['active', 'searching']}}}
    assert pipeline[-3:] == [
        {'$sort': {'start_microseconds': -1, 'session._id': 1}},
        {'$limit': 5},
        {'$unset': 'session._id'},
    ]
    rows.assert_awaited_once_with(5)


@pytest.mark.parametrize(('role', 'code'), [
    ('missing', 401), ('guest', 403), ('member', 403), ('admin', 200),
])
async def test_auth_and_empty_live_sessions(live_routes, role, code):
    admin, app, collection, _, account = live_routes
    account.return_value['is_admin'] = role == 'admin'
    auth_headers = {}
    if role != 'missing':
        token = admin.AuthService.create_token('synthetic-account', is_guest=role == 'guest', is_admin=True)
        auth_headers = {'Authorization': f'Bearer {token}'}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get(LIVE_URL, headers=auth_headers)
        assert response.status_code == code
        if code == 200:
            assert response.json() == {'sessions': [], 'count': 0}
            assert (await client.get(LIVE_URL, headers=auth_headers, params={'limit': 101})).status_code == 422
            collection.aggregate.assert_called_once()
        else:
            collection.aggregate.assert_not_called()


async def test_database_failure_does_not_return_partial_session_results(live_routes):
    admin, app, _, rows, _ = live_routes
    rows.side_effect = AutoReconnect('synthetic database failure')
    token = admin.AuthService.create_token('synthetic-admin')
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url='http://test',
    ) as client:
        response = await client.get(LIVE_URL, headers={'Authorization': f'Bearer {token}'})
    assert response.status_code == 500
    assert response.text == 'Internal Server Error'


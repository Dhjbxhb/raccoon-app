import os
os.environ.setdefault('JWT_SECRET_KEY', 'unit-test-only')
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from pymongo.errors import AutoReconnect


pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
FIXED_UTC = datetime(2026, 12, 14, 0, 31, 10, tzinfo=timezone.utc)
CHART_URL = '/api/admin/charts/activity'


@pytest.fixture
def chart(monkeypatch):
    from routes import admin

    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz == timezone.utc
            return FIXED_UTC

    monkeypatch.setattr(admin, 'datetime', FrozenClock)
    collections = {
        name: SimpleNamespace(
            aggregate=Mock(return_value=SimpleNamespace(to_list=AsyncMock(return_value=[]))),
            count_documents=AsyncMock(return_value=0),
        )
        for name in ('users', 'guests', 'matches', 'messages')
    }
    for name, collection in collections.items():
        monkeypatch.setattr(admin, f'get_{name}_collection', lambda collection=collection: collection)
    collections['users'].find_one = AsyncMock(return_value={'is_admin': True})
    app = FastAPI()
    app.include_router(admin.router, prefix='/api')
    return admin, collections, app


@pytest.mark.parametrize('hours', [1, 24, 48])
@pytest.mark.parametrize('populated', [False, True])
async def test_activity_chart_preserves_utc_windows_and_empty_buckets(chart, hours, populated):
    admin, collections, _ = chart
    end_hour = FIXED_UTC.replace(minute=0, second=0, microsecond=0)
    first_hour = end_hour - timedelta(hours=hours - 1)
    buckets = [first_hour + timedelta(hours=i) for i in range(hours + 1)]
    for collection, count in zip(('users', 'guests', 'matches'), (1, 2, 3)):
        if populated:
            collections[collection].aggregate.return_value.to_list.return_value = [
                {'_id': first_hour.isoformat(), 'count': count},
            ]
    if populated:
        collections['messages'].count_documents.side_effect = [4] + [0] * (hours - 1)

    result = await admin.get_activity_chart({}, hours)

    assert result == {'hours': hours, 'data': [
        {'time': hour.strftime('%H:%M'), 'hour': hour.hour,
         'active_users': 1 if populated and i == 0 else 0,
         'active_guests': 2 if populated and i == 0 else 0,
         'matches': 3 if populated and i == 0 else 0,
         'messages': 4 if populated and i == 0 else 0}
        for i, hour in enumerate(buckets[:-1])
    ]}
    for collection, field in (('users', 'last_active'), ('guests', 'last_active'), ('matches', 'created_at')):
        operation = collections[collection]
        operation.aggregate.assert_called_once()
        pipeline = operation.aggregate.call_args.args[0]
        assert pipeline[0] == {'$match': {field: {'$gte': buckets[0].isoformat(), '$lt': buckets[-1].isoformat()}}}
        assert pipeline[1]['$bucket']['boundaries'] == [hour.isoformat() for hour in buckets]
        operation.aggregate.return_value.to_list.assert_awaited_once_with(length=hours + 1)
        operation.count_documents.assert_not_awaited()
    messages = collections['messages']
    messages.aggregate.assert_not_called()
    assert [call.args[0] for call in messages.count_documents.await_args_list] == [
        {'timestamp': {'$gte': start.isoformat(), '$lt': stop.isoformat()}}
        for start, stop in zip(buckets, buckets[1:])
    ]


async def test_legacy_array_fallback_is_scoped_to_its_collection(chart):
    admin, collections, _ = chart
    matches = collections['matches']
    matches.aggregate.return_value.to_list.return_value = [
        {'_id': '2026-12-13T23:00:00+00:00', 'count': 1},
        {'_id': 'unbucketed', 'count': 1},
    ]
    matches.count_documents.side_effect = [2, 1]

    result = await admin.get_activity_chart({}, 2)

    assert [point['matches'] for point in result['data']] == [2, 1]
    assert [call.args[0] for call in matches.count_documents.await_args_list] == [
        {'created_at': {'$gte': '2026-12-13T23:00:00+00:00', '$lt': '2026-12-14T00:00:00+00:00'}},
        {'created_at': {'$gte': '2026-12-14T00:00:00+00:00', '$lt': '2026-12-14T01:00:00+00:00'}},
    ]
    for name in ('users', 'guests'):
        collections[name].count_documents.assert_not_awaited()


@pytest.mark.parametrize(('role', 'status'), [
    ('missing', 401), ('invalid', 401), ('revoked', 401), ('guest', 403), ('member', 403), ('admin', 200),
])
async def test_chart_admin_authorization(chart, role, status):
    admin, collections, app = chart
    users = collections['users']
    if role == 'revoked':
        users.find_one.return_value['token_valid_after'] = datetime.now(timezone.utc).timestamp() + 60
    elif role == 'member':
        users.find_one.return_value['is_admin'] = False
    headers = {}
    if role != 'missing':
        token = 'invalid' if role == 'invalid' else admin.AuthService.create_token(
            'synthetic-account', is_guest=role == 'guest', is_admin=True,
        )
        headers = {'Authorization': f'Bearer {token}'}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as http:
        response = await http.get(CHART_URL, headers=headers)
        assert response.status_code == status
        if status == 200:
            assert response.json()['hours'] == 24
            assert (await http.get(CHART_URL, params={'hours': 49}, headers=headers)).status_code == 422
        else:
            for collection in collections.values():
                collection.aggregate.assert_not_called()
                collection.count_documents.assert_not_awaited()


@pytest.mark.parametrize('failure', ['authorization', 'batch', 'message'])
async def test_chart_database_failure_returns_500(chart, failure):
    admin, collections, app = chart
    error = AutoReconnect('synthetic database failure')
    if failure == 'authorization':
        collections['users'].find_one.side_effect = error
    elif failure == 'batch':
        collections['matches'].aggregate.return_value.to_list.side_effect = error
    else:
        collections['messages'].count_documents.side_effect = error
    token = admin.AuthService.create_token('synthetic-admin')

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url='http://test',
    ) as http:
        response = await http.get(CHART_URL, headers={'Authorization': f'Bearer {token}'})

    assert response.status_code == 500
    assert response.text == 'Internal Server Error'


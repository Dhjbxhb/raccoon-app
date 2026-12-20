import os
os.environ.setdefault('JWT_SECRET_KEY', 'unit-test-only')

from unittest.mock import AsyncMock

import pytest

from routes import admin
from models.subscription import get_plan_by_id


pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

ADMIN = {'user_id': 'admin-1', 'is_admin': True}

SUB_1 = {
    'subscription_id': 'sub-1', 'user_id': 'user-1', 'plan_id': 'monthly_premium',
    'plan_type': 'monthly', 'status': 'active', 'provider': 'stripe',
    'amount_paid': 999, 'currency': 'usd', 'card_brand': 'visa', 'card_last4': '4242',
    'start_date': '2026-12-01T00:00:00+00:00', 'expiry_date': '2027-01-01T00:00:00+00:00',
    'created_at': '2026-12-01T00:00:00+00:00',
}
SUB_2 = {
    'subscription_id': 'sub-2', 'user_id': 'user-2', 'plan_id': 'weekly_premium',
    'plan_type': 'weekly', 'status': 'expired', 'provider': 'stripe',
    'amount_paid': 399, 'currency': 'usd', 'card_brand': None, 'card_last4': None,
    'start_date': '2026-11-01T00:00:00+00:00', 'expiry_date': '2026-11-08T00:00:00+00:00',
    'created_at': '2026-11-01T00:00:00+00:00',
}


class _Cursor:
    def __init__(self, docs):
        self._docs = docs

    def sort(self, *a, **k):
        return self

    def skip(self, *a, **k):
        return self

    def limit(self, *a, **k):
        return self

    async def to_list(self, length=None):
        return self._docs[:length] if length is not None else self._docs


class _Subscriptions:
    def __init__(self, docs, total=None, revenue=None):
        self.docs = docs
        self.find_queries = []
        self._total = total if total is not None else len(docs)
        self._revenue = revenue if revenue is not None else sum(d['amount_paid'] for d in docs)
        self.count_documents = AsyncMock(return_value=self._total)

    def find(self, query=None, projection=None):
        self.find_queries.append(query)
        return _Cursor(self.docs)

    def aggregate(self, pipeline):
        return _Cursor([{'_id': None, 'total': self._revenue}] if self.docs else [])


class _Users:
    def __init__(self, buyers):
        self.buyers = buyers

    def find(self, query=None, projection=None):
        if query and 'user_id' in query:
            ids = set(query['user_id'].get('$in', []))
            return _Cursor([b for b in self.buyers if b['user_id'] in ids])
        if query and '$or' in query:
            return _Cursor(self.buyers)
        return _Cursor(self.buyers)


BUYERS = [
    {'user_id': 'user-1', 'username': 'alice', 'email': 'alice@example.com'},
    {'user_id': 'user-2', 'username': 'bob', 'email': 'bob@example.com'},
]


def _wire(monkeypatch, docs, total=None, revenue=None, buyers=None):
    subs = _Subscriptions(docs, total=total, revenue=revenue)
    users = _Users(buyers if buyers is not None else BUYERS)
    monkeypatch.setattr(admin, 'get_database', lambda: {'subscriptions': subs})
    monkeypatch.setattr(admin, 'get_users_collection', lambda: users)
    return subs, users


async def test_lists_payments_with_buyer_and_plan_details(monkeypatch):
    _wire(monkeypatch, [SUB_1, SUB_2])
    result = await admin.get_payments(ADMIN, search=None, status='all', page=1, limit=20)

    assert result['pagination']['total'] == 2
    assert result['stats']['total_revenue'] == pytest.approx(13.98)
    first = result['payments'][0]
    assert first['payment_id'] == 'sub-1'
    assert first['username'] == 'alice'
    assert first['email'] == 'alice@example.com'
    assert first['plan_name'] == get_plan_by_id('monthly_premium').display_name
    assert first['duration_days'] == get_plan_by_id('monthly_premium').billing_period_days
    assert first['amount'] == pytest.approx(9.99)
    assert first['card_brand'] == 'visa'
    assert first['card_last4'] == '4242'


async def test_search_with_no_matching_user_returns_empty_without_querying_subscriptions(monkeypatch):
    subs, _ = _wire(monkeypatch, [SUB_1, SUB_2], buyers=[])
    result = await admin.get_payments(ADMIN, search='nobody', status='all', page=1, limit=20)

    assert result['payments'] == []
    assert result['pagination']['total'] == 0
    assert result['stats']['total_revenue'] == 0
    subs.count_documents.assert_not_awaited()


async def test_status_filter_is_forwarded_to_the_query(monkeypatch):
    subs, _ = _wire(monkeypatch, [SUB_2], total=1, revenue=399)
    result = await admin.get_payments(ADMIN, search=None, status='expired', page=1, limit=20)

    assert result['payments'][0]['status'] == 'expired'
    assert result['payments'][0]['username'] == 'bob'
    assert subs.find_queries[0] == {'status': 'expired'}
    subs.count_documents.assert_awaited_with({'status': 'expired'})


async def test_buyer_missing_from_users_collection_is_reported_as_none(monkeypatch):
    _wire(monkeypatch, [SUB_1], buyers=[])
    result = await admin.get_payments(ADMIN, search=None, status='all', page=1, limit=20)

    assert result['payments'][0]['username'] is None
    assert result['payments'][0]['email'] is None

import os
os.environ.setdefault('JWT_SECRET_KEY', 'unit-test-only')

from datetime import datetime, timedelta, timezone

import pytest

from routes import admin

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

ADMIN = {'user_id': 'admin-1', 'is_admin': True}


def _matches(doc, query):
    for key, cond in (query or {}).items():
        val = doc.get(key)
        if isinstance(cond, dict):
            for op, target in cond.items():
                if op == '$gte' and not (val is not None and val >= target):
                    return False
                if op == '$lte' and not (val is not None and val <= target):
                    return False
                if op == '$lt' and not (val is not None and val < target):
                    return False
                if op == '$ne' and val == target:
                    return False
        elif val != cond:
            return False
    return True


class _Collection:
    def __init__(self, docs):
        self.docs = list(docs)

    async def count_documents(self, query=None):
        return sum(1 for d in self.docs if _matches(d, query))


def _iso(days_ago):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


def _wire(monkeypatch, users):
    monkeypatch.setattr(admin, 'get_users_collection', lambda: _Collection(users))
    monkeypatch.setattr(admin, 'get_guests_collection', lambda: _Collection([]))
    monkeypatch.setattr(admin, 'get_matches_collection', lambda: _Collection([]))
    monkeypatch.setattr(admin, 'get_messages_collection', lambda: _Collection([]))
    monkeypatch.setattr(admin, 'get_reports_collection', lambda: _Collection([]))


async def test_weekly_and_monthly_new_user_totals_are_distinct(monkeypatch):
    users = [
        {'user_id': 'u-today', 'created_at': _iso(0)},
        {'user_id': 'u-yesterday', 'created_at': _iso(1)},
        {'user_id': 'u-5-days', 'created_at': _iso(5)},
        {'user_id': 'u-20-days', 'created_at': _iso(20)},
        {'user_id': 'u-40-days', 'created_at': _iso(40)},
    ]
    _wire(monkeypatch, users)

    result = await admin.get_dashboard_stats(ADMIN)

    assert result['weekly']['new_users'] == 3
    assert result['monthly']['new_users'] == 4


async def test_monthly_total_is_zero_with_no_recent_signups(monkeypatch):
    _wire(monkeypatch, [{'user_id': 'u-old', 'created_at': _iso(90)}])

    result = await admin.get_dashboard_stats(ADMIN)

    assert result['weekly']['new_users'] == 0
    assert result['monthly']['new_users'] == 0

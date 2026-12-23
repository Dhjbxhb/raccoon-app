from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pywebpush import WebPushException

from services import push_service

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


SUB = {'endpoint': 'https://push.example/abc', 'keys': {'p256dh': 'p', 'auth': 'a'}}


class _Subscriptions:
    def __init__(self, docs=None):
        self.docs = list(docs or [])
        self.deleted = []

    def find(self, query):
        matching = [d for d in self.docs if d.get('user_id') == query.get('user_id')]
        return SimpleNamespace(to_list=AsyncMock(return_value=matching))

    async def delete_one(self, query):
        self.deleted.append(query)
        self.docs = [d for d in self.docs if d.get('endpoint') != query.get('endpoint')]

    async def update_one(self, query, update, upsert=False):
        self.docs = [d for d in self.docs if d.get('endpoint') != query.get('endpoint')]
        self.docs.append({**query, **update['$set']})
        return SimpleNamespace(modified_count=1)


def _wire(monkeypatch, enabled=True, subscriptions=None):
    monkeypatch.setattr(push_service, 'VAPID_PRIVATE_KEY', 'priv' if enabled else None)
    monkeypatch.setattr(push_service, 'ENABLED', enabled)
    collection = _Subscriptions([{'user_id': 'user-1', **SUB}] if subscriptions is None else subscriptions)
    getter = MagicMock(return_value=collection)
    monkeypatch.setattr(push_service, 'get_push_subscriptions_collection', getter)
    return collection, getter


async def test_disabled_without_a_vapid_key_sends_nothing(monkeypatch):
    _, getter = _wire(monkeypatch, enabled=False)
    send = AsyncMock()
    monkeypatch.setattr(push_service, '_send_one', send)
    await push_service.send_push('user-1', 'Title', 'Body', tag='t')
    getter.assert_not_called()
    send.assert_not_called()


async def test_sends_to_every_subscription_for_the_user(monkeypatch):
    subs = [
        {'user_id': 'user-1', 'endpoint': 'e1', 'keys': {'p256dh': 'p', 'auth': 'a'}},
        {'user_id': 'user-1', 'endpoint': 'e2', 'keys': {'p256dh': 'p', 'auth': 'a'}},
        {'user_id': 'other', 'endpoint': 'e3', 'keys': {'p256dh': 'p', 'auth': 'a'}},
    ]
    _wire(monkeypatch, subscriptions=subs)
    calls = []

    def _send_one(subscription_info, title, body, tag):
        calls.append(subscription_info['endpoint'])
        return None

    monkeypatch.setattr(push_service, '_send_one', _send_one)
    await push_service.send_push('user-1', 'Title', 'Body', tag='t')
    assert sorted(calls) == ['e1', 'e2']


async def test_a_410_response_removes_the_subscription(monkeypatch):
    collection, _ = _wire(monkeypatch)

    def _raise_410(*a, **k):
        raise WebPushException('gone', response=SimpleNamespace(status_code=410))

    monkeypatch.setattr(push_service, 'webpush', _raise_410)
    await push_service.send_push('user-1', 'Title', 'Body', tag='t')
    assert collection.docs == []
    assert collection.deleted == [{'endpoint': SUB['endpoint']}]


async def test_other_failures_do_not_remove_the_subscription(monkeypatch):
    collection, _ = _wire(monkeypatch)

    def _raise(*a, **k):
        raise RuntimeError('network down')

    monkeypatch.setattr(push_service, 'webpush', _raise)
    await push_service.send_push('user-1', 'Title', 'Body', tag='t')
    assert len(collection.docs) == 1
    assert collection.deleted == []


async def test_save_subscription_rejects_missing_keys():
    with pytest.raises(ValueError):
        await push_service.save_subscription('user-1', {'endpoint': 'e'})


async def test_save_subscription_upserts_by_endpoint(monkeypatch):
    collection = _Subscriptions([])
    monkeypatch.setattr(push_service, 'get_push_subscriptions_collection', lambda: collection)
    monkeypatch.setattr(push_service, '_resolve_hostname', lambda host: ['8.8.8.8'])
    await push_service.save_subscription('user-1', SUB)
    assert collection.docs == [{'endpoint': SUB['endpoint'], 'user_id': 'user-1', 'keys': SUB['keys']}]


async def test_save_subscription_rejects_a_non_https_endpoint(monkeypatch):
    monkeypatch.setattr(push_service, '_resolve_hostname', lambda host: ['8.8.8.8'])
    sub = {'endpoint': 'http://push.example/abc', 'keys': SUB['keys']}
    with pytest.raises(ValueError):
        await push_service.save_subscription('user-1', sub)


async def test_save_subscription_rejects_an_endpoint_resolving_to_a_private_ip(monkeypatch):
    monkeypatch.setattr(push_service, '_resolve_hostname', lambda host: ['169.254.169.254'])
    with pytest.raises(ValueError):
        await push_service.save_subscription('user-1', SUB)


async def test_save_subscription_rejects_an_endpoint_resolving_to_loopback(monkeypatch):
    monkeypatch.setattr(push_service, '_resolve_hostname', lambda host: ['127.0.0.1'])
    with pytest.raises(ValueError):
        await push_service.save_subscription('user-1', SUB)


async def test_save_subscription_rejects_an_unresolvable_host(monkeypatch):
    import socket as socket_module

    def _raise(host):
        raise socket_module.gaierror('nope')

    monkeypatch.setattr(push_service, '_resolve_hostname', _raise)
    with pytest.raises(ValueError):
        await push_service.save_subscription('user-1', SUB)


async def test_remove_subscription_scopes_to_the_given_user(monkeypatch):
    collection = _Subscriptions([{'user_id': 'user-1', **SUB}])
    monkeypatch.setattr(push_service, 'get_push_subscriptions_collection', lambda: collection)
    await push_service.remove_subscription(SUB['endpoint'], user_id='someone-else')
    assert collection.deleted == [{'endpoint': SUB['endpoint'], 'user_id': 'someone-else'}]

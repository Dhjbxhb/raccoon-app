import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pymongo.errors import ConnectionFailure

from test_match_reservations import MemoryCollection, storage
from test_realtime_monitoring import isolated_server
from test_socket_ownership import Actor


ACTORS = ('entitlement-left', 'entitlement-right')
FILTERS = (
    {'gender_filter': 'female', 'country_filter': 'Europe'},
    {'gender_filter': 'male', 'country_filter': 'North America'},
)
FREE_FILTERS = {'gender': 'any', 'country': 'ANY'}


class SubscriptionCollection(MemoryCollection):
    def _find(self, query):
        return next((row for row in self.documents if all(
            row.get(key) in value['$in'] if isinstance(value, dict) else row.get(key) == value
            for key, value in query.items()
        )), None)


@asynccontextmanager
async def matching_clients(monkeypatch, cohort, count=2):
    async with storage() as (accounts, sessions):
        async with isolated_server(monkeypatch, enabled=False) as (address, _, _, auth):
            from middleware.premium_guard import PremiumGuard
            from services import premium_service
            from services.subscription_service import SubscriptionService
            from websocket import socket_handlers as handlers

            subscriptions = (
                SubscriptionCollection() if isinstance(accounts, MemoryCollection)
                else accounts.database[f'entitlements_{uuid4().hex}']
            )

            async def find_subscription(*args, **kwargs):
                return await subscriptions.find_one(*args, **kwargs)

            lookup = AsyncMock(wraps=find_subscription)
            subscription_ops = SimpleNamespace(find_one=lookup, update_one=subscriptions.update_one)
            monkeypatch.setattr(SubscriptionService, 'get_collection', staticmethod(lambda: subscription_ops))
            monkeypatch.setattr(SubscriptionService, 'get_users_collection', staticmethod(lambda: accounts))
            monkeypatch.setattr(premium_service, 'get_users_collection', lambda: accounts)
            monkeypatch.setattr(handlers, 'get_users_collection', lambda: accounts)
            monkeypatch.setattr(handlers, 'get_guests_collection', lambda: accounts)
            monkeypatch.setattr(handlers, 'get_sessions_collection', lambda: sessions)
            monkeypatch.setattr(handlers.premium_guard, 'check_premium_status', PremiumGuard.check_premium_status)

            is_guest = cohort == 'guest'
            id_field = 'guest_id' if is_guest else 'user_id'
            clients = []
            try:
                for user_id, gender, country in zip(ACTORS[:count], ('male', 'female'), ('US', 'FR')):
                    await accounts.insert_one({
                        id_field: user_id, 'username': user_id, 'gender': gender, 'country_code': country,
                        'premium_status': cohort in ('admin-grant', 'expired-subscription'), 'currentSessionId': None,
                    })
                    if cohort in ('active-subscription', 'expired-subscription'):
                        days = -1 if cohort == 'expired-subscription' else 1
                        await subscriptions.insert_one({
                            'user_id': user_id, 'status': 'active', 'plan_id': 'weekly_premium',
                            'plan_type': 'weekly', 'subscription_id': f'sub-{user_id}',
                            'expiry_date': (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(),
                        })
                    client = Actor()
                    clients.append(client)
                    inbox = client.events['premium_filter_blocked'] = asyncio.Queue()
                    client.client.on('premium_filter_blocked', inbox.put_nowait)
                    await client.connect(address)
                    await client.authenticate(auth.create_token(user_id, is_guest=is_guest))
                yield SimpleNamespace(
                    clients=clients, handlers=handlers, accounts=accounts, sessions=sessions,
                    subscriptions=subscriptions, lookup=lookup,
                )
            finally:
                await asyncio.gather(*(client.client.disconnect() for client in clients))


def active_queries(lookup):
    return [call.args[0] for call in lookup.await_args_list if 'status' in call.args[0]]


@pytest.mark.asyncio
@pytest.mark.parametrize(('cohort', 'premium'), [
    ('free', False), ('active-subscription', True), ('expired-subscription', False),
    ('admin-grant', True), ('guest', False),
])
async def test_filter_entitlement_is_resolved_once_through_match_commit(monkeypatch, cohort, premium):
    async with matching_clients(monkeypatch, cohort) as ctx:
        left, right = ctx.clients
        # An asserted client entitlement cannot supply the server-side decision.
        await left.call('join_queue', {**FILTERS[0], 'filter_entitlement': True})
        waiting = await left.receive('queue_joined')
        assert waiting['applied_filters'] == ({'gender': 'female', 'country': 'Europe'} if premium else FREE_FILTERS)

        await right.call('join_queue', FILTERS[1])
        first, second = await left.receive('match_found'), await right.receive('match_found')
        assert first['session_id'] == second['session_id']
        for client in (left, right):
            if premium:
                assert client.events['premium_filter_blocked'].empty()
            else:
                blocked = await client.receive('premium_filter_blocked')
                assert (blocked['applied_gender'], blocked['applied_country']) == ('any', 'ANY')
                assert len(blocked['warnings']) == 2
        assert [query['user_id'] for query in active_queries(ctx.lookup)] == (
            [] if cohort == 'guest' else list(ACTORS)
        )
        if cohort == 'expired-subscription':
            for user_id in ACTORS:
                assert (await ctx.subscriptions.find_one({'user_id': user_id}))['status'] == 'expired'
                assert (await ctx.accounts.find_one({'user_id': user_id}))['premium_status'] is False


@pytest.mark.asyncio
async def test_invalid_continent_keeps_existing_warning_for_premium_member(monkeypatch):
    async with matching_clients(monkeypatch, 'admin-grant', count=1) as ctx:
        client = ctx.clients[0]
        await client.call('join_queue', {**FILTERS[0], 'country_filter': 'FR'})
        blocked = await client.receive('premium_filter_blocked')
        assert blocked['warnings'] == ["Invalid continent. Using 'ANY' instead."]
        assert (await client.receive('queue_joined'))['applied_filters'] == {'gender': 'female', 'country': 'ANY'}
        assert len(active_queries(ctx.lookup)) == 1


@pytest.mark.asyncio
async def test_subscription_revocation_is_seen_on_next_join_from_same_socket(monkeypatch):
    async with matching_clients(monkeypatch, 'active-subscription', count=1) as ctx:
        client = ctx.clients[0]
        await client.call('join_queue', FILTERS[0])
        assert (await client.receive('queue_joined'))['applied_filters']['gender'] == 'female'
        await ctx.subscriptions.update_one({'user_id': ACTORS[0]}, {'$set': {'status': 'cancelled'}})
        await client.call('join_queue', FILTERS[0])
        await client.receive('premium_filter_blocked')
        assert (await client.receive('queue_joined'))['applied_filters'] == FREE_FILTERS
        assert len(active_queries(ctx.lookup)) == 2
        assert ctx.handlers.matching_queue.get_queue_stats()['total_waiting'] == 1


@pytest.mark.asyncio
async def test_concurrent_repeated_joins_keep_separate_entitlement_decisions(monkeypatch):
    async with matching_clients(monkeypatch, 'admin-grant', count=1) as ctx:
        client = ctx.clients[0]
        both_entered, release = asyncio.Event(), asyncio.Event()
        in_flight = 0

        async def held_lookup(*args):
            nonlocal in_flight
            in_flight += 1
            if in_flight == 2:
                both_entered.set()
            await release.wait()
            return await ctx.subscriptions.find_one(*args)

        ctx.lookup.side_effect = held_lookup
        joins = asyncio.gather(*(client.call('join_queue', FILTERS[0]) for _ in range(2)))
        try:
            await asyncio.wait_for(both_entered.wait(), timeout=2)
        finally:
            release.set()
            await joins
        for _ in range(2):
            assert (await client.receive('queue_joined'))['applied_filters']['gender'] == 'female'
        assert len(active_queries(ctx.lookup)) == 2
        assert ctx.handlers.matching_queue.get_queue_stats()['total_waiting'] == 1


@pytest.mark.asyncio
async def test_entitlement_database_failure_does_not_enqueue_or_authorize(monkeypatch):
    async with matching_clients(monkeypatch, 'active-subscription', count=1) as ctx:
        client = ctx.clients[0]
        ctx.lookup.side_effect = ConnectionFailure('isolated entitlement lookup failure')
        await client.call('join_queue', FILTERS[0])
        assert (await client.receive('error'))['message'] == 'Failed to join queue'
        assert ctx.handlers.matching_queue.get_queue_stats()['total_waiting'] == 0
        assert client.events['queue_joined'].empty()
        assert len(active_queries(ctx.lookup)) == 1
        ctx.lookup.side_effect = None
        await client.call('join_queue', FILTERS[0])
        assert (await client.receive('queue_joined'))['applied_filters'] == {'gender': 'female', 'country': 'Europe'}

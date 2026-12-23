import os
os.environ.setdefault('JWT_SECRET_KEY', 'unit-test-only')

import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from routes import payments
from models.subscription import get_sale_plan_by_id


pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

SECRET = 'whsec_unit_test_only'
PLAN = get_sale_plan_by_id('monthly_premium')


def _signed(event: dict) -> tuple[bytes, str]:
    body = json.dumps(event).encode()
    ts = int(time.time())
    sig = hmac.new(SECRET.encode(), f'{ts}.'.encode() + body, hashlib.sha256).hexdigest()
    return body, f't={ts},v1={sig}'


def _event(event_id='evt_1', session=None, event_type='checkout.session.completed'):
    session = session if session is not None else {
        'id': 'cs_1', 'mode': 'payment', 'payment_status': 'paid', 'currency': 'usd',
        'amount_total': PLAN.price_cents, 'customer': None,
        'metadata': {'user_id': 'user-1', 'plan_id': PLAN.plan_id},
    }
    return {'id': event_id, 'type': event_type, 'data': {'object': session}}


class _Request:
    def __init__(self, body, headers):
        self._body = body
        self.headers = headers

    async def body(self):
        return self._body


class _Events:
    def __init__(self, duplicate=False):
        self.docs = set()
        self.duplicate = duplicate

    async def insert_one(self, doc):
        if doc['_id'] in self.docs or self.duplicate:
            raise DuplicateKeyError('duplicate')
        self.docs.add(doc['_id'])

    async def delete_one(self, query):
        self.docs.discard(query['_id'])


def _wire(monkeypatch, events=None, grant=None):
    events = events or _Events()
    monkeypatch.setattr(payments, 'STRIPE_WEBHOOK_SECRET', SECRET)
    monkeypatch.setattr(payments, 'get_database', lambda: {'stripe_events': events})
    grant = grant or AsyncMock(return_value=(True, 'ok', {}))
    monkeypatch.setattr(payments.subscription_service, 'create_subscription', grant)
    return events, grant


class _Users:
    def __init__(self, email='buyer@example.com'):
        self.email = email

    async def find_one(self, query, projection=None):
        return {'email': self.email} if self.email else None


async def test_missing_secret_is_unavailable(monkeypatch):
    monkeypatch.setattr(payments, 'STRIPE_WEBHOOK_SECRET', None)
    with pytest.raises(HTTPException) as e:
        await payments.stripe_webhook(_Request(b'{}', {'Stripe-Signature': 't=1,v1=x'}))
    assert e.value.status_code == 503


async def test_bad_signature_is_rejected(monkeypatch):
    _wire(monkeypatch)
    body, _ = _signed(_event())
    with pytest.raises(HTTPException) as e:
        await payments.stripe_webhook(_Request(body, {'Stripe-Signature': 't=1,v1=forged'}))
    assert e.value.status_code == 400


async def test_paid_checkout_grants_premium_once_and_duplicates_are_ignored(monkeypatch):
    events, grant = _wire(monkeypatch)
    body, sig = _signed(_event())
    first = await payments.stripe_webhook(_Request(body, {'Stripe-Signature': sig}))
    second = await payments.stripe_webhook(_Request(body, {'Stripe-Signature': sig}))
    assert first['status'] == 'granted'
    assert second['status'] == 'duplicate'
    grant.assert_awaited_once()
    assert grant.await_args.kwargs['user_id'] == 'user-1'
    assert grant.await_args.kwargs['plan_id'] == PLAN.plan_id


async def test_unpaid_checkout_grants_nothing(monkeypatch):
    _, grant = _wire(monkeypatch)
    session = {**_event()['data']['object'], 'payment_status': 'unpaid'}
    body, sig = _signed(_event(session=session))
    result = await payments.stripe_webhook(_Request(body, {'Stripe-Signature': sig}))
    assert result['status'] == 'not_paid'
    grant.assert_not_awaited()


async def test_amount_mismatch_grants_nothing(monkeypatch):
    _, grant = _wire(monkeypatch)
    session = {**_event()['data']['object'], 'amount_total': 1}
    body, sig = _signed(_event(session=session))
    result = await payments.stripe_webhook(_Request(body, {'Stripe-Signature': sig}))
    assert result['status'] == 'amount_mismatch'
    grant.assert_not_awaited()


async def test_processing_failure_returns_500_and_releases_the_event_for_retry(monkeypatch):
    events, _ = _wire(monkeypatch, grant=AsyncMock(side_effect=RuntimeError('db down')))
    body, sig = _signed(_event('evt_retry'))
    with pytest.raises(HTTPException) as e:
        await payments.stripe_webhook(_Request(body, {'Stripe-Signature': sig}))
    assert e.value.status_code == 500
    assert 'evt_retry' not in events.docs


async def test_second_purchase_while_premium_is_active_needs_review(monkeypatch):
    _, grant = _wire(monkeypatch, grant=AsyncMock(return_value=(False, 'User already has an active subscription', None)))
    body, sig = _signed(_event('evt_review'))
    result = await payments.stripe_webhook(_Request(body, {'Stripe-Signature': sig}))
    assert result['status'] == 'needs_review'


async def test_card_brand_and_last4_are_looked_up_and_granted(monkeypatch):
    _, grant = _wire(monkeypatch)
    session = {**_event()['data']['object'], 'payment_intent': 'pi_1'}
    intent = {'payment_method': {'card': {'brand': 'visa', 'last4': '4242'}}}
    monkeypatch.setattr(payments.stripe.PaymentIntent, 'retrieve', lambda *a, **k: intent)
    body, sig = _signed(_event(session=session))
    result = await payments.stripe_webhook(_Request(body, {'Stripe-Signature': sig}))
    assert result['status'] == 'granted'
    assert grant.await_args.kwargs['card_brand'] == 'visa'
    assert grant.await_args.kwargs['card_last4'] == '4242'


async def test_no_payment_intent_grants_premium_without_card_details(monkeypatch):
    _, grant = _wire(monkeypatch)
    body, sig = _signed(_event())  # default session has no 'payment_intent' key
    result = await payments.stripe_webhook(_Request(body, {'Stripe-Signature': sig}))
    assert result['status'] == 'granted'
    assert grant.await_args.kwargs['card_brand'] is None
    assert grant.await_args.kwargs['card_last4'] is None


async def test_card_lookup_failure_still_grants_premium(monkeypatch):
    _, grant = _wire(monkeypatch)
    session = {**_event()['data']['object'], 'payment_intent': 'pi_err'}

    def _raise(*a, **k):
        raise RuntimeError('stripe unreachable')

    monkeypatch.setattr(payments.stripe.PaymentIntent, 'retrieve', _raise)
    body, sig = _signed(_event(session=session))
    result = await payments.stripe_webhook(_Request(body, {'Stripe-Signature': sig}))
    assert result['status'] == 'granted'
    assert grant.await_args.kwargs['card_brand'] is None
    assert grant.await_args.kwargs['card_last4'] is None


async def test_premium_confirmation_email_is_sent_once_on_grant(monkeypatch):
    subscription_data = {
        'amount_paid': PLAN.price_cents, 'currency': PLAN.currency, 'expiry_date': '2027-01-01T00:00:00+00:00',
    }
    _wire(monkeypatch, grant=AsyncMock(return_value=(True, 'ok', subscription_data)))
    monkeypatch.setattr(payments.subscription_service, 'get_users_collection', lambda: _Users())
    send_email = AsyncMock()
    monkeypatch.setattr(payments, 'send_premium_confirmation_email', send_email)

    body, sig = _signed(_event())
    result = await payments.stripe_webhook(_Request(body, {'Stripe-Signature': sig}))

    assert result['status'] == 'granted'
    send_email.assert_awaited_once()
    assert send_email.await_args.kwargs['to_email'] == 'buyer@example.com'
    assert send_email.await_args.kwargs['plan_name'] == PLAN.display_name
    assert send_email.await_args.kwargs['amount_paid_cents'] == PLAN.price_cents
    assert send_email.await_args.kwargs['currency'] == PLAN.currency
    assert send_email.await_args.kwargs['expiry_date'] == '2027-01-01T00:00:00+00:00'


async def test_premium_confirmation_email_not_sent_when_amount_mismatches(monkeypatch):
    _, grant = _wire(monkeypatch)
    send_email = AsyncMock()
    monkeypatch.setattr(payments, 'send_premium_confirmation_email', send_email)
    session = {**_event()['data']['object'], 'amount_total': 1}
    body, sig = _signed(_event(session=session))
    result = await payments.stripe_webhook(_Request(body, {'Stripe-Signature': sig}))
    assert result['status'] == 'amount_mismatch'
    send_email.assert_not_awaited()


async def test_premium_confirmation_email_not_sent_when_review_is_needed(monkeypatch):
    _wire(monkeypatch, grant=AsyncMock(return_value=(False, 'User already has an active subscription', None)))
    send_email = AsyncMock()
    monkeypatch.setattr(payments, 'send_premium_confirmation_email', send_email)
    body, sig = _signed(_event('evt_review_no_email'))
    result = await payments.stripe_webhook(_Request(body, {'Stripe-Signature': sig}))
    assert result['status'] == 'needs_review'
    send_email.assert_not_awaited()


async def test_premium_is_still_granted_if_the_confirmation_email_fails(monkeypatch):
    subscription_data = {'amount_paid': PLAN.price_cents, 'currency': PLAN.currency, 'expiry_date': None}
    _wire(monkeypatch, grant=AsyncMock(return_value=(True, 'ok', subscription_data)))
    monkeypatch.setattr(payments.subscription_service, 'get_users_collection', lambda: _Users())
    monkeypatch.setattr(payments, 'send_premium_confirmation_email', AsyncMock(side_effect=RuntimeError('resend down')))

    body, sig = _signed(_event())
    result = await payments.stripe_webhook(_Request(body, {'Stripe-Signature': sig}))

    assert result['status'] == 'granted'


async def test_premium_start_push_is_sent_once_on_grant(monkeypatch):
    subscription_data = {'amount_paid': PLAN.price_cents, 'currency': PLAN.currency, 'expiry_date': None}
    _wire(monkeypatch, grant=AsyncMock(return_value=(True, 'ok', subscription_data)))
    monkeypatch.setattr(payments.subscription_service, 'get_users_collection', lambda: _Users(email=None))
    push = AsyncMock()
    monkeypatch.setattr(payments.push_service, 'send_push', push)

    body, sig = _signed(_event())
    result = await payments.stripe_webhook(_Request(body, {'Stripe-Signature': sig}))

    assert result['status'] == 'granted'
    push.assert_awaited_once()
    assert push.await_args.args[0] == 'user-1'


async def test_premium_confirmation_email_skipped_when_user_has_no_email_on_file(monkeypatch):
    subscription_data = {'amount_paid': PLAN.price_cents, 'currency': PLAN.currency, 'expiry_date': None}
    _wire(monkeypatch, grant=AsyncMock(return_value=(True, 'ok', subscription_data)))
    monkeypatch.setattr(payments.subscription_service, 'get_users_collection', lambda: _Users(email=None))
    send_email = AsyncMock()
    monkeypatch.setattr(payments, 'send_premium_confirmation_email', send_email)

    body, sig = _signed(_event())
    result = await payments.stripe_webhook(_Request(body, {'Stripe-Signature': sig}))

    assert result['status'] == 'granted'
    send_email.assert_not_awaited()

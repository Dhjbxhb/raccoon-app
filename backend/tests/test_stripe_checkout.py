import os
os.environ.setdefault('JWT_SECRET_KEY', 'unit-test-only')

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from routes import payments
from models.subscription import get_sale_plan_by_id


pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

PLAN = get_sale_plan_by_id('monthly_premium')
USER = {'user_id': 'user-1', 'is_guest': False}
GOOD = {
    'plan_id': PLAN.plan_id,
    'success_url': 'http://localhost:3000/',
    'cancel_url': 'http://localhost:3000/premium?cancelled=true',
}


@pytest.fixture
def stripe_on(monkeypatch):
    monkeypatch.setattr(payments, 'STRIPE_ENABLED', True)
    monkeypatch.setenv('FRONTEND_URL', 'https://raccoon.example')
    monkeypatch.setenv('CORS_ORIGINS', 'http://localhost:3000')
    session = MagicMock(id='cs_test_1', url='https://checkout.stripe.test/cs_test_1')
    create = MagicMock(return_value=session)
    monkeypatch.setattr(payments.stripe.checkout.Session, 'create', create)
    return create


async def test_checkout_creates_a_one_time_session_for_the_plan_price(stripe_on):
    data = payments.CreateCheckoutRequest(**GOOD)
    result = await payments.create_checkout_session(data, USER)
    assert result == {'success': True, 'checkout_url': 'https://checkout.stripe.test/cs_test_1', 'session_id': 'cs_test_1'}
    kwargs = stripe_on.call_args.kwargs
    assert kwargs['mode'] == 'payment'
    assert kwargs['line_items'][0]['price_data']['unit_amount'] == PLAN.price_cents
    assert kwargs['metadata'] == {'user_id': 'user-1', 'plan_id': PLAN.plan_id}
    # A Stripe Customer must be created for every purchase, so the billing
    # portal and receipt history work afterwards.
    assert kwargs['customer_creation'] == 'always'


async def test_guests_cannot_buy_premium(stripe_on):
    with pytest.raises(HTTPException) as e:
        await payments.create_checkout_session(payments.CreateCheckoutRequest(**GOOD), {'user_id': 'g', 'is_guest': True})
    assert e.value.status_code == 403
    stripe_on.assert_not_called()


async def test_legacy_plan_cannot_be_purchased(stripe_on):
    data = payments.CreateCheckoutRequest(**{**GOOD, 'plan_id': 'lifetime_premium'})
    with pytest.raises(HTTPException) as e:
        await payments.create_checkout_session(data, USER)
    assert e.value.status_code == 400
    stripe_on.assert_not_called()


@pytest.mark.parametrize('url', [
    'https://evil.example/',
    'http://localhost:3000.evil.example/',
    'javascript:alert(1)',
])
async def test_return_urls_must_stay_on_our_site(stripe_on, url):
    data = payments.CreateCheckoutRequest(**{**GOOD, 'success_url': url})
    with pytest.raises(HTTPException) as e:
        await payments.create_checkout_session(data, USER)
    assert e.value.status_code == 400
    stripe_on.assert_not_called()


async def test_stripe_outage_is_a_safe_error(stripe_on):
    stripe_on.side_effect = RuntimeError('network')
    with pytest.raises(HTTPException) as e:
        await payments.create_checkout_session(payments.CreateCheckoutRequest(**GOOD), USER)
    assert e.value.status_code == 502


async def test_unconfigured_stripe_is_unavailable(monkeypatch):
    monkeypatch.setattr(payments, 'STRIPE_ENABLED', False)
    with pytest.raises(HTTPException) as e:
        await payments.create_checkout_session(payments.CreateCheckoutRequest(**GOOD), USER)
    assert e.value.status_code == 503

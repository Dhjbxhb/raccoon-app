import hashlib
import hmac
import time
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI


pytestmark = pytest.mark.unit
WEBHOOK_PATH = "/api/payments/webhook/stripe"
SIGNING_SECRET = "webhook-test-secret"
EVENT = b'{"id":"evt_test","type":"checkout.session.completed","data":{"object":{}}}'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verify_enabled", "secret", "delivery", "expected_status", "expected_detail"),
    [
        (False, SIGNING_SECRET, "valid", 503, "Stripe webhook unavailable"),
        (True, None, "valid", 503, "Stripe webhook unavailable"),
        (True, SIGNING_SECRET, "missing", 400, "Invalid Stripe webhook"),
        (True, SIGNING_SECRET, "invalid", 400, "Invalid Stripe webhook"),
        (True, SIGNING_SECRET, "tampered", 400, "Invalid Stripe webhook"),
        (True, SIGNING_SECRET, "stale", 400, "Invalid Stripe webhook"),
        (True, SIGNING_SECRET, "valid", 503, "Stripe webhook processing paused"),
    ],
)
async def test_webhook_containment(
    monkeypatch, verify_enabled, secret, delivery, expected_status, expected_detail
):
    monkeypatch.setenv("JWT_SECRET_KEY", "isolated-webhook-unit-test")
    from routes import payments

    monkeypatch.setattr(payments, "STRIPE_ENABLED", True)
    monkeypatch.setattr(payments, "STRIPE_WEBHOOK_VERIFY_ENABLED", verify_enabled)
    monkeypatch.setattr(payments, "STRIPE_WEBHOOK_SECRET", secret)
    process_event = AsyncMock()
    monkeypatch.setattr(payments, "process_stripe_event", process_event)

    timestamp = int(time.time()) - (3600 if delivery == "stale" else 0)
    signed_payload = str(timestamp).encode() + b"." + EVENT
    signature = hmac.new(SIGNING_SECRET.encode(), signed_payload, hashlib.sha256).hexdigest()
    if delivery == "invalid":
        signature = "invalid"
    headers = {}
    if delivery != "missing":
        headers["Stripe-Signature"] = f"t={timestamp},v1={signature}"
    body = EVENT + b" " if delivery == "tampered" else EVENT

    app = FastAPI()
    app.include_router(payments.router, prefix="/api")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(WEBHOOK_PATH, content=body, headers=headers)

    assert response.status_code == expected_status
    assert response.json() == {"detail": expected_detail}
    process_event.assert_not_called()

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from services import email_service


pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
RECIPIENT = 'isolated-email-recipient@example.com'
CODE = '761984'
CREDENTIAL = 'synthetic-resend-credential'
TOKEN = 'synthetic-authentication-token'
CONTENT = '<html>synthetic email content</html>'
PROVIDER_DETAILS = f'{RECIPIENT} {CODE} {CREDENTIAL} {TOKEN} {CONTENT}'


def assert_private_logs(caplog):
    emitted = '\n'.join(record.getMessage() for record in caplog.records)
    assert not any(value in emitted for value in (RECIPIENT, CODE, CREDENTIAL, TOKEN, CONTENT)), (
        'Captured logs exposed authentication material'
    )
    assert not any(record.exc_info for record in caplog.records)


def use_provider(monkeypatch, handler):
    def client_factory(**kwargs):
        assert kwargs == {'timeout': 10.0}
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False, **kwargs)

    monkeypatch.setattr(email_service, 'RESEND_API_KEY', CREDENTIAL)
    monkeypatch.setattr(email_service, 'httpx', SimpleNamespace(
        AsyncClient=client_factory,
        TimeoutException=httpx.TimeoutException,
        RequestError=httpx.RequestError,
    ))


@pytest.mark.parametrize(('send', 'purpose', 'subject'), [
    (email_service.send_password_reset_email, 'password_reset', 'Your Raccoon App password reset code 🦝'),
    (email_service.send_verification_email, 'verification', 'Your Raccoon App verification code 🦝'),
])
async def test_accepted_email_keeps_payload_and_uses_safe_debug_log(monkeypatch, caplog, send, purpose, subject):
    requests = []

    def provider(request):
        requests.append(request)
        logging.getLogger('httpcore.http11').debug('Response headers %s', PROVIDER_DETAILS)
        return httpx.Response(202, headers={'X-Test': TOKEN})

    use_provider(monkeypatch, provider)
    with caplog.at_level(logging.DEBUG):
        assert await send(RECIPIENT, CODE) is None

    request, = requests
    assert request.method == 'POST' and str(request.url) == email_service.RESEND_API_URL
    assert request.headers['Authorization'] == f'Bearer {CREDENTIAL}'
    payload = json.loads(request.content)
    assert payload['from'] == email_service.EMAIL_FROM
    assert payload['to'] == [RECIPIENT]
    assert payload['subject'] == subject
    assert CODE in payload['html']
    assert f'Email send accepted ({purpose})' in caplog.messages
    assert_private_logs(caplog)


@pytest.mark.parametrize(('failure', 'expected'), [
    ('response', 'provider_http_error, status=503'),
    ('timeout', 'provider_timeout'),
    ('transport', 'provider_transport_error'),
    ('unexpected', 'provider_error'),
    ('unconfigured', 'provider_not_configured'),
])
@pytest.mark.parametrize(('send', 'purpose'), [
    (email_service.send_password_reset_email, 'password_reset'),
    (email_service.send_verification_email, 'verification'),
])
async def test_failed_email_uses_safe_category_instead_of_provider_details(
    monkeypatch, caplog, failure, expected, send, purpose,
):
    calls = []

    def provider(request):
        calls.append(request)
        logging.getLogger('httpcore.connection').debug('Transport details %s', PROVIDER_DETAILS)
        logging.getLogger('httpcore.proxy').error('Transport error %s', PROVIDER_DETAILS)
        if failure == 'response':
            return httpx.Response(503, text=PROVIDER_DETAILS, headers={'X-Test': TOKEN})
        if failure == 'timeout':
            raise httpx.ReadTimeout(PROVIDER_DETAILS, request=request)
        if failure == 'transport':
            raise httpx.ConnectError(PROVIDER_DETAILS, request=request)
        raise RuntimeError(PROVIDER_DETAILS)

    use_provider(monkeypatch, provider)
    if failure == 'unconfigured':
        monkeypatch.setattr(email_service, 'RESEND_API_KEY', None)

    with caplog.at_level(logging.DEBUG):
        assert await send(RECIPIENT, CODE) is None

    assert len(calls) == (0 if failure == 'unconfigured' else 1)
    assert any(f'({expected})' in message for message in caplog.messages)
    assert f'Email send unsuccessful ({purpose})' in caplog.messages
    assert_private_logs(caplog)


@pytest.mark.parametrize('cancel_send', [False, True])
async def test_transport_log_filter_is_scoped_to_email_task(monkeypatch, caplog, cancel_send):
    reached_provider = asyncio.Event()
    release_provider = asyncio.Event()
    transport_log = logging.getLogger('httpcore.http11')

    async def provider(_request):
        reached_provider.set()
        await release_provider.wait()
        transport_log.debug('Email response trace %s', PROVIDER_DETAILS)
        return httpx.Response(200)

    use_provider(monkeypatch, provider)

    async def send():
        try:
            await email_service.send_verification_email(RECIPIENT, CODE)
        finally:
            transport_log.debug('Transport trace after email task finished')

    with caplog.at_level(logging.DEBUG):
        task = asyncio.create_task(send())
        await asyncio.wait_for(reached_provider.wait(), timeout=3)
        transport_log.debug('Concurrent non-email transport trace')
        if cancel_send:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            release_provider.set()
            await task

    assert 'Concurrent non-email transport trace' in caplog.messages
    assert 'Transport trace after email task finished' in caplog.messages
    assert_private_logs(caplog)


@pytest.fixture
def auth_app(monkeypatch):
    from routes import auth

    users = SimpleNamespace(
        find_one=AsyncMock(return_value={'user_id': 'test-member', 'email': RECIPIENT}),
        update_one=AsyncMock(return_value=SimpleNamespace(matched_count=1)),
        insert_one=AsyncMock(),
    )
    monkeypatch.setattr(auth, 'get_users_collection', lambda: users)
    monkeypatch.setattr(auth, '_generate_code_pair', lambda: (CODE, 'synthetic-code-hash'))
    app = FastAPI()
    app.include_router(auth.router, prefix='/api')
    return app, auth, users


@pytest.mark.parametrize(('route', 'payload', 'message'), [
    ('forgot-password', {'email': RECIPIENT}, 'If an account exists with this email, a reset code has been sent.'),
    ('resend-verification-email', None, 'Verification code sent'),
])
async def test_provider_failure_preserves_auth_response(auth_app, monkeypatch, caplog, route, payload, message):
    app, auth, users = auth_app
    monkeypatch.setattr(auth, 'verify_token', AsyncMock(return_value={'user_id': 'test-member'}))
    use_provider(monkeypatch, lambda request: httpx.Response(503, text=PROVIDER_DETAILS))

    with caplog.at_level(logging.DEBUG):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as http:
            response = await http.post(f'/api/auth/{route}', json=payload)

    assert response.status_code == 200
    assert response.json() == {'message': message}
    users.update_one.assert_awaited_once()
    assert_private_logs(caplog)


async def test_signup_verification_exception_does_not_escape_into_logs(auth_app, monkeypatch, caplog):
    app, auth, users = auth_app
    users.find_one.return_value = None
    monkeypatch.setattr(auth.AuthService, 'hash_password', Mock(return_value='synthetic-password-hash'))
    monkeypatch.setattr(auth, 'send_verification_email', AsyncMock(side_effect=RuntimeError(PROVIDER_DETAILS)))
    payload = {
        'username': 'SyntheticMember', 'email': RECIPIENT, 'password': 'Synthetic-Password7',
        'date_of_birth': '2000-01-01', 'gender': 'female', 'terms_accepted': True,
        'country': 'United States', 'country_code': 'US',
    }

    with caplog.at_level(logging.DEBUG):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as http:
            response = await http.post('/api/auth/signup', json=payload)

    assert response.status_code == 200
    assert response.json()['user']['email'] == RECIPIENT
    auth.send_verification_email.assert_awaited_once_with(RECIPIENT, CODE)
    assert 'Signup email verification failed (verification_error)' in caplog.messages
    assert_private_logs(caplog)

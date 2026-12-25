import asyncio
import logging
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import dotenv
import httpx
import pytest

from test_realtime_monitoring import isolated_server
from test_socket_ownership import Actor


SYNTHETIC_IP = '203.0.113.5'
GUEST_REQUEST = {'gender': 'female', 'browser_locale': 'de-DE'}
SIGNUP_REQUEST = {
    'username': 'SyntheticUser', 'email': 'synthetic@example.com',
    'password': 'Synthetic-Password7', 'date_of_birth': '2000-01-01',
    'gender': 'female', 'terms_accepted': True,
}
SOCIAL_REQUEST = {'uid': 'synthetic-uid', 'email': 'synthetic@example.com', 'idToken': 'synthetic-token'}
GERMANY = {'country': 'Germany', 'country_code': 'DE', 'country_flag': '🇩🇪'}
FRANCE = {'country': 'France', 'country_code': 'FR', 'country_flag': '🇫🇷'}


@pytest.fixture
def auth_app(monkeypatch):
    monkeypatch.setenv('JWT_SECRET_KEY', 'isolated-auth-geolocation-test-signing-key')
    monkeypatch.setattr(dotenv, 'load_dotenv', Mock())
    import server
    from routes import auth

    accounts = Mock(find_one=AsyncMock(return_value=None), insert_one=AsyncMock(), update_one=AsyncMock())
    monkeypatch.setattr(auth, 'get_users_collection', lambda: accounts)
    monkeypatch.setattr(auth, 'get_guests_collection', lambda: accounts)
    monkeypatch.setattr(auth, 'verify_firebase_id_token', Mock(return_value={
        'uid': 'verified-synthetic-uid', 'email': 'synthetic@example.com',
    }))
    monkeypatch.setattr(auth, 'send_verification_email', AsyncMock())
    monkeypatch.setattr(auth.AuthService, 'hash_password', Mock(return_value='synthetic-hash'))
    monkeypatch.setattr(auth.CountryService, 'get_country_from_ip',
                        Mock(side_effect=AssertionError('Authentication must use the async lookup')))
    return server.app, accounts, auth


def stub_providers(monkeypatch, handler, transport_class=httpx.MockTransport):
    from services import country_service

    # Patch only the country service's HTTP client. No provider traffic leaves the test.
    def client_factory(**settings):
        assert settings == {'verify': True, 'follow_redirects': False}
        return httpx.AsyncClient(transport=transport_class(handler), trust_env=False, **settings)

    monkeypatch.setattr(country_service, 'httpx', SimpleNamespace(
        AsyncClient=client_factory,
        TimeoutException=httpx.TimeoutException,
    ))


def client_for(app, ip=SYNTHETIC_IP):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(ip, 43210)),
        base_url='http://isolated.test',
    )


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(('route', 'payload', 'is_guest'), [
    ('signup', SIGNUP_REQUEST, False),
    ('guest', GUEST_REQUEST, True),
    ('google', SOCIAL_REQUEST, False),
    ('social', {**SOCIAL_REQUEST, 'provider': 'google'}, False),
])
async def test_auth_routes_persist_and_return_geolocation(auth_app, monkeypatch, route, payload, is_guest):
    app, accounts, auth = auth_app
    requests = []

    def provider(request):
        requests.append(request)
        return httpx.Response(200, json={'country_name': 'France', 'country_code': 'fr'})

    stub_providers(monkeypatch, provider)
    async with client_for(app) as client:
        response = await client.post(f'/api/auth/{route}', json=payload)

    assert response.status_code == 200
    body = response.json()
    claims = auth.AuthService.decode_token(body['token'])
    stored = accounts.insert_one.await_args.args[0]
    assert claims['is_guest'] is is_guest
    assert claims['user_id'] == stored['guest_id' if is_guest else 'user_id']
    assert {key: body['user'][key] for key in FRANCE} == FRANCE
    assert {key: stored[key] for key in FRANCE} == FRANCE
    assert [(request.url.scheme, request.url.host) for request in requests] == [('https', 'ipapi.co')]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize('username', [None, '', '   '])
async def test_signup_without_a_username_assigns_a_random_default(auth_app, monkeypatch, username):
    """Display name is optional at signup (PDF 3.3): omitting it, or sending
    blank/whitespace, must still succeed and assign a random default rather
    than requiring one."""
    app, accounts, auth = auth_app

    def provider(request):
        return httpx.Response(200, json={'country_name': 'France', 'country_code': 'fr'})

    stub_providers(monkeypatch, provider)
    payload = {**SIGNUP_REQUEST}
    if username is None:
        del payload['username']
    else:
        payload['username'] = username

    async with client_for(app) as client:
        response = await client.post('/api/auth/signup', json=payload)

    assert response.status_code == 200
    body = response.json()
    stored = accounts.insert_one.await_args.args[0]
    assert stored['username'].startswith('User') and stored['username'] != 'SyntheticUser'
    assert body['user']['username'] == stored['username']


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(('scenario', 'expected', 'hosts'), [
    ('primary-unavailable', FRANCE, ['ipapi.co', 'ipwho.is']),
    ('timeout', FRANCE, ['ipapi.co', 'ipwho.is']),
    ('invalid-certificate', FRANCE, ['ipapi.co', 'ipwho.is']),
    ('downgrade-redirect', FRANCE, ['ipapi.co', 'ipwho.is']),
    ('failure', GERMANY, ['ipapi.co', 'ipwho.is']),
    ('invalid', GERMANY, ['ipapi.co', 'ipwho.is']),
    ('private', GERMANY, []),
    ('default', {'country_code': 'US'}, ['ipapi.co', 'ipwho.is']),
])
async def test_geo_fallbacks(auth_app, monkeypatch, caplog, scenario, expected, hosts):
    app, accounts, _ = auth_app
    attempted = []
    caplog.set_level(logging.DEBUG)

    def provider(request):
        attempted.append((request.url.scheme, request.url.host))
        assert request.extensions['timeout']['read'] == 5
        logging.getLogger('httpcore.http11').debug("Synthetic request to %s", request.url)
        if scenario in ('primary-unavailable', 'timeout', 'invalid-certificate', 'downgrade-redirect'):
            if len(attempted) == 2:
                return httpx.Response(200, json={'success': True, 'country': 'France', 'country_code': 'FR'})
            if scenario == 'timeout':
                raise httpx.ReadTimeout(f'Synthetic timeout for {request.url}', request=request)
            if scenario == 'invalid-certificate':
                raise httpx.ConnectError(
                    f'Synthetic TLS failure for {request.url}', request=request,
                ) from ssl.SSLCertVerificationError('Untrusted synthetic certificate')
            if scenario == 'downgrade-redirect':
                return httpx.Response(302, headers={'Location': f'http://redirect.invalid/{SYNTHETIC_IP}'})
            return httpx.Response(503)
        if scenario == 'failure':
            raise httpx.ConnectError(f'Synthetic failure for {request.url}', request=request)
        if scenario == 'invalid':
            return httpx.Response(200, json=[] if len(attempted) == 1 else {'country': 'Missing code'})
        return httpx.Response(503)

    stub_providers(monkeypatch, provider)
    async with client_for(app, ip='127.0.0.1' if scenario == 'private' else SYNTHETIC_IP) as client:
        body = {'gender': 'female'} if scenario == 'default' else GUEST_REQUEST
        response = await client.post('/api/auth/guest', json=body)

    assert response.status_code == 200
    assert attempted == [('https', host) for host in hosts]
    assert SYNTHETIC_IP not in caplog.text
    assert GUEST_REQUEST['browser_locale'] not in caplog.text
    assert any(record.name == 'httpx' and '/api/auth/guest' in record.getMessage() for record in caplog.records)
    assert {key: response.json()['user'][key] for key in expected} == expected
    assert {key: accounts.insert_one.await_args.args[0][key] for key in expected} == expected


@pytest.mark.unit
@pytest.mark.asyncio
async def test_auth_falls_back_when_tls_client_cannot_be_created(auth_app, monkeypatch, caplog):
    app, accounts, _ = auth_app
    from services import country_service

    factory = Mock(side_effect=OSError('Synthetic CA path /private/certificates'))
    monkeypatch.setattr(country_service, 'httpx', SimpleNamespace(AsyncClient=factory))
    async with client_for(app) as client:
        response = await client.post('/api/auth/guest', json=GUEST_REQUEST)

    assert response.status_code == 200
    factory.assert_called_once_with(verify=True, follow_redirects=False)
    assert accounts.insert_one.await_args.args[0]['country_code'] == 'DE'
    assert '/private/certificates' not in caplog.text


@pytest.mark.unit
def test_legacy_sync_lookup_skips_plaintext_provider_and_redirect(monkeypatch):
    from services.country_service import CountryService, detect_country

    attempted = []
    primary, fallback = CountryService.PROVIDERS
    monkeypatch.setattr(CountryService, 'PROVIDERS', [
        {**primary, 'url': 'http://insecure.invalid/{ip}'}, primary, fallback,
    ])

    def provider(request):
        attempted.append((request.url.scheme, request.url.host))
        if request.url.host == 'ipapi.co':
            return httpx.Response(302, headers={'Location': 'http://redirect.invalid/'})
        return httpx.Response(200, json={'success': True, 'country': 'France', 'country_code': 'FR'})

    stub_providers(monkeypatch, provider)
    assert detect_country(SYNTHETIC_IP, 'de-DE')['countryCode'] == 'FR'
    assert attempted == [('https', 'ipapi.co'), ('https', 'ipwho.is')]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_signup_with_selected_country_bypasses_geolocation(auth_app, monkeypatch):
    app, _, auth = auth_app
    lookup = AsyncMock()
    monkeypatch.setattr(auth.CountryService, 'get_country_from_ip_async', lookup)
    async with client_for(app) as client:
        response = await client.post('/api/auth/signup', json={**SIGNUP_REQUEST, **GERMANY})
    assert response.status_code == 200
    assert response.json()['user']['country_code'] == 'DE'
    lookup.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cancelled_provider_lookup_releases_client_without_creating_guest(auth_app, monkeypatch):
    app, accounts, _ = auth_app
    entered, released = asyncio.Event(), asyncio.Event()
    requests = []

    class Transport(httpx.MockTransport):
        async def aclose(self):
            await super().aclose()
            released.set()

    async def wait_for_cancellation(request):
        requests.append(request)
        entered.set()
        await asyncio.Future()

    stub_providers(monkeypatch, wait_for_cancellation, transport_class=Transport)
    async with client_for(app) as client:
        guest = asyncio.create_task(client.post('/api/auth/guest', json=GUEST_REQUEST))
        try:
            await asyncio.wait_for(entered.wait(), 2)
        finally:
            guest.cancel()
            with pytest.raises(asyncio.CancelledError):
                await guest

    assert released.is_set()
    assert len(requests) == 1
    accounts.insert_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_two_slow_auth_requests_allow_health_and_realtime_progress(monkeypatch):
    async with isolated_server(monkeypatch, enabled=False) as (address, _, _, auth_service):
        from routes import auth
        from websocket import socket_handlers as handlers

        accounts = Mock(find_one=AsyncMock(return_value=None), insert_one=AsyncMock())
        monkeypatch.setattr(auth, 'get_guests_collection', lambda: accounts)
        monkeypatch.setattr(auth.CountryService, 'get_country_from_ip',
                            Mock(side_effect=AssertionError('Authentication must use the async lookup')))
        handlers.stats_service.process_heartbeat = AsyncMock(return_value=0)
        handlers.stats_service.get_user_stats = AsyncMock(return_value={'total_time_spent': 0})
        both_entered, release = asyncio.Event(), asyncio.Event()
        requests = []

        async def slow_provider(request):
            requests.append(request)
            if len(requests) == 2:
                both_entered.set()
            await release.wait()
            return httpx.Response(200, json={'country_name': 'France', 'country_code': 'FR'})

        stub_providers(monkeypatch, slow_provider)
        actor = Actor()
        actor.events['heartbeat_ack'] = asyncio.Queue()
        actor.client.on('heartbeat_ack', actor.events['heartbeat_ack'].put_nowait)
        try:
            await actor.connect(address)
            await actor.authenticate(auth_service.create_token('synthetic-one', is_guest=True))
            async with httpx.AsyncClient(base_url=address, trust_env=False) as client:
                guests = [asyncio.create_task(client.post(
                    '/api/auth/guest', json=GUEST_REQUEST, headers={'X-Forwarded-For': SYNTHETIC_IP},
                )) for _ in range(2)]
                try:
                    await asyncio.wait_for(both_entered.wait(), 2)
                    health = await client.get('/api/health/live')
                    assert health.status_code == 200
                    await actor.call('heartbeat')
                    assert (await actor.receive('heartbeat_ack'))['success']
                    assert all(not guest.done() for guest in guests)
                finally:
                    release.set()
                    responses = await asyncio.gather(*guests)

            assert all(response.status_code == 200 for response in responses)
            assert all(response.json()['user']['country_code'] == 'FR' for response in responses)
            assert len({response.json()['user']['guest_id'] for response in responses}) == 2
            assert accounts.insert_one.await_count == 2
        finally:
            await actor.client.disconnect()

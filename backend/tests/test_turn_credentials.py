import base64
import hashlib
import hmac
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI


pytestmark = pytest.mark.unit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session", "is_guest", "expected_status"),
    [
        ("anonymous", False, 401),
        ("expired", False, 401),
        ("revoked", True, 401),
        ("missing_account", False, 401),
        ("banned", True, 403),
        ("active", False, 200),
        ("active", True, 200),
        ("relay_disabled", True, 200),
    ],
)
async def test_turn_credential_issuance(monkeypatch, session, is_guest, expected_status):
    monkeypatch.setenv("JWT_SECRET_KEY", "isolated-turn-unit-test")
    from middleware import auth_middleware
    from routes import turn
    from services import ban_service
    from services.auth_service import AuthService

    secret = "" if session == "relay_disabled" else "isolated-turn-secret"
    monkeypatch.setattr(turn, "TURN_SECRET", secret)
    monkeypatch.setattr(turn, "TURN_SERVER_HOST", "turn.example.test")

    user_id = "test-account"
    token = AuthService.create_token(user_id, is_guest=is_guest, days=-1 if session == "expired" else 7)
    account = {"is_banned": session == "banned"}
    if session == "revoked":
        account["token_valid_after"] = AuthService.decode_token(token)["iat"] + 1

    users = AsyncMock()
    guests = AsyncMock()
    collection = guests if is_guest else users
    collection.find_one.return_value = None if session == "missing_account" else account
    for module in (auth_middleware, ban_service):
        monkeypatch.setattr(module, "get_users_collection", lambda: users)
        monkeypatch.setattr(module, "get_guests_collection", lambda: guests)

    app = FastAPI()
    app.include_router(turn.router, prefix="/api")
    headers = {} if session == "anonymous" else {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/turn-credentials", headers=headers)

    assert response.status_code == expected_status
    data = response.json()
    if expected_status != 200:
        assert "credential" not in data
        return

    assert response.headers["Cache-Control"] == "private, no-store"
    id_field = "guest_id" if is_guest else "user_id"
    collection.find_one.assert_any_await({id_field: user_id}, {"_id": 0})
    if not secret:
        assert data == {"iceServers": []}
        return

    digest = hmac.new(secret.encode(), data["username"].encode(), hashlib.sha1).digest()
    assert data["credential"] == base64.b64encode(digest).decode()
    assert data["ttl"] == turn.TURN_CRED_TTL_SECONDS
    assert data["uris"] == [
        "turn:turn.example.test:3478?transport=udp",
        "turn:turn.example.test:3478?transport=tcp",
    ]

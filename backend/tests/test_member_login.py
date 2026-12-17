import asyncio
from datetime import datetime, timedelta, timezone
from threading import Event, get_ident
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI


pytestmark = pytest.mark.unit
TEST_EMAIL = "member@example.com"
TEST_PASSWORD = "isolated-member-test-password"


@pytest.fixture
def auth_route(monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "isolated-member-test-jwt-signing-key")
    from routes import auth

    return auth


@pytest.fixture(scope="module")
def password_hash():
    import bcrypt

    return bcrypt.hashpw(TEST_PASSWORD.encode(), bcrypt.gensalt(rounds=12)).decode()


@pytest.mark.asyncio
@pytest.mark.parametrize(("scenario", "expected_status", "detail"), [
    ("valid", 200, None),
    ("wrong_password", 401, "Invalid email or password"),
    ("unknown", 401, "Invalid email or password"),
    ("banned", 403, "Your account has been banned: Synthetic ban"),
    ("expired_ban", 200, None),
    ("expired_premium", 200, None),
])
async def test_member_login_contract(auth_route, password_hash, monkeypatch, scenario, expected_status, detail):
    from services import ban_service, premium_service

    now = datetime.now(timezone.utc)
    account = {
        "user_id": "isolated-member", "email": TEST_EMAIL, "username": "TestMember",
        "password_hash": password_hash, "country": "United States", "gender": "female",
        "email_verified": True, "is_admin": True, "created_at": now.isoformat(),
        "premium_status": True, "premium_tier": "lifetime",
        "is_banned": scenario in {"banned", "expired_ban"},
        "ban_reason": "Synthetic ban",
    }
    if scenario == "expired_ban":
        account["ban_expires_at"] = (now - timedelta(days=1)).isoformat()
    if scenario == "expired_premium":
        account["premium_expires_at"] = (now - timedelta(days=1)).isoformat()

    users = Mock()
    users.find_one = AsyncMock(side_effect=lambda *_: None if scenario == "unknown" else dict(account))
    users.update_one = AsyncMock(return_value=Mock(modified_count=1))
    for module in (auth_route, ban_service, premium_service):
        monkeypatch.setattr(module, "get_users_collection", lambda: users)

    app = FastAPI()
    app.include_router(auth_route.router, prefix="/api")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/auth/login", json={
            "email": "MEMBER@example.com",
            "password": "wrong-password" if scenario == "wrong_password" else TEST_PASSWORD,
        })

    assert response.status_code == expected_status
    users.find_one.assert_any_await({"email": TEST_EMAIL}, {"_id": 0})
    if detail:
        assert response.json() == {"detail": detail}
        assert users.update_one.await_count == 0
        return

    body = response.json()
    assert "password_hash" not in body["user"]
    assert body["user"]["email_verified"] is True
    assert body["user"]["is_premium"] is (scenario != "expired_premium")
    claims = auth_route.AuthService.decode_token(body["token"])
    assert claims["user_id"] == account["user_id"]
    assert claims["is_guest"] is False
    assert claims["is_admin"] is True
    assert claims["exp"] - claims["iat"] == 7 * 86400
    activity_query, activity_update = users.update_one.await_args.args
    assert activity_query == {"email": TEST_EMAIL}
    assert activity_update["$set"]["failed_login_attempts"] == 0
    assert "last_login" in activity_update["$set"]
    if scenario == "expired_ban":
        assert users.update_one.await_args_list[0].args[1]["$set"]["is_banned"] is False
    if scenario == "expired_premium":
        assert users.update_one.await_args_list[0].args[1]["$set"]["premium_status"] is False


@pytest.mark.asyncio
async def test_member_password_cancellation_preserves_worker_limit(auth_route, monkeypatch):
    loop = asyncio.get_running_loop()
    owner_thread = get_ident()
    started = asyncio.Event()
    release = Event()
    calls = []

    def verify(password, _password_hash):
        calls.append((password, get_ident()))
        if password == "running":
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
        return True

    monkeypatch.setattr(auth_route.AuthService, "verify_password", staticmethod(verify))
    limiter = auth_route._member_login_verification_limiter
    first = asyncio.create_task(auth_route._verify_member_password("running", "unused"))
    pending = []
    try:
        # Receiving this signal on the loop while bcrypt is held verifies responsiveness.
        await asyncio.wait_for(started.wait(), timeout=2)
        queued = asyncio.create_task(auth_route._verify_member_password("abandoned", "unused"))
        pending.append(queued)
        async with asyncio.timeout(2):
            while limiter.statistics().tasks_waiting != 1:
                await asyncio.sleep(0)

        for task in (first, queued):
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        last = asyncio.create_task(auth_route._verify_member_password("next", "unused"))
        pending.append(last)
        async with asyncio.timeout(2):
            while limiter.statistics().tasks_waiting != 2:
                await asyncio.sleep(0)
        assert limiter.borrowed_tokens == 1
        assert [entry[0] for entry in calls] == ["running"]

        release.set()
        assert await asyncio.wait_for(last, timeout=2)
        assert [entry[0] for entry in calls] == ["running", "next"]
        assert all(thread_id != owner_thread for _, thread_id in calls)
        assert limiter.borrowed_tokens == 0
    finally:
        release.set()
        await asyncio.gather(first, *pending, return_exceptions=True)

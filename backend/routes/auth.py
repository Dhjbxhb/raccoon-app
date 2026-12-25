import asyncio
from threading import Event

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, HTTPException, status, Depends, Request, BackgroundTasks
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, EmailStr
from pymongo.errors import PyMongoError
from services.auth_service import AuthService, new_revocation_cutoff
from services.db_service import get_users_collection, get_guests_collection
from services.country_service import CountryService
from models.user import User, UserResponse
from models.guest import Guest, GuestResponse
from utils.validators import validate_age, validate_password, validate_username
from middleware.auth_middleware import verify_token
from services.premium_service import premium_service
from services.firebase_service import verify_firebase_id_token
from services.ban_service import ban_service
from services.email_service import send_password_reset_email, send_verification_email
import secrets
import hashlib


def _generate_code_pair() -> tuple[str, str]:
    """Returns (raw_code, code_hash). A 6-digit numeric code; only the hash is ever stored."""
    raw_code = ''.join(secrets.choice('0123456789') for _ in range(6))
    code_hash = hashlib.sha256(raw_code.encode()).hexdigest()
    return raw_code, code_hash


def _normalize_email(email) -> str:
    """Lower-case + trim so that lookups and storage are case-insensitive -
    otherwise "Foo@x.com" at signup never matches "foo@x.com" at login /
    password reset and the account looks like it doesn't exist."""
    return (email or "").strip().lower()


PASSWORD_RESET_CODE_TTL_MINUTES = 15
EMAIL_VERIFICATION_CODE_TTL_MINUTES = 15
MAX_CODE_ATTEMPTS = 5
import uuid
from datetime import datetime, timedelta, timezone
import random
import logging

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["authentication"])


async def _run_background_email(coro, failure_log_message: str) -> None:
    """Await an already-scheduled email-send coroutine as a background task.

    The real send functions never raise (they catch provider errors
    internally), but this still must not let an unexpected failure surface
    after the response has already gone out - there's no request left to
    carry an error back to.
    """
    try:
        await coro
    except Exception:
        logger.warning(failure_log_message)

class SignupRequest(BaseModel):
    email: EmailStr
    username: str | None = None
    password: str
    gender: str
    date_of_birth: str
    country: str | None = None
    country_code: str | None = None
    country_flag: str | None = None
    browser_locale: str | None = None
    terms_accepted: bool = False
    privacy_accepted: bool = False

class LoginRequest(BaseModel):
    email: EmailStr
    password: str


_member_login_verification_limiter = CapacityLimiter(1)


def _observe_cancelled_verification(task):
    if not task.cancelled() and task.exception() is not None:
        logger.warning("Password verification failed after a member login was cancelled")


async def _verify_member_password(password: str, password_hash: str) -> bool:
    cancelled = Event()

    def verify():
        return not cancelled.is_set() and AuthService.verify_password(password, password_hash)

    # Keep the limiter token with the worker task when asyncio cancels the request.
    verification = asyncio.create_task(to_thread.run_sync(
        verify, limiter=_member_login_verification_limiter
    ))
    try:
        return await asyncio.shield(verification)
    except asyncio.CancelledError:
        cancelled.set()
        verification.add_done_callback(_observe_cancelled_verification)
        raise


class GuestRequest(BaseModel):
    gender: str
    browser_locale: str | None = None

class AuthResponse(BaseModel):
    token: str
    user: UserResponse | GuestResponse

@router.post("/signup", response_model=AuthResponse)
async def signup(data: SignupRequest, request: Request, background_tasks: BackgroundTasks):
    """Register new user"""
    users = get_users_collection()
    
    # Validate terms acceptance
    if not data.terms_accepted:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You must agree to the Terms of Service to register"
        )
    
    # Validate age
    if not validate_age(data.date_of_birth):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You must be 18 or older to register"
        )
    
    # Validate password
    is_valid, message = validate_password(data.password)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=message
        )
    
    data.email = _normalize_email(data.email)

    # Check if email exists
    existing_user = await users.find_one({"email": data.email}, {"_id": 0})
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered"
        )

    # Display name is optional (PDF 3.3): validate and check uniqueness only
    # when the user actually provided one. Otherwise assign a random default,
    # matching the pattern already used for Google and guest accounts.
    stripped_username = (data.username or "").strip()
    if stripped_username:
        is_valid, message = validate_username(stripped_username)
        if not is_valid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=message
            )
        existing_username = await users.find_one({"username": stripped_username}, {"_id": 0})
        if existing_username:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Username already taken"
            )
        username = stripped_username
    else:
        username = f"User{random.randint(1000, 9999)}"
        while await users.find_one({"username": username}, {"_id": 0}):
            username = f"User{random.randint(1000, 9999)}"

    # Validate gender
    if data.gender.lower() not in ['male', 'female', 'any']:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please select a valid gender"
        )

    # Validate date of birth (must be 18+)
    if not validate_age(data.date_of_birth):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You must be 18 or older to use Raccoon"
        )

    # Country: use what the user picked in the form, else auto-detect from IP
    if data.country and data.country_code:
        country_info = {
            'country': data.country,
            'countryCode': data.country_code.upper(),
            'flag': data.country_flag or '',
        }
    else:
        client_ip = request.client.host
        forwarded_for = request.headers.get('X-Forwarded-For')
        if forwarded_for:
            client_ip = forwarded_for.split(',')[0].strip()
        country_info = await CountryService.get_country_from_ip_async(client_ip, data.browser_locale)
    
    # Create user
    user_id = str(uuid.uuid4())
    password_hash = AuthService.hash_password(data.password)
    now = datetime.now(timezone.utc)
    
    user_dict = {
        "user_id": user_id,
        "email": data.email,
        "username": username,
        "password_hash": password_hash,
        "login_method": "email",
        "gender": data.gender.lower(),
        "date_of_birth": data.date_of_birth,
        "country": country_info['country'],
        "country_code": country_info['countryCode'],
        "country_flag": country_info['flag'],
        "email_verified": False,
        "phone_verified": False,
        # DOB + gender + country are collected on the signup form itself, so
        # email sign-ups skip the separate onboarding step.
        "age_verified": True,
        "profile_completed": True,
        "account_status": "active",
        "is_banned": False,
        "currentSessionId": None,
        "premium_status": False,
        "premium_tier": "free",
        "is_admin": False,
        "is_moderator": False,
        "admin_level": 0,
        "total_sessions": 0,
        "total_time_spent": 0,
        "total_matches": 0,
        "total_messages_sent": 0,
        "total_reports_received": 0,
        "total_reports_made": 0,
        "total_blocks_received": 0,
        "games_played": 0,
        "games_won": 0,
        "preferred_gender": "any",
        "preferred_country": "any",
        "notifications_enabled": True,
        "sound_enabled": True,
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
        "last_active": now.isoformat(),
        "last_login": now.isoformat(),
        "failed_login_attempts": 0,
        "terms_accepted": data.terms_accepted,
        "terms_accepted_at": now.isoformat() if data.terms_accepted else None,
        "terms_version": "2025-12",
        "privacy_accepted": data.privacy_accepted or data.terms_accepted,
        "privacy_accepted_at": now.isoformat() if (data.privacy_accepted or data.terms_accepted) else None,
        "privacy_version": "2025-12",
    }
    
    await users.insert_one(user_dict)

    # Send email verification code (best-effort - must never block signup).
    # The send itself runs after the response goes out, so a slow email
    # provider never adds to the signup request's latency.
    try:
        raw_code = await _issue_challenge(
            users, user_dict, "email_verification", EMAIL_VERIFICATION_CODE_TTL_MINUTES,
        )
        if raw_code is not None:
            background_tasks.add_task(
                _run_background_email,
                send_verification_email(data.email, raw_code),
                "Signup email verification failed (verification_error)",
            )
    except Exception:
        logger.warning("Signup email verification failed (verification_error)")

    token = AuthService.create_token(user_id)
    
    user_response = UserResponse(
        user_id=user_id,
        email=data.email,
        username=username,
        country=country_info['country'],
        country_code=country_info['countryCode'],
        country_flag=country_info['flag'],
        gender=data.gender.lower(),
        age_verified=True,
        email_verified=False,
        profile_completed=True,
        currentSessionId=None,
        premium_status=False,
        is_premium=False,  # New users are not premium
        premium_tier="free",
        is_admin=False,
        is_moderator=False,
        total_sessions=0,
        total_time_spent=0,
        games_played=0,
        games_won=0,
        created_at=now.isoformat()
    )
    
    return AuthResponse(token=token, user=user_response)

@router.post("/login", response_model=AuthResponse)
async def login(data: LoginRequest):
    """Login existing user"""
    users = get_users_collection()

    data.email = _normalize_email(data.email)
    user_dict = await users.find_one({"email": data.email}, {"_id": 0})
    if not user_dict:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password"
        )
    
    if not await _verify_member_password(data.password, user_dict['password_hash']):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password"
        )
    
    # Check ban status
    is_banned, ban_reason, ban_expires = await ban_service.check_ban_status(
        user_dict['user_id'], 
        is_guest=False
    )
    
    if is_banned:
        error_msg = "Your account has been banned"
        if ban_reason:
            error_msg += f": {ban_reason}"
        if ban_expires:
            error_msg += f". Ban expires at {ban_expires}"
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=error_msg
        )
    
    # Check premium status
    from services.premium_service import premium_service
    is_premium, premium_tier, premium_expires = await premium_service.check_premium_status(
        user_dict['user_id']
    )
    
    # Update last_active and last_login
    await users.update_one(
        {"email": data.email},
        {"$set": {
            "last_active": datetime.now(timezone.utc).isoformat(),
            "last_login": datetime.now(timezone.utc).isoformat(),
            "failed_login_attempts": 0
        }}
    )
    
    token = AuthService.create_token(
        user_dict['user_id'],
        is_admin=user_dict.get('is_admin', False)
    )
    
    # Format premium_expires_at
    premium_expires_at = user_dict.get('premium_expires_at')
    if premium_expires_at and hasattr(premium_expires_at, 'isoformat'):
        premium_expires_at = premium_expires_at.isoformat()
    
    user_response = UserResponse(
        user_id=user_dict['user_id'],
        email=user_dict['email'],
        username=user_dict['username'],
        country=user_dict['country'],
        country_code=user_dict.get('country_code', 'US'),
        country_flag=user_dict.get('country_flag', '🇺🇸'),
        gender=user_dict['gender'],
        age_verified=user_dict.get('age_verified', False),
        email_verified=user_dict.get('email_verified', False),
        profile_completed=user_dict.get('profile_completed', False),
        premium_status=is_premium,
        is_premium=is_premium,  # Computed premium status for frontend
        premium_tier=premium_tier,
        premium_expires_at=premium_expires_at,
        is_admin=user_dict.get('is_admin', False),
        is_moderator=user_dict.get('is_moderator', False),
        total_sessions=user_dict.get('total_sessions', 0),
        total_time_spent=user_dict.get('total_time_spent', 0),
        games_played=user_dict.get('games_played', 0),
        games_won=user_dict.get('games_won', 0),
        photo_url=user_dict.get('photo_url'),
        avatar_url=user_dict.get('avatar_url'),
        bio=user_dict.get('bio'),
        created_at=user_dict.get('created_at')
    )
    
    return AuthResponse(token=token, user=user_response)

@router.post("/guest", response_model=AuthResponse)
async def guest_login(data: GuestRequest, request: Request):
    """Create guest session"""
    guests = get_guests_collection()
    
    if data.gender.lower() not in ['male', 'female']:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Gender must be Male or Female"
        )
    
    client_ip = request.client.host
    forwarded_for = request.headers.get('X-Forwarded-For')
    if forwarded_for:
        client_ip = forwarded_for.split(',')[0].strip()
    
    country_info = await CountryService.get_country_from_ip_async(client_ip, data.browser_locale)
    
    guest_id = str(uuid.uuid4())
    guest_number = random.randint(1000, 9999)
    username = f"Guest{guest_number}"
    
    existing = await guests.find_one({"username": username}, {"_id": 0})
    while existing:
        guest_number = random.randint(1000, 9999)
        username = f"Guest{guest_number}"
        existing = await guests.find_one({"username": username}, {"_id": 0})
    
    now = datetime.now(timezone.utc)
    
    guest_dict = {
        "guest_id": guest_id,
        "username": username,
        "gender": data.gender.lower(),
        "country": country_info['country'],
        "country_code": country_info['countryCode'],
        "country_flag": country_info['flag'],
        "age_verified": False,
        "session_expires_at": (now + timedelta(days=1)).isoformat(),
        "is_active": True,
        "currentSessionId": None,
        "is_banned": False,
        "total_sessions": 0,
        "total_time_spent": 0,
        "total_matches": 0,
        "total_messages_sent": 0,
        "total_reports_received": 0,
        "games_played": 0,
        "games_won": 0,
        "created_at": now.isoformat(),
        "last_active": now.isoformat(),
    }
    
    await guests.insert_one(guest_dict)
    
    token = AuthService.create_token(guest_id, is_guest=True)
    
    guest_response = GuestResponse(
        is_guest=True,
        guest_id=guest_id,
        username=username,
        gender=data.gender.lower(),
        age_verified=False,
        currentSessionId=None,
        country=country_info['country'],
        country_code=country_info['countryCode'],
        country_flag=country_info['flag'],
        total_sessions=0,
        total_time_spent=0,
        games_played=0,
        games_won=0,
        created_at=now.isoformat()
    )
    
    return AuthResponse(token=token, user=guest_response)

@router.get("/me")
async def get_current_user(request: Request):
    """Get current authenticated user info"""
    payload = await verify_token(request)
    
    if payload.get('is_guest'):
        guests = get_guests_collection()
        guest_dict = await guests.find_one({"guest_id": payload['user_id']}, {"_id": 0})
        if not guest_dict:
            raise HTTPException(status_code=404, detail="Guest session not found")
        
        # Compute backend-controlled premium status
        is_premium, tier, expires = await premium_service.check_premium_status(payload['user_id'], is_guest=True)
        
        return {
            "guest_id": guest_dict['guest_id'],
            "username": guest_dict['username'],
            "gender": guest_dict['gender'],
            "age_verified": guest_dict.get('age_verified', False),
            "profile_completed": guest_dict.get('profile_completed', False),
            "avatar_url": guest_dict.get('avatar_url'),
            "currentSessionId": guest_dict.get('currentSessionId'),
            "country": guest_dict.get('country'),
            "country_code": guest_dict.get('country_code'),
            "country_flag": guest_dict.get('country_flag'),
            "total_sessions": guest_dict.get('total_sessions', 0),
            "total_time_spent": guest_dict.get('total_time_spent', 0),
            "games_played": guest_dict.get('games_played', 0),
            "games_won": guest_dict.get('games_won', 0),
            "created_at": guest_dict.get('created_at'),
            "is_guest": True,
            "is_premium": is_premium,  # COMPUTED premium status
            "premium_status": is_premium,
            "premium_tier": tier
        }
    else:
        users = get_users_collection()
        user_dict = await users.find_one({"user_id": payload['user_id']}, {"_id": 0})
        if not user_dict:
            raise HTTPException(status_code=404, detail="User not found")
        
        # Compute backend-controlled premium status
        is_premium, tier, expires = await premium_service.check_premium_status(payload['user_id'], is_guest=False)
        
        # Format premium_expires_at if present
        premium_expires_at = user_dict.get('premium_expires_at')
        if premium_expires_at:
            if hasattr(premium_expires_at, 'isoformat'):
                premium_expires_at = premium_expires_at.isoformat()
        
        return {
            "user_id": user_dict['user_id'],
            "email": user_dict['email'],
            "username": user_dict['username'],
            "country": user_dict['country'],
            "country_code": user_dict.get('country_code', 'US'),
            "country_flag": user_dict.get('country_flag', '🇺🇸'),
            "gender": user_dict['gender'],
            "age_verified": user_dict.get('age_verified', False),
            "email_verified": user_dict.get('email_verified', False),
            "profile_completed": user_dict.get('profile_completed', False),
            "currentSessionId": user_dict.get('currentSessionId'),
            "premium_status": is_premium,  # COMPUTED premium status
            "is_premium": is_premium,  # COMPUTED premium status
            "premium_tier": tier,
            "premium_expires_at": premium_expires_at,
            "is_admin": user_dict.get('is_admin', False),
            "is_moderator": user_dict.get('is_moderator', False),
            "total_sessions": user_dict.get('total_sessions', 0),
            "total_time_spent": user_dict.get('total_time_spent', 0),
            "games_played": user_dict.get('games_played', 0),
            "games_won": user_dict.get('games_won', 0),
            "photo_url": user_dict.get('photo_url'),
            "avatar_url": user_dict.get('avatar_url'),
            "bio": user_dict.get('bio'),
            "created_at": user_dict.get('created_at'),
            "is_guest": False
        }


class ForgotPasswordRequest(BaseModel):
    email: EmailStr

class VerifyResetCodeRequest(BaseModel):
    email: EmailStr
    code: str

class ResetPasswordRequest(BaseModel):
    email: EmailStr
    code: str
    new_password: str


def _invalid_reset_code():
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired code")


def _challenge_db_error() -> PlainTextResponse:
    logger.warning("Authentication challenge failed (database_error)")
    return PlainTextResponse("Internal Server Error", status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)


def _challenge_digest(stored_hash: str) -> str:
    # Legacy challenges have a bare digest. New ones include an issuance identifier.
    return stored_hash.partition(":")[0]


async def _issue_challenge(users, user: dict, prefix: str, ttl_minutes: int) -> str | None:
    hash_field = f"{prefix}_code_hash"
    expiry_field = f"{prefix}_expires_at"
    observed_hash = user.get(hash_field)
    observed_challenge = {hash_field: observed_hash, expiry_field: user.get(expiry_field)}
    selector = {"user_id": user['user_id']}
    if prefix == "email_verification":
        selector.update(observed_challenge, email_verified={"$ne": True})
    else:
        # Consumption may finish first. An issue request may start a fresh challenge
        # in that case, while a newer pending challenge always wins.
        selector["$or"] = [observed_challenge, {hash_field: None, expiry_field: None}]

    for _ in range(2):
        raw_code, digest = _generate_code_pair()
        if observed_hash and secrets.compare_digest(digest, _challenge_digest(observed_hash)):
            continue
        expires_at = int((datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)).timestamp())
        result = await users.update_one(
            selector,
            {"$set": {
                hash_field: f"{digest}:{uuid.uuid4().hex}",
                expiry_field: expires_at,
                f"{prefix}_attempts": 0,
            }},
        )
        if result.matched_count == 1:
            return raw_code
        break
    return None


def _current_challenge_filter(user: dict, prefix: str) -> dict:
    expires_at = user[f'{prefix}_expires_at']
    return {
        "user_id": user['user_id'],
        f"{prefix}_code_hash": user[f'{prefix}_code_hash'],
        f"{prefix}_expires_at": expires_at,
        "$or": [
            {f"{prefix}_attempts": {"$lt": MAX_CODE_ATTEMPTS}},
            {f"{prefix}_attempts": {"$exists": False}},
        ],
        # Keep the expiry second inclusive and verify the deadline at the write.
        "$expr": {"$lt": [{"$toLong": "$$NOW"}, (expires_at + 1) * 1000]},
    }


async def _check_reset_code(user: dict | None, code: str) -> None:
    """Validates a password-reset code without consuming it. Raises
    HTTPException on any failure, incrementing the attempt counter on a
    wrong (but not expired/missing) code."""
    now_ts = int(datetime.now(timezone.utc).timestamp())
    if (not user or not user.get('password_reset_code_hash')
            or not user.get('password_reset_expires_at') or user['password_reset_expires_at'] < now_ts):
        raise _invalid_reset_code()

    if user.get('password_reset_attempts', 0) >= MAX_CODE_ATTEMPTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Too many incorrect attempts. Please request a new code."
        )

    code_hash = hashlib.sha256(code.encode()).hexdigest()
    if not secrets.compare_digest(code_hash, _challenge_digest(user['password_reset_code_hash'])):
        await get_users_collection().update_one(
            _current_challenge_filter(user, "password_reset"), {"$inc": {"password_reset_attempts": 1}},
        )
        raise _invalid_reset_code()

@router.post("/forgot-password")
async def forgot_password(data: ForgotPasswordRequest, background_tasks: BackgroundTasks):
    """Request a password reset code by email.

    Always returns the same generic response whether or not the email is
    registered, so this endpoint can't be used to check which emails exist.
    Calling this again (e.g. "resend code") simply issues a fresh code.
    """
    users = get_users_collection()
    data.email = _normalize_email(data.email)
    generic_response = {
        "message": "If an account exists with this email, a reset code has been sent."
    }

    try:
        user = await users.find_one({"email": data.email}, {"_id": 0})
        if not user:
            return generic_response
        raw_code = await _issue_challenge(users, user, "password_reset", PASSWORD_RESET_CODE_TTL_MINUTES)
    except PyMongoError:
        return _challenge_db_error()

    if raw_code is not None:
        # Sent after the response goes out, so a slow email provider never
        # adds to this request's latency.
        background_tasks.add_task(
            _run_background_email,
            send_password_reset_email(data.email, raw_code),
            "Forgot-password email send failed (unexpected_error)",
        )
    return generic_response

@router.post("/verify-reset-code")
async def verify_reset_code(data: VerifyResetCodeRequest):
    """Checks a password-reset code is valid WITHOUT consuming it, so the
    frontend can move to the "enter new password" step only after the code
    has actually been confirmed correct."""
    users = get_users_collection()
    try:
        user = await users.find_one({"email": _normalize_email(data.email)}, {"_id": 0})
        await _check_reset_code(user, data.code)
    except PyMongoError:
        return _challenge_db_error()
    return {"message": "Code verified"}

async def revoke_connected_sockets(request: Request, user_id: str, is_guest: bool, cutoff: float):
    revoke = getattr(request.app.state, "revoke_socket_tokens", None)
    if revoke is not None:
        await revoke(user_id, is_guest, cutoff)


@router.post("/reset-password")
async def reset_password(data: ResetPasswordRequest, request: Request):
    """Reset a password using a valid, unexpired reset code (max attempts enforced).

    Re-validates the code even if the frontend already called
    /verify-reset-code - the client-side "verified" state can't be trusted
    on its own for something as sensitive as a password change.
    """
    is_valid, message = validate_password(data.new_password)
    if not is_valid:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=message)

    try:
        users = get_users_collection()
        user = await users.find_one({"email": _normalize_email(data.email)}, {"_id": 0})
        await _check_reset_code(user, data.code)

        new_password_hash = AuthService.hash_password(data.new_password)
        cutoff = new_revocation_cutoff()
        result = await users.update_one(
            _current_challenge_filter(user, "password_reset"),
            {
                "$set": {"password_hash": new_password_hash},
                "$max": {"token_valid_after": cutoff},
                "$unset": {
                    "password_reset_code_hash": "",
                    "password_reset_expires_at": "",
                    "password_reset_attempts": "",
                },
            },
        )
    except PyMongoError:
        logger.warning("Password reset failed (database_error)")
        return PlainTextResponse("Internal Server Error", status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)

    if result.matched_count != 1:
        raise _invalid_reset_code()
    await revoke_connected_sockets(request, user['user_id'], False, cutoff)

    return {"message": "Password has been reset successfully. Please sign in with your new password."}

class VerifyEmailRequest(BaseModel):
    code: str

@router.post("/verify-email")
async def verify_email(data: VerifyEmailRequest, request: Request):
    """Verify the current authenticated user's email using a valid, unexpired code."""
    try:
        payload = await verify_token(request)
        if payload.get('is_guest'):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Guests don't have an email to verify")
        users = get_users_collection()
        user = await users.find_one({"user_id": payload['user_id']}, {"_id": 0})
    except PyMongoError:
        return _challenge_db_error()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    if user.get('email_verified'):
        return {"message": "Email already verified"}

    def invalid_code_error():
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired code")

    now_ts = int(datetime.now(timezone.utc).timestamp())
    if (not user.get('email_verification_code_hash')
            or not user.get('email_verification_expires_at') or user['email_verification_expires_at'] < now_ts):
        raise invalid_code_error()

    if user.get('email_verification_attempts', 0) >= MAX_CODE_ATTEMPTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Too many incorrect attempts. Please request a new code."
        )

    challenge_filter = {
        **_current_challenge_filter(user, "email_verification"),
        "email_verified": {"$ne": True},
    }
    code_hash = hashlib.sha256(data.code.encode()).hexdigest()
    try:
        if not secrets.compare_digest(code_hash, _challenge_digest(user['email_verification_code_hash'])):
            await users.update_one(challenge_filter, {"$inc": {"email_verification_attempts": 1}})
            raise invalid_code_error()

        result = await users.update_one(
            challenge_filter,
            {
                "$set": {"email_verified": True},
                "$unset": {
                    "email_verification_code_hash": "",
                    "email_verification_expires_at": "",
                    "email_verification_attempts": ""
                },
            },
        )
        if result.matched_count == 1:
            return {"message": "Email verified successfully"}
        current = await users.find_one({"user_id": user['user_id']}, {"email_verified": 1, "_id": 0})
    except PyMongoError:
        return _challenge_db_error()

    if current and current.get('email_verified'):
        return {"message": "Email already verified"}
    raise invalid_code_error()

@router.post("/resend-verification-email")
async def resend_verification_email(request: Request, background_tasks: BackgroundTasks):
    """Resend the verification code for the currently authenticated user."""
    try:
        payload = await verify_token(request)
        if payload.get('is_guest'):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Guests don't have an email to verify")
        users = get_users_collection()
        user = await users.find_one({"user_id": payload['user_id']}, {"_id": 0})
        if not user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
        if user.get('email_verified'):
            return {"message": "Email already verified"}

        raw_code = await _issue_challenge(
            users, user, "email_verification", EMAIL_VERIFICATION_CODE_TTL_MINUTES,
        )
        if raw_code is None:
            current = await users.find_one({"user_id": user['user_id']}, {"email_verified": 1, "_id": 0})
            if current and current.get('email_verified'):
                return {"message": "Email already verified"}
    except PyMongoError:
        return _challenge_db_error()

    if raw_code is not None:
        # Sent after the response goes out, so a slow email provider never
        # adds to this request's latency.
        background_tasks.add_task(
            _run_background_email,
            send_verification_email(user['email'], raw_code),
            "Resend-verification email send failed (unexpected_error)",
        )

    return {"message": "Verification code sent"}

@router.post("/logout")
async def logout(request: Request):
    """Log the current session out server-side.

    Sets token_valid_after on the account so this (and any other previously
    issued) token is rejected by verify_token from this point on, instead of
    only relying on the client discarding the token locally.
    """
    payload = await verify_token(request)
    cutoff = new_revocation_cutoff()
    user_id = payload['user_id']
    is_guest = payload.get('is_guest', False)
    accounts = get_guests_collection() if is_guest else get_users_collection()
    id_field = 'guest_id' if is_guest else 'user_id'
    # The realtime disconnect path clears only the exact session it detaches.
    await accounts.update_one({id_field: user_id}, {"$max": {"token_valid_after": cutoff}})
    await revoke_connected_sockets(request, user_id, is_guest, cutoff)

    return {"message": "Logged out successfully"}


class AgeVerifyRequest(BaseModel):
    confirmed: bool

@router.post("/verify-age")
async def verify_age(data: AgeVerifyRequest, request: Request):
    """Verify user's age - persisted to database"""
    if not data.confirmed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Age confirmation required"
        )
    
    payload = await verify_token(request)
    
    if payload.get('is_guest'):
        guests = get_guests_collection()
        result = await guests.update_one(
            {"guest_id": payload['user_id']},
            {"$set": {"age_verified": True}}
        )
        if result.modified_count == 0:
            raise HTTPException(status_code=404, detail="Guest session not found")
    else:
        users = get_users_collection()
        result = await users.update_one(
            {"user_id": payload['user_id']},
            {"$set": {"age_verified": True}}
        )
        if result.modified_count == 0:
            raise HTTPException(status_code=404, detail="User not found")
    
    return {"success": True, "age_verified": True}


class SocialAuthRequest(BaseModel):
    uid: str
    email: str | None = None
    displayName: str | None = None
    photoURL: str | None = None
    phoneNumber: str | None = None
    provider: str
    idToken: str
    browser_locale: str | None = None
    isAnonymous: bool = False

class GoogleAuthRequest(BaseModel):
    uid: str
    email: str | None = None
    displayName: str | None = None
    photoURL: str | None = None
    idToken: str
    browser_locale: str | None = None

@router.post("/google", response_model=AuthResponse)
async def google_auth(data: GoogleAuthRequest, request: Request):
    """Handle Google authentication specifically"""
    logger.info("=== GOOGLE AUTH REQUEST ===")

    # Verify the Firebase ID token server-side instead of trusting client-supplied
    # uid/email fields directly - prevents account takeover via forged requests.
    try:
        decoded_token = verify_firebase_id_token(data.idToken)
    except ValueError as e:
        logger.warning(f"Google auth rejected - invalid ID token: {e}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired Google sign-in token"
        )

    verified_uid = decoded_token.get('uid')
    verified_email = _normalize_email(decoded_token.get('email') or data.email or "") or None

    if not verified_uid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Google sign-in token"
        )

    data.uid = verified_uid
    data.email = verified_email

    logger.info(f"Firebase UID (verified): {data.uid}")
    logger.info(f"Email (verified): {data.email}")
    logger.info(f"Display Name: {data.displayName}")
    
    users = get_users_collection()
    
    # Auto-detect country from IP
    client_ip = request.client.host
    forwarded_for = request.headers.get('X-Forwarded-For')
    if forwarded_for:
        client_ip = forwarded_for.split(',')[0].strip()
    
    country_info = await CountryService.get_country_from_ip_async(client_ip, data.browser_locale)
    
    # Check if user exists by Firebase UID or email
    existing_user = None
    if data.email:
        existing_user = await users.find_one({"email": data.email}, {"_id": 0})
        if existing_user:
            logger.info(f"Found existing user by email: {existing_user['user_id']}")
    
    if not existing_user:
        existing_user = await users.find_one({"firebase_uid": data.uid}, {"_id": 0})
        if existing_user:
            logger.info(f"Found existing user by Firebase UID: {existing_user['user_id']}")
    
    if existing_user:
        # Update existing user with Firebase UID if not set
        if not existing_user.get('firebase_uid'):
            await users.update_one(
                {"user_id": existing_user['user_id']},
                {"$set": {
                    "firebase_uid": data.uid,
                    "last_active": datetime.now(timezone.utc).isoformat()
                }}
            )
            logger.info("Updated existing user with Firebase UID")

        # A successful Google sign-in is itself proof the user owns this
        # email (Firebase already verified it) - this must win over a
        # leftover email_verified=False from, e.g., an old unverified
        # email/password signup that used the same address. Without this,
        # such an account gets bounced to the "Verify Your Email" page on
        # every Google login even though nothing further needs verifying,
        # and that page never actually sends a code on its own (see
        # EmailVerificationPending.js) - only the signup flow does, so the
        # user is stuck needing "Resend" every single time.
        if not existing_user.get('email_verified'):
            await users.update_one(
                {"user_id": existing_user['user_id']},
                {"$set": {"email_verified": True}}
            )
            existing_user['email_verified'] = True
            logger.info(f"Marked email_verified=True for {existing_user['user_id']} (verified via Google)")

        # Check if banned
        if await ban_service.member_ban_active(existing_user):
            logger.warning(f"Banned user attempted login: {existing_user['user_id']}")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your account has been banned"
            )

        token = AuthService.create_token(
            existing_user['user_id'],
            is_admin=existing_user.get('is_admin', False)
        )

        logger.info(f"Token generated for existing user: {existing_user['username']}")

        user_response = UserResponse(
            user_id=existing_user['user_id'],
            email=existing_user.get('email') or '',
            username=existing_user['username'],
            country=existing_user.get('country', country_info['country']),
            country_code=existing_user.get('country_code', country_info['countryCode']),
            country_flag=existing_user.get('country_flag', country_info['flag']),
            gender=existing_user.get('gender', 'any'),
            age_verified=existing_user.get('age_verified', False),
            email_verified=existing_user.get('email_verified', False),
            profile_completed=existing_user.get('profile_completed', False),
            premium_status=existing_user.get('premium_status', False),
            premium_tier=existing_user.get('premium_tier', 'free'),
            is_admin=existing_user.get('is_admin', False),
            is_moderator=existing_user.get('is_moderator', False),
            total_sessions=existing_user.get('total_sessions', 0),
            total_time_spent=existing_user.get('total_time_spent', 0),
            games_played=existing_user.get('games_played', 0),
            games_won=existing_user.get('games_won', 0),
            photo_url=existing_user.get('photo_url'),
            avatar_url=existing_user.get('avatar_url'),
            bio=existing_user.get('bio'),
            created_at=existing_user.get('created_at')
        )

        return AuthResponse(token=token, user=user_response)
    
    # Create new user (Google sign-in)
    user_id = str(uuid.uuid4())
    username = data.displayName or f"User{random.randint(1000, 9999)}"
    
    existing_username = await users.find_one({"username": username}, {"_id": 0})
    if existing_username:
        username = f"{username}{random.randint(100, 999)}"
    
    now = datetime.now(timezone.utc)
    
    logger.info(f"Creating new Google user: {username} ({user_id})")
    
    new_user = {
        "user_id": user_id,
        "firebase_uid": data.uid,
        "username": username,
        "password_hash": "",
        "country": country_info['country'],
        "country_code": country_info['countryCode'],
        "country_flag": country_info['flag'],
        "gender": "any",
        "date_of_birth": None,
        "age_verified": False,
        "email_verified": True,  # Google/Firebase already verified this email
        "account_status": "active",
        "is_banned": False,
        "currentSessionId": None,
        "premium_status": False,
        "premium_tier": "free",
        "is_admin": False,
        "is_moderator": False,
        "total_sessions": 0,
        "total_time_spent": 0,
        "total_matches": 0,
        "total_messages_sent": 0,
        "total_reports_received": 0,
        "total_reports_made": 0,
        "total_blocks_received": 0,
        "games_played": 0,
        "games_won": 0,
        "auth_provider": "google",
        "photo_url": data.photoURL,
        "terms_accepted": True,
        "terms_accepted_at": now.isoformat(),
        "terms_version": "2025-12",
        "privacy_accepted": True,
        "privacy_accepted_at": now.isoformat(),
        "privacy_version": "2025-12",
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
        "last_active": now.isoformat()
    }
    # Omit the key entirely when there's no email - the users collection has a
    # sparse unique index on email, which only skips documents where the field
    # is missing, not documents that explicitly store null.
    if data.email:
        new_user["email"] = data.email

    await users.insert_one(new_user)

    logger.info(f"New Google user created successfully: {username} ({user_id})")
    
    token = AuthService.create_token(user_id)
    
    user_response = UserResponse(
        user_id=user_id,
        email=data.email or "",
        username=username,
        country=country_info['country'],
        country_code=country_info['countryCode'],
        country_flag=country_info['flag'],
        gender="any",
        age_verified=False,
        email_verified=True,
        currentSessionId=None,
        premium_status=False,
        premium_tier="free",
        is_admin=False,
        is_moderator=False,
        total_sessions=0,
        total_time_spent=0,
        games_played=0,
        games_won=0,
        photo_url=data.photoURL,
        created_at=now.isoformat()
    )
    
    return AuthResponse(token=token, user=user_response)

@router.post("/social", response_model=AuthResponse)
async def social_auth(data: SocialAuthRequest, request: Request):
    """Handle social authentication (Google, Anonymous)"""
    users = get_users_collection()
    guests = get_guests_collection()
    
    # Auto-detect country from IP
    client_ip = request.client.host
    forwarded_for = request.headers.get('X-Forwarded-For')
    if forwarded_for:
        client_ip = forwarded_for.split(',')[0].strip()
    
    country_info = await CountryService.get_country_from_ip_async(client_ip, data.browser_locale)
    
    # Handle anonymous users - create as guest
    if data.isAnonymous or data.provider == 'anonymous':
        guest_id = str(uuid.uuid4())
        guest_number = random.randint(1000, 9999)
        username = f"Guest{guest_number}"
        
        existing = await guests.find_one({"username": username}, {"_id": 0})
        while existing:
            guest_number = random.randint(1000, 9999)
            username = f"Guest{guest_number}"
            existing = await guests.find_one({"username": username}, {"_id": 0})
        
        now = datetime.now(timezone.utc)
        
        guest_dict = {
            "guest_id": guest_id,
            "firebase_uid": data.uid,
            "username": username,
            "gender": "any",
            "country": country_info['country'],
            "country_code": country_info['countryCode'],
            "country_flag": country_info['flag'],
            "age_verified": False,
            "session_expires_at": (now + timedelta(days=7)).isoformat(),
            "is_active": True,
            "currentSessionId": None,
            "is_banned": False,
            "total_sessions": 0,
            "total_time_spent": 0,
            "total_matches": 0,
            "total_messages_sent": 0,
            "total_reports_received": 0,
            "games_played": 0,
            "games_won": 0,
            "auth_provider": "anonymous",
            "created_at": now.isoformat(),
            "last_active": now.isoformat(),
        }
        
        await guests.insert_one(guest_dict)
        
        token = AuthService.create_token(guest_id, is_guest=True)
        
        guest_response = GuestResponse(
            is_guest=True,
            guest_id=guest_id,
            username=username,
            gender="any",
            age_verified=False,
            currentSessionId=None,
            country=country_info['country'],
            country_code=country_info['countryCode'],
            country_flag=country_info['flag'],
            total_sessions=0,
            total_time_spent=0,
            games_played=0,
            games_won=0,
            created_at=now.isoformat()
        )
        
        logger.info(f"Anonymous user created: {username} ({guest_id})")
        
        return AuthResponse(token=token, user=guest_response)
    
    # Verify the Firebase ID token server-side before trusting uid/email
    # (anonymous users are handled above and never reach this point).
    try:
        decoded_token = verify_firebase_id_token(data.idToken)
    except ValueError as e:
        logger.warning(f"Social auth rejected - invalid ID token: {e}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired sign-in token"
        )

    verified_uid = decoded_token.get('uid')
    if not verified_uid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid sign-in token"
        )
    data.uid = verified_uid
    data.email = _normalize_email(decoded_token.get('email') or data.email or "") or None
    data.phoneNumber = decoded_token.get('phone_number') or data.phoneNumber

    # Check if user exists by Firebase UID or email (for Google login)
    existing_user = None
    if data.email:
        existing_user = await users.find_one({"email": data.email}, {"_id": 0})
    
    if not existing_user:
        existing_user = await users.find_one({"firebase_uid": data.uid}, {"_id": 0})
    
    if existing_user:
        # Update existing user with Firebase UID if not set
        if not existing_user.get('firebase_uid'):
            await users.update_one(
                {"user_id": existing_user['user_id']},
                {"$set": {
                    "firebase_uid": data.uid,
                    "last_active": datetime.now(timezone.utc).isoformat()
                }}
            )

        # A successful Google/social sign-in is itself proof of email
        # ownership (Firebase already verified it) - see the matching fix
        # in /auth/google above for the full explanation of why this must
        # override a leftover email_verified=False.
        if not existing_user.get('email_verified'):
            await users.update_one(
                {"user_id": existing_user['user_id']},
                {"$set": {"email_verified": True}}
            )
            existing_user['email_verified'] = True
            logger.info(f"Marked email_verified=True for {existing_user['user_id']} (verified via {data.provider})")

        # Check if banned
        if await ban_service.member_ban_active(existing_user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your account has been banned"
            )

        token = AuthService.create_token(
            existing_user['user_id'],
            is_admin=existing_user.get('is_admin', False)
        )

        user_response = UserResponse(
            user_id=existing_user['user_id'],
            email=existing_user.get('email') or '',
            username=existing_user['username'],
            country=existing_user.get('country', country_info['country']),
            country_code=existing_user.get('country_code', country_info['countryCode']),
            country_flag=existing_user.get('country_flag', country_info['flag']),
            gender=existing_user.get('gender', 'any'),
            age_verified=existing_user.get('age_verified', False),
            email_verified=existing_user.get('email_verified', False),
            profile_completed=existing_user.get('profile_completed', False),
            premium_status=existing_user.get('premium_status', False),
            premium_tier=existing_user.get('premium_tier', 'free'),
            is_admin=existing_user.get('is_admin', False),
            is_moderator=existing_user.get('is_moderator', False),
            total_sessions=existing_user.get('total_sessions', 0),
            total_time_spent=existing_user.get('total_time_spent', 0),
            games_played=existing_user.get('games_played', 0),
            games_won=existing_user.get('games_won', 0),
            photo_url=existing_user.get('photo_url'),
            avatar_url=existing_user.get('avatar_url'),
            bio=existing_user.get('bio'),
            created_at=existing_user.get('created_at')
        )

        logger.info(f"Google user logged in: {existing_user['username']} ({existing_user['user_id']})")
        
        return AuthResponse(token=token, user=user_response)
    
    # Create new user (Google sign-in)
    user_id = str(uuid.uuid4())
    username = data.displayName or f"User{random.randint(1000, 9999)}"
    
    existing_username = await users.find_one({"username": username}, {"_id": 0})
    if existing_username:
        username = f"{username}{random.randint(100, 999)}"
    
    now = datetime.now(timezone.utc)
    
    new_user = {
        "user_id": user_id,
        "firebase_uid": data.uid,
        "phone_number": data.phoneNumber or None,
        "phone_verified": bool(data.phoneNumber),
        "username": username,
        "password_hash": "",
        "login_method": data.provider if data.provider in ('phone', 'google', 'apple') else 'email',
        "country": country_info['country'],
        "country_code": country_info['countryCode'],
        "country_flag": country_info['flag'],
        "gender": "any",
        "date_of_birth": None,
        "age_verified": False,
        "email_verified": True,  # Google/Firebase already verified this email
        "account_status": "active",
        "is_banned": False,
        "currentSessionId": None,
        "premium_status": False,
        "premium_tier": "free",
        "is_admin": False,
        "is_moderator": False,
        "total_sessions": 0,
        "total_time_spent": 0,
        "total_matches": 0,
        "total_messages_sent": 0,
        "total_reports_received": 0,
        "total_reports_made": 0,
        "total_blocks_received": 0,
        "games_played": 0,
        "games_won": 0,
        "auth_provider": data.provider,
        "photo_url": data.photoURL,
        "terms_accepted": True,
        "terms_accepted_at": now.isoformat(),
        "terms_version": "2025-12",
        "privacy_accepted": True,
        "privacy_accepted_at": now.isoformat(),
        "privacy_version": "2025-12",
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
        "last_active": now.isoformat()
    }
    # Omit the key entirely when there's no email - the users collection has a
    # sparse unique index on email, which only skips documents where the field
    # is missing, not documents that explicitly store null.
    if data.email:
        new_user["email"] = data.email

    await users.insert_one(new_user)

    logger.info(f"New Google user created: {username} ({user_id}) - Provider: {data.provider}")
    
    token = AuthService.create_token(user_id)
    
    user_response = UserResponse(
        user_id=user_id,
        email=data.email or "",
        username=username,
        country=country_info['country'],
        country_code=country_info['countryCode'],
        country_flag=country_info['flag'],
        gender="any",
        age_verified=False,
        email_verified=True,
        currentSessionId=None,
        premium_status=False,
        premium_tier="free",
        is_admin=False,
        is_moderator=False,
        total_sessions=0,
        total_time_spent=0,
        games_played=0,
        games_won=0,
        photo_url=data.photoURL,
        created_at=now.isoformat()
    )
    
    return AuthResponse(token=token, user=user_response)

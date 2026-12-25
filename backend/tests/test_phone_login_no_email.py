"""
Regression test: phone sign-in must not crash with a 500.

Root cause of the reported bug ("Request failed with status code 500" when
logging in with phone OTP):

1. A returning user created with no email stores email=None in Mongo (the
   key exists, just with a null value). UserResponse.email is a required
   str, so building it with `existing_user.get('email', '')` returned None
   (the `.get` default only applies when the key is missing, not when it is
   present and null) and raised a pydantic ValidationError -> 500.

2. A first-time user with no email used to store `"email": data.email or
   None` explicitly. The users collection has a *sparse* unique index on
   email, which only skips documents where the field is missing entirely -
   not documents that explicitly store null. So the first no-email signup
   succeeded, and every subsequent one hit a MongoDB DuplicateKeyError on
   `{email: null}` -> 500.

Both bugs existed in /auth/social (used by phone login) and identically in
/auth/google. These tests mock Firebase verification and the DB collection
(no live Firebase project or MongoDB needed) and exercise the real route
handlers directly.
"""

import os
os.environ.setdefault('JWT_SECRET_KEY', 'test-secret-key-not-used-for-anything-real')

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

import routes.auth as auth_module

pytestmark = pytest.mark.unit


class FakeRequest:
    """Minimal stand-in for fastapi.Request - only what these handlers touch."""
    def __init__(self):
        self.client = MagicMock(host='203.0.113.5')
        self.headers = {}


def make_fake_users_collection(existing_user):
    collection = MagicMock()
    collection.find_one = AsyncMock(return_value=dict(existing_user) if existing_user else None)
    collection.update_one = AsyncMock()
    collection.insert_one = AsyncMock()
    return collection


@pytest.mark.asyncio
async def test_social_login_returning_phone_user_with_no_email_does_not_crash():
    """A returning phone user has email=None stored in Mongo - logging back
    in must succeed (email comes back as '', not None)."""
    existing_user = {
        'user_id': 'u-phone-1',
        'email': None,
        'username': 'PhoneUser1',
        'firebase_uid': 'firebase-uid-phone-1',
        'phone_number': '+15551234567',
        'email_verified': False,
        'is_banned': False,
        'is_admin': False,
    }
    fake_users = make_fake_users_collection(existing_user)

    with patch.object(auth_module, 'get_users_collection', return_value=fake_users), \
         patch.object(auth_module, 'get_guests_collection', return_value=MagicMock()), \
         patch.object(auth_module, 'verify_firebase_id_token', return_value={'uid': 'firebase-uid-phone-1', 'phone_number': '+15551234567'}), \
         patch.object(auth_module.CountryService, 'get_country_from_ip_async', return_value={'country': 'Pakistan', 'countryCode': 'PK', 'flag': '🇵🇰'}), \
         patch.object(auth_module.AuthService, 'create_token', return_value='fake-jwt'):

        data = auth_module.SocialAuthRequest(uid='client-supplied-uid', phoneNumber='+15551234567', provider='phone', idToken='fake-id-token')
        response = await auth_module.social_auth(data, FakeRequest())

    assert response.user.email == ''


@pytest.mark.asyncio
async def test_social_login_second_no_email_signup_omits_email_key():
    """First-time phone signup (no existing user) must not insert an explicit
    `email: None` - the key must be omitted entirely so the sparse unique
    index on email actually treats the document as missing it, letting a
    second no-email user sign up without a DuplicateKeyError."""
    fake_users = make_fake_users_collection(None)

    with patch.object(auth_module, 'get_users_collection', return_value=fake_users), \
         patch.object(auth_module, 'get_guests_collection', return_value=MagicMock()), \
         patch.object(auth_module, 'verify_firebase_id_token', return_value={'uid': 'firebase-uid-phone-2', 'phone_number': '+15559876543'}), \
         patch.object(auth_module.CountryService, 'get_country_from_ip_async', return_value={'country': 'Pakistan', 'countryCode': 'PK', 'flag': '🇵🇰'}), \
         patch.object(auth_module.AuthService, 'create_token', return_value='fake-jwt'):

        data = auth_module.SocialAuthRequest(uid='client-supplied-uid', phoneNumber='+15559876543', provider='phone', idToken='fake-id-token')
        response = await auth_module.social_auth(data, FakeRequest())

    assert response.user.email == ''
    inserted_doc = fake_users.insert_one.await_args.args[0]
    assert 'email' not in inserted_doc, f"expected no 'email' key, got: {inserted_doc.get('email', '<missing>')}"


@pytest.mark.asyncio
async def test_google_login_returning_no_email_user_does_not_crash():
    """Same fix must apply to /auth/google for a returning account that has
    no email on file (e.g. it was originally created via phone)."""
    existing_user = {
        'user_id': 'u-google-1',
        'email': None,
        'username': 'GoogleUser1',
        'firebase_uid': 'firebase-uid-google-1',
        'email_verified': False,
        'is_banned': False,
        'is_admin': False,
    }
    fake_users = make_fake_users_collection(existing_user)

    with patch.object(auth_module, 'get_users_collection', return_value=fake_users), \
         patch.object(auth_module, 'verify_firebase_id_token', return_value={'uid': 'firebase-uid-google-1', 'email': None}), \
         patch.object(auth_module.CountryService, 'get_country_from_ip_async', return_value={'country': 'Pakistan', 'countryCode': 'PK', 'flag': '🇵🇰'}), \
         patch.object(auth_module.AuthService, 'create_token', return_value='fake-jwt'):

        data = auth_module.GoogleAuthRequest(uid='client-supplied-uid', idToken='fake-id-token')
        response = await auth_module.google_auth(data, FakeRequest())

    assert response.user.email == ''


@pytest.mark.asyncio
async def test_google_login_new_no_email_signup_omits_email_key():
    fake_users = make_fake_users_collection(None)

    with patch.object(auth_module, 'get_users_collection', return_value=fake_users), \
         patch.object(auth_module, 'verify_firebase_id_token', return_value={'uid': 'firebase-uid-google-2', 'email': None}), \
         patch.object(auth_module.CountryService, 'get_country_from_ip_async', return_value={'country': 'Pakistan', 'countryCode': 'PK', 'flag': '🇵🇰'}), \
         patch.object(auth_module.AuthService, 'create_token', return_value='fake-jwt'):

        data = auth_module.GoogleAuthRequest(uid='client-supplied-uid', idToken='fake-id-token')
        response = await auth_module.google_auth(data, FakeRequest())

    assert response.user.email == ''
    inserted_doc = fake_users.insert_one.await_args.args[0]
    assert 'email' not in inserted_doc, f"expected no 'email' key, got: {inserted_doc.get('email', '<missing>')}"

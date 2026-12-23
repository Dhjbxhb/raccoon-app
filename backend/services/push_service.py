"""Web Push notifications via VAPID.

Disabled (and inert) when VAPID_PRIVATE_KEY is not set. Every send is
best-effort: a failure here must never block or undo the action that
triggered it (account creation, Premium grant, a moderation warning, a ban).
"""

import asyncio
import ipaddress
import json
import logging
import os
import socket
from typing import Optional
from urllib.parse import urlparse

from pywebpush import webpush, WebPushException

from services.db_service import get_push_subscriptions_collection

logger = logging.getLogger(__name__)

VAPID_PRIVATE_KEY = os.environ.get('VAPID_PRIVATE_KEY')
VAPID_SUBJECT = os.environ.get('VAPID_SUBJECT', 'mailto:support@raccoon.com.co')
PUSH_TIMEOUT_SECONDS = 5

ENABLED = bool(VAPID_PRIVATE_KEY)


def _resolve_hostname(hostname: str) -> list:
    """Blocking DNS resolution, isolated so tests can monkeypatch it."""
    infos = socket.getaddrinfo(hostname, None)
    return [info[4][0] for info in infos]


def _is_unsafe_address(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return (
        ip.is_private or ip.is_loopback or ip.is_link_local
        or ip.is_reserved or ip.is_multicast or ip.is_unspecified
    )


async def _assert_safe_push_endpoint(endpoint: str) -> None:
    """Reject anything but a real https push-service URL.

    A client fully controls the `endpoint` it submits, and `webpush()` later
    POSTs to it directly - without this check a user could point their own
    "endpoint" at an internal/private address and turn the server into an
    SSRF proxy against itself.
    """
    parsed = urlparse(endpoint)
    if parsed.scheme != 'https' or not parsed.hostname:
        raise ValueError('Invalid push subscription')
    try:
        addresses = await asyncio.to_thread(_resolve_hostname, parsed.hostname)
    except socket.gaierror:
        raise ValueError('Invalid push subscription')
    if not addresses or any(_is_unsafe_address(addr) for addr in addresses):
        raise ValueError('Invalid push subscription')


async def save_subscription(user_id: str, subscription_info: dict) -> None:
    """Upsert a device's push subscription for a user. One doc per endpoint."""
    endpoint = subscription_info.get('endpoint')
    keys = subscription_info.get('keys') or {}
    if not endpoint or not keys.get('p256dh') or not keys.get('auth'):
        raise ValueError('Invalid push subscription')
    await _assert_safe_push_endpoint(endpoint)

    collection = get_push_subscriptions_collection()
    await collection.update_one(
        {'endpoint': endpoint},
        {'$set': {
            'user_id': user_id,
            'endpoint': endpoint,
            'keys': {'p256dh': keys['p256dh'], 'auth': keys['auth']},
        }},
        upsert=True,
    )


async def remove_subscription(endpoint: str, user_id: Optional[str] = None) -> None:
    """Remove one device's subscription, e.g. on opt-out or an expired endpoint.

    user_id, when given, scopes the delete so a caller can only remove their
    own subscription.
    """
    collection = get_push_subscriptions_collection()
    query = {'endpoint': endpoint}
    if user_id is not None:
        query['user_id'] = user_id
    await collection.delete_one(query)


def _send_one(subscription_info: dict, title: str, body: str, tag: str) -> Optional[int]:
    """Blocking send. Returns an HTTP status code on failure, or None on success."""
    try:
        webpush(
            subscription_info=subscription_info,
            data=json.dumps({'title': title, 'body': body, 'tag': tag}),
            vapid_private_key=VAPID_PRIVATE_KEY,
            vapid_claims={'sub': VAPID_SUBJECT},
            timeout=PUSH_TIMEOUT_SECONDS,
        )
        return None
    except WebPushException as e:
        status_code = e.response.status_code if e.response is not None else None
        logger.warning('Push send failed (status=%s)', status_code)
        return status_code


async def send_push(user_id: str, title: str, body: str, tag: str) -> None:
    """Send a push notification to every device this user has subscribed from.

    Never raises - callers fire this alongside the real action (grant, ban,
    warning, ...) and must not have that action undone by a push failure.
    """
    if not ENABLED:
        return
    try:
        collection = get_push_subscriptions_collection()
        subscriptions = await collection.find({'user_id': user_id}).to_list(length=20)
    except Exception:
        logger.warning('Could not load push subscriptions for user %s', user_id)
        return

    for sub in subscriptions:
        subscription_info = {'endpoint': sub['endpoint'], 'keys': sub['keys']}
        try:
            status_code = await asyncio.wait_for(
                asyncio.to_thread(_send_one, subscription_info, title, body, tag),
                timeout=PUSH_TIMEOUT_SECONDS + 2,
            )
        except Exception:
            logger.warning('Push send errored for user %s', user_id)
            continue
        if status_code in (404, 410):
            # The browser revoked this subscription or it expired; stop sending to it.
            await remove_subscription(sub['endpoint'])

"""Periodic background job: push notifications for Premium expiring soon / expired.

Started once in server.py's lifespan, alongside the performance sampler. The
actual expiry state changes (process_expired_premiums) already exist in
premium_service and are also triggered on-demand from the admin dashboard;
this job's only job is to notice the same conditions proactively and push
the affected user, exactly once per occurrence.
"""

import asyncio
import logging
from datetime import datetime, timezone

from services.premium_service import premium_service
from services.db_service import get_users_collection
from services import push_service

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 1800  # 30 minutes
EXPIRING_SOON_WINDOW_DAYS = 1


async def _notify_expiring_soon() -> None:
    """Push once per user when their Premium will expire within the window."""
    expiring = await premium_service.get_expiring_soon(days=EXPIRING_SOON_WINDOW_DAYS)
    users = get_users_collection()
    for user in expiring:
        if user.get('premium_expiry_notice_sent'):
            continue
        await push_service.send_push(
            user['user_id'], 'Premium expiring soon',
            'Your Premium access expires within 24 hours.',
            tag='premium_expiring_soon',
        )
        await users.update_one(
            {'user_id': user['user_id']},
            {'$set': {'premium_expiry_notice_sent': True}},
        )


async def _notify_expired() -> None:
    """Push once per user whose Premium has just expired, then flip their status."""
    users = get_users_collection()
    now = datetime.now(timezone.utc).isoformat()
    about_to_expire = await users.find(
        {'premium_status': True, 'premium_expires_at': {'$ne': None, '$lte': now}},
        {'_id': 0, 'user_id': 1},
    ).to_list(length=500)

    await premium_service.process_expired_premiums()

    for doc in about_to_expire:
        await push_service.send_push(
            doc['user_id'], 'Premium expired',
            'Your Premium access has expired.',
            tag='premium_expired',
        )


async def check_premium_expiry() -> None:
    await _notify_expiring_soon()
    await _notify_expired()


async def run_premium_expiry_notifier() -> None:
    """Runs forever until the caller cancels the task (see server.py's lifespan).

    Sleeps before the first check too: this task is spawned fresh on every
    app startup (including inside tests that boot the app's lifespan with a
    mocked database), and a check that fired immediately raced those tests'
    own database assertions.
    """
    while True:
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
        try:
            await check_premium_expiry()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception('Premium expiry notifier failed; will retry next interval')

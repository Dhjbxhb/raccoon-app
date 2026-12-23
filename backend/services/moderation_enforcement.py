"""
Automatic moderation enforcement (Phase 2 plan, sections 8 and 9).

Rule A - confirmed violation in chat text or live video: warnings for the first two
    violations in 24 hours, then a 10-minute suspension + admin notification on the
    third (owner rule). See handle_text_violation and handle_camera_violation.
Rule B - 10 reports against one account within a rolling 2 hours:
    warning + 30-minute suspension + admin notification.

Admin notification is persisted to the admin action log, which the dashboard
reads. Real-time push to admins is not part of this module.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from models.admin_log import AdminActionType
from services.admin_log_service import AdminLogService
from services.ban_service import ban_service
from services.db_service import get_reports_collection
from services.user_notifier import notify_active_user
from services import push_service

logger = logging.getLogger(__name__)

VIOLATION_SUSPENSION_MINUTES = 10
REPORT_THRESHOLD = 10
REPORT_WINDOW = timedelta(hours=2)
REPORT_SUSPENSION_MINUTES = 30
SYSTEM_ACTOR_ID = 'system'


async def suspend_for_violation(user_id: str, is_guest: bool, category: str) -> Optional[str]:
    """Apply Rule A. Returns the suspension expiry, or None if nothing was applied."""
    reason = f'Community guidelines violation ({category}). Warning issued.'
    expiry = await ban_service.apply_suspension(
        user_id, VIOLATION_SUSPENSION_MINUTES, reason, is_guest=is_guest
    )
    await _notify_admins(
        user_id, is_guest, expiry,
        trigger='confirmed_violation',
        details={'category': category, 'minutes': VIOLATION_SUSPENSION_MINUTES},
    )
    if expiry is not None:
        await push_service.send_push(
            user_id, 'Account suspended',
            f'Your account is suspended for {VIOLATION_SUSPENSION_MINUTES} minutes for a guidelines violation.',
            tag='moderation_suspension',
        )
    return expiry


async def count_recent_reports(reported_id: str, now: Optional[datetime] = None) -> int:
    """Count reports received against an account inside the rolling window."""
    now = now or datetime.now(timezone.utc)
    cutoff = (now - REPORT_WINDOW).isoformat()
    return await get_reports_collection().count_documents(
        {'reported_id': reported_id, 'created_at': {'$gte': cutoff}}
    )


async def apply_report_threshold(reported_id: str, reported_is_guest: bool) -> Optional[str]:
    """Count the rolling window and apply Rule B only when the count lands on the threshold.

    Exact equality means reports 11 and later in the same window do not re-trigger it.
    """
    count = await count_recent_reports(reported_id)
    if count != REPORT_THRESHOLD:
        return None
    return await suspend_for_report_threshold(reported_id, reported_is_guest, count)


async def suspend_for_report_threshold(
    reported_id: str, reported_is_guest: bool, report_count: int
) -> Optional[str]:
    """Apply Rule B. Called only when the newest report makes the count hit the threshold."""
    reason = (f'{REPORT_THRESHOLD} reports received within 2 hours. Warning issued.')
    expiry = await ban_service.apply_suspension(
        reported_id, REPORT_SUSPENSION_MINUTES, reason, is_guest=reported_is_guest
    )
    await _notify_admins(
        reported_id, reported_is_guest, expiry,
        trigger='report_threshold',
        details={'report_count': report_count, 'minutes': REPORT_SUSPENSION_MINUTES},
    )
    if expiry is not None:
        # Warning and suspension notice for the user (Phase 2 section 9). Disconnects them
        # if connected; if offline, the stored suspension is shown at their next login.
        await notify_active_user(
            reported_id,
            'user_banned',
            {
                'reason': (
                    f'Warning: your account received {REPORT_THRESHOLD} reports within 2 hours. '
                    f'It is suspended for {REPORT_SUSPENSION_MINUTES} minutes.'
                ),
                'expires_at': expiry,
            },
            disconnect=True,
        )
        await push_service.send_push(
            reported_id, 'Account suspended',
            f'Your account received {REPORT_THRESHOLD} reports within 2 hours and is suspended for {REPORT_SUSPENSION_MINUTES} minutes.',
            tag='moderation_suspension',
        )
    return expiry


CAMERA_REPEAT_WINDOW = timedelta(hours=24)
CAMERA_WARNING = 'warning'
CAMERA_SUSPENDED = 'suspended'

# Text rule (owner instruction): warn for the first two confirmed violations within the
# window; the third suspends. Warnings are counted in the same rolling 24-hour window.
TEXT_WARNING_LIMIT = 2
TEXT_VIOLATION_WINDOW = timedelta(hours=24)
ACTION_WARNING = 'warning'
ACTION_SUSPENDED = 'suspended'


async def _count_recent_warnings(user_id: str, window: timedelta, now: datetime) -> int:
    return await AdminLogService.get_collection().count_documents({
        'target_id': user_id,
        'action_type': AdminActionType.AUTO_WARNING.value,
        'created_at': {'$gte': (now - window).isoformat()},
    })


async def _log_warning(user_id: str, is_guest: bool, trigger: str, category: str) -> None:
    await AdminLogService.log_action(
        action_type=AdminActionType.AUTO_WARNING,
        admin_id=SYSTEM_ACTOR_ID,
        admin_username='system',
        target_id=user_id,
        target_type='guest' if is_guest else 'user',
        details={'trigger': trigger, 'category': category},
    )
    await push_service.send_push(
        user_id, 'Community guidelines warning',
        'Your account received a warning. Repeated violations will suspend your account.',
        tag='moderation_warning',
    )


async def handle_text_violation(user_id: str, is_guest: bool, category: str) -> Tuple[str, Optional[str], int]:
    """Text rule: violations 1 and 2 within 24 hours are warnings; violation 3 suspends
    for 10 minutes. Returns (action, expiry, warnings_issued_including_this_one).
    Concurrent violations may both count the same prior warnings; that only duplicates
    a warning and never shortens or lengthens a suspension."""
    now = datetime.now(timezone.utc)
    prior = await _count_recent_warnings(user_id, TEXT_VIOLATION_WINDOW, now)
    if prior < TEXT_WARNING_LIMIT:
        await _log_warning(user_id, is_guest, 'text_violation', category)
        return ACTION_WARNING, None, prior + 1
    expiry = await suspend_for_violation(user_id, is_guest, category)
    return ACTION_SUSPENDED, expiry, prior + 1


async def handle_camera_violation(user_id: str, is_guest: bool, category: str) -> Tuple[str, Optional[str], int]:
    """Camera rule (owner instruction, same as text): violations 1 and 2 within 24 hours
    are warnings; violation 3 suspends for 10 minutes. Prior warnings are read from the
    admin log, so no new schema is needed. Returns (action, expiry, warnings_issued)."""
    now = datetime.now(timezone.utc)
    prior = await _count_recent_warnings(user_id, CAMERA_REPEAT_WINDOW, now)
    if prior < TEXT_WARNING_LIMIT:
        await _log_warning(user_id, is_guest, 'camera_violation', category)
        return CAMERA_WARNING, None, prior + 1

    reason = f'Repeated camera violation ({category}). Suspended for {VIOLATION_SUSPENSION_MINUTES} minutes.'
    expiry = await ban_service.apply_suspension(
        user_id, VIOLATION_SUSPENSION_MINUTES, reason, is_guest=is_guest
    )
    await _notify_admins(
        user_id, is_guest, expiry,
        trigger='camera_repeat',
        details={'category': category, 'minutes': VIOLATION_SUSPENSION_MINUTES},
    )
    if expiry is not None:
        await push_service.send_push(
            user_id, 'Account suspended',
            f'Your account is suspended for {VIOLATION_SUSPENSION_MINUTES} minutes for a guidelines violation.',
            tag='moderation_suspension',
        )
    return CAMERA_SUSPENDED, expiry, prior + 1


async def _notify_admins(
    user_id: str, is_guest: bool, expiry: Optional[str], *, trigger: str, details: dict
) -> None:
    if expiry is None:
        # Nothing new was applied (permanent ban already stands, or account missing).
        logger.info('Automatic suspension not applied (trigger=%s)', trigger)
        return
    await AdminLogService.log_action(
        action_type=AdminActionType.AUTO_SUSPENSION,
        admin_id=SYSTEM_ACTOR_ID,
        admin_username='system',
        target_id=user_id,
        target_type='guest' if is_guest else 'user',
        details={**details, 'trigger': trigger, 'expires_at': expiry},
    )

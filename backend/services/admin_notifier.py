"""
Push realtime events to verified admin subscribers. Services call notify_admins without
importing the socket layer; the socket layer registers its sender at startup.
"""

import logging
from typing import Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

AdminNotifier = Callable[[str, dict], Awaitable[None]]

_notifier: Optional[AdminNotifier] = None


def register_admin_notifier(notifier: Optional[AdminNotifier]) -> None:
    global _notifier
    _notifier = notifier


async def notify_admins(event: str, data: dict) -> None:
    """Best effort: a realtime failure must never fail the action that triggered it."""
    if _notifier is None:
        return
    try:
        await _notifier(event, data)
    except Exception as e:
        logger.error('Admin realtime notification failed (%s)', type(e).__name__)

"""
Push a server event to a user's live socket, if they are connected.

Services call notify_active_user without importing the socket layer (which would be
a circular import). The socket layer registers its sender at startup.
"""

import logging
from typing import Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

UserNotifier = Callable[[str, str, dict, bool], Awaitable[None]]

_notifier: Optional[UserNotifier] = None


def register_user_notifier(notifier: Optional[UserNotifier]) -> None:
    global _notifier
    _notifier = notifier


async def notify_active_user(user_id: str, event: str, data: dict, *, disconnect: bool = False) -> None:
    """Send event to the user's connected socket. Offline users see the stored state at next login."""
    if _notifier is None:
        logger.info('No socket notifier registered; event %s not pushed', event)
        return
    await _notifier(user_id, event, data, disconnect)

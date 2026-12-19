"""
Server-side admin verification shared by HTTP admin routes and realtime subscriptions.

Admin status is always re-read from the database; a JWT claim alone is never trusted.
"""

from services.auth_service import AuthService, token_is_current, token_issued_at
from services.ban_service import ban_service
from services.db_service import get_users_collection


class AdminAccessError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


async def verify_admin_token(token: str, users=None) -> dict:
    """Return the token payload (with username) for a current, active admin, or raise AdminAccessError."""
    users = users if users is not None else get_users_collection()
    payload = AuthService.decode_token(token)
    if not payload:
        raise AdminAccessError(401, "Invalid token")

    if payload.get('is_guest'):
        raise AdminAccessError(403, "Admin access required")

    admin_user = await users.find_one({'user_id': payload['user_id']}, {'_id': 0})

    if not admin_user:
        raise AdminAccessError(401, "Account no longer exists")

    if not token_is_current(token_issued_at(payload), admin_user.get('token_valid_after')):
        raise AdminAccessError(401, "Session has been logged out, please sign in again")

    if not admin_user.get('is_admin', False):
        raise AdminAccessError(403, "Admin access required")

    if await ban_service.member_ban_active(admin_user):
        raise AdminAccessError(403, "Account is banned")

    payload['username'] = admin_user.get('username', 'Admin')
    return payload


async def still_admin(user_id: str, issued_at: float, users=None) -> bool:
    """Re-check an open admin subscription against the database (logout, demotion, ban)."""
    users = users if users is not None else get_users_collection()
    admin_user = await users.find_one({'user_id': user_id}, {'_id': 0})
    if not admin_user or not admin_user.get('is_admin', False):
        return False
    if not token_is_current(issued_at, admin_user.get('token_valid_after')):
        return False
    return not await ban_service.member_ban_active(admin_user)

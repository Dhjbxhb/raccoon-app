"""
Ban Enforcement Service

Handles ban status checks, temp ban expiry, and ban enforcement across the application.
"""

from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Tuple
from services.db_service import get_users_collection, get_guests_collection
from services import push_service


class BanService:
    """Service for managing and enforcing user bans"""

    @staticmethod
    async def member_ban_active(member: dict) -> bool:
        """Check a loaded member without a second query on ordinary sign-ins."""
        if not member.get('is_banned'):
            return False
        if not member.get('ban_expires_at'):
            return True
        active, _, _ = await BanService.check_ban_status(member['user_id'])
        return active
    
    @staticmethod
    async def find_target(user_id: str, is_guest: Optional[bool] = None):
        """Respect the recorded account type. Older reports may omit it."""
        if is_guest is not True:
            member = await get_users_collection().find_one({'user_id': user_id}, {'_id': 0, 'username': 1})
            if member or is_guest is False:
                return member, False
        guest = await get_guests_collection().find_one({'guest_id': user_id}, {'_id': 0, 'username': 1})
        return guest, True

    @staticmethod
    async def check_ban_status(user_id: str, is_guest: bool = False) -> Tuple[bool, Optional[str], Optional[str]]:
        """
        Check if a user is currently banned.
        Automatically clears expired temp bans.
        
        Returns: (is_banned, ban_reason, ban_expires_at)
        """
        collection = get_guests_collection() if is_guest else get_users_collection()
        account = {'guest_id' if is_guest else 'user_id': user_id}
        user = await collection.find_one(account, {'_id': 0})
        if not user or not user.get('is_banned'):
            return False, None, None

        ban_expires_at = user.get('ban_expires_at')
        if ban_expires_at:
            try:
                expiry = datetime.fromisoformat(ban_expires_at.replace('Z', '+00:00'))
            except (AttributeError, ValueError):
                return True, user.get('ban_reason'), ban_expires_at
            now = datetime.now(timezone.utc)
            if expiry.tzinfo is not None and now >= expiry:
                result = await collection.update_one(
                    {**account, 'is_banned': True, 'ban_expires_at': ban_expires_at,
                     'banned_at': user.get('banned_at')},
                    {'$set': {
                        'is_banned': False,
                        'ban_reason': None,
                        'ban_expires_at': None,
                        'auto_unbanned_at': now.isoformat(),
                    }},
                )
                if result.matched_count:
                    return False, None, None
                # A concurrent ban or unban now owns the decision.
                user = await collection.find_one(account, {'_id': 0})
                if not user or not user.get('is_banned'):
                    return False, None, None

        return True, user.get('ban_reason'), user.get('ban_expires_at')
    
    @staticmethod
    async def ban_user(
        user_id: str,
        reason: Optional[str] = None,
        duration_hours: Optional[int] = None,
        banned_by: Optional[str] = None,
        is_guest: bool = False
    ) -> Dict:
        """
        Ban a user (permanent or temporary)
        
        Args:
            user_id: The user to ban
            reason: Ban reason
            duration_hours: If provided, creates a temp ban
            banned_by: Admin user ID who issued the ban
            is_guest: Whether this is a guest user
        """
        if is_guest:
            collection = get_guests_collection()
            id_field = 'guest_id'
        else:
            collection = get_users_collection()
            id_field = 'user_id'
        
        update_data = {
            'is_banned': True,
            'ban_reason': reason,
            'banned_at': datetime.now(timezone.utc).isoformat(),
            'banned_by': banned_by
        }
        
        if duration_hours:
            from datetime import timedelta
            expires_at = datetime.now(timezone.utc) + timedelta(hours=duration_hours)
            update_data['ban_expires_at'] = expires_at.isoformat()
            ban_type = 'temporary'
        else:
            update_data['ban_expires_at'] = None
            ban_type = 'permanent'
        
        result = await collection.update_one(
            {id_field: user_id},
            {'$set': update_data, '$unset': {'banned_until': ''}}
        )

        if result.modified_count > 0 and not is_guest:
            message = (
                'Your account has been permanently banned.' if ban_type == 'permanent'
                else f'Your account has been suspended for {duration_hours} hours.'
            )
            await push_service.send_push(user_id, 'Account banned', message, tag='account_ban')

        return {
            'success': result.modified_count > 0,
            'ban_type': ban_type,
            'expires_at': update_data.get('ban_expires_at')
        }
    
    @staticmethod
    async def apply_suspension(
        user_id: str,
        minutes: int,
        reason: str,
        is_guest: bool = False,
    ) -> Optional[str]:
        """
        Suspend for a fixed number of minutes without shortening an existing ban.

        Returns the active expiry ISO string, or None when the account is missing
        or already has a permanent ban. Uses a compare-and-set on the observed
        state so a concurrent ban or unban is never silently overwritten.
        """
        collection = get_guests_collection() if is_guest else get_users_collection()
        id_field = 'guest_id' if is_guest else 'user_id'
        now = datetime.now(timezone.utc)
        proposed = now + timedelta(minutes=minutes)

        for _ in range(3):
            account = await collection.find_one(
                {id_field: user_id}, {'_id': 0, 'is_banned': 1, 'ban_expires_at': 1}
            )
            if account is None:
                return None
            observed_expiry = account.get('ban_expires_at') if account.get('is_banned') else None
            if account.get('is_banned'):
                if observed_expiry is None:
                    return None  # permanent ban already stands
                try:
                    current = datetime.fromisoformat(observed_expiry.replace('Z', '+00:00'))
                except (AttributeError, ValueError):
                    current = None
                if current is not None and current.tzinfo is not None and current >= proposed:
                    return observed_expiry  # a longer suspension already stands

            expiry_iso = proposed.isoformat()
            result = await collection.update_one(
                {
                    id_field: user_id,
                    # $ne matches a missing field too; a plain False would not.
                    'is_banned': True if account.get('is_banned') else {'$ne': True},
                    'ban_expires_at': observed_expiry,
                },
                {
                    '$set': {
                        'is_banned': True,
                        'ban_reason': reason,
                        'ban_expires_at': expiry_iso,
                        'banned_at': now.isoformat(),
                        'banned_by': 'system',
                    },
                    '$unset': {'banned_until': ''},
                },
            )
            if result.matched_count:
                return expiry_iso
        return None

    @staticmethod
    async def unban_user(user_id: str, unbanned_by: Optional[str] = None, is_guest: bool = False) -> bool:
        """
        Unban a user (clear all ban-related fields)
        """
        if is_guest:
            collection = get_guests_collection()
            id_field = 'guest_id'
        else:
            collection = get_users_collection()
            id_field = 'user_id'
        
        result = await collection.update_one(
            {id_field: user_id},
            {'$set': {
                'is_banned': False,
                'ban_reason': None,
                'ban_expires_at': None,
                'unbanned_at': datetime.now(timezone.utc).isoformat(),
                'unbanned_by': unbanned_by
            }, '$unset': {'banned_until': ''}}
        )
        
        return result.modified_count > 0
    
    @staticmethod
    async def process_expired_bans() -> int:
        """
        Process all expired temp bans across the system.
        Can be called periodically via a scheduled task.
        
        Returns: Number of users unbanned
        """
        now = datetime.now(timezone.utc).isoformat()
        unbanned_count = 0
        
        # Process users
        users = get_users_collection()
        result = await users.update_many(
            {
                'is_banned': True,
                'ban_expires_at': {'$ne': None, '$lte': now}
            },
            {'$set': {
                'is_banned': False,
                'ban_reason': None,
                'ban_expires_at': None,
                'auto_unbanned_at': now
            }}
        )
        unbanned_count += result.modified_count
        
        # Process guests
        guests = get_guests_collection()
        result = await guests.update_many(
            {
                'is_banned': True,
                'ban_expires_at': {'$ne': None, '$lte': now}
            },
            {'$set': {
                'is_banned': False,
                'ban_reason': None,
                'ban_expires_at': None,
                'auto_unbanned_at': now
            }}
        )
        unbanned_count += result.modified_count
        
        return unbanned_count


# Singleton instance
ban_service = BanService()

from fastapi import APIRouter, Depends, HTTPException, Header, Query, Request
from pydantic import BaseModel, PositiveInt
from typing import Optional, List
from datetime import datetime, timezone, timedelta
from services.db_service import (
    get_users_collection, get_guests_collection, get_matches_collection,
    get_messages_collection, get_reports_collection, get_sessions_collection,
    get_database
)
from services.admin_log_service import admin_log_service
from services.ban_service import ban_service
from services.auth_service import AuthService, token_is_current, token_issued_at  # noqa: F401 (tests patch these via routes.admin)
from services.admin_access import AdminAccessError, verify_admin_token
from services.premium_service import premium_service
from models.admin_log import AdminActionType
from models.subscription import get_plan_by_id
import uuid

router = APIRouter(prefix="/admin", tags=["admin"])

# ============================================
# MODELS
# ============================================

class PremiumUpdate(BaseModel):
    premium: bool
    duration_days: Optional[int] = None  # None = permanent

class AdminUpdate(BaseModel):
    is_admin: bool

class BanUpdate(BaseModel):
    is_banned: bool
    duration_hours: Optional[PositiveInt] = None  # None = permanent
    reason: Optional[str] = None

class ReportAction(BaseModel):
    status: str  # reviewed, ignored, actioned
    admin_notes: Optional[str] = None
    ban_user: Optional[bool] = False
    ban_duration_hours: Optional[PositiveInt] = None

class CreateReport(BaseModel):
    reported_id: str
    reason: str
    details: Optional[str] = None
    session_id: Optional[str] = None

# ============================================
# AUTH MIDDLEWARE
# ============================================

async def get_current_admin(authorization: Optional[str] = Header(None)):
    """Verify admin access - ONLY admins can access admin routes.

    Admin status is re-checked against the database on every request rather
    than trusted from the JWT claim alone, so revoking an admin's privileges
    takes effect immediately instead of waiting for their token to expire.
    """
    if not authorization or not authorization.startswith('Bearer '):
        raise HTTPException(status_code=401, detail="Missing token")
    
    token = authorization.replace('Bearer ', '')
    try:
        return await verify_admin_token(token, get_users_collection())
    except AdminAccessError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)

# ============================================
# PREMIUM OVERRIDE ENDPOINTS DISABLED
# ============================================

class SetPremiumRequest(BaseModel):
    user_id: str
    force_premium: bool
    is_guest: bool = False

@router.post("/dev/set-premium")
async def dev_set_premium(request: SetPremiumRequest):
    raise HTTPException(
        status_code=403,
        detail="Premium override is disabled. Premium can only be granted by completed payment or authorized backend admin actions."
    )

@router.get("/dev/check-premium/{user_id}")
async def dev_check_premium(user_id: str, is_guest: bool = False):
    raise HTTPException(
        status_code=403,
        detail="Premium override diagnostics are disabled. Use authenticated premium status endpoints instead."
    )

# ============================================
# DASHBOARD STATS
# ============================================

@router.get("/dashboard")
async def get_dashboard_stats(admin = Depends(get_current_admin)):
    """Get comprehensive dashboard statistics with comparisons"""
    users_collection = get_users_collection()
    guests_collection = get_guests_collection()
    matches_collection = get_matches_collection()
    messages_collection = get_messages_collection()
    reports_collection = get_reports_collection()
    
    # Time ranges
    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_start = today_start - timedelta(days=1)
    week_start = today_start - timedelta(days=7)
    month_start = today_start - timedelta(days=30)
    
    # User counts
    total_users = await users_collection.count_documents({})
    total_guests = await guests_collection.count_documents({})
    premium_users = await users_collection.count_documents({'premium_status': True})
    banned_users = await users_collection.count_documents({'is_banned': True})
    
    # Active users (last 5 minutes = "online now")
    five_min_ago = (now - timedelta(minutes=5)).isoformat()
    online_users = await users_collection.count_documents({
        'last_active': {'$gte': five_min_ago}
    })
    online_guests = await guests_collection.count_documents({
        'last_active': {'$gte': five_min_ago}
    })
    
    # Active today
    active_today = await users_collection.count_documents({
        'last_active': {'$gte': today_start.isoformat()}
    })
    active_yesterday = await users_collection.count_documents({
        'last_active': {
            '$gte': yesterday_start.isoformat(),
            '$lt': today_start.isoformat()
        }
    })
    
    # Matches
    matches_today = await matches_collection.count_documents({
        'created_at': {'$gte': today_start.isoformat()}
    })
    matches_yesterday = await matches_collection.count_documents({
        'created_at': {
            '$gte': yesterday_start.isoformat(),
            '$lt': today_start.isoformat()
        }
    })
    total_matches = await matches_collection.count_documents({})
    
    # Messages
    messages_today = await messages_collection.count_documents({
        'timestamp': {'$gte': today_start.isoformat()}
    })
    messages_yesterday = await messages_collection.count_documents({
        'timestamp': {
            '$gte': yesterday_start.isoformat(),
            '$lt': today_start.isoformat()
        }
    })
    total_messages = await messages_collection.count_documents({})
    
    # Reports
    total_reports = await reports_collection.count_documents({})
    pending_reports = await reports_collection.count_documents({'status': 'pending'})
    reports_today = await reports_collection.count_documents({
        'created_at': {'$gte': today_start.isoformat()}
    })
    
    # New signups
    new_users_today = await users_collection.count_documents({
        'created_at': {'$gte': today_start.isoformat()}
    })
    new_users_yesterday = await users_collection.count_documents({
        'created_at': {
            '$gte': yesterday_start.isoformat(),
            '$lt': today_start.isoformat()
        }
    })
    new_users_week = await users_collection.count_documents({
        'created_at': {'$gte': week_start.isoformat()}
    })
    new_users_month = await users_collection.count_documents({
        'created_at': {'$gte': month_start.isoformat()}
    })
    
    # Premium stats
    premium_expiring_soon = await users_collection.count_documents({
        'premium_status': True,
        'premium_expires_at': {
            '$lte': (now + timedelta(days=7)).isoformat(),
            '$gte': now.isoformat()
        }
    })
    
    # Calculate comparisons
    def calc_change(today_val, yesterday_val):
        if yesterday_val == 0:
            return 100 if today_val > 0 else 0
        return round(((today_val - yesterday_val) / yesterday_val) * 100, 1)
    
    return {
        'overview': {
            'total_users': total_users,
            'total_guests': total_guests,
            'premium_users': premium_users,
            'banned_users': banned_users,
            'total_matches': total_matches,
            'total_messages': total_messages,
            'total_reports': total_reports
        },
        'live': {
            'online_users': online_users,
            'online_guests': online_guests,
            'total_online': online_users + online_guests
        },
        'today': {
            'active_users': active_today,
            'matches': matches_today,
            'messages': messages_today,
            'new_signups': new_users_today,
            'reports': reports_today
        },
        'yesterday': {
            'active_users': active_yesterday,
            'matches': matches_yesterday,
            'messages': messages_yesterday,
            'new_signups': new_users_yesterday
        },
        'comparisons': {
            'active_users_change': calc_change(active_today, active_yesterday),
            'matches_change': calc_change(matches_today, matches_yesterday),
            'messages_change': calc_change(messages_today, messages_yesterday),
            'signups_change': calc_change(new_users_today, new_users_yesterday)
        },
        'weekly': {
            'new_users': new_users_week
        },
        'monthly': {
            'new_users': new_users_month
        },
        'alerts': {
            'pending_reports': pending_reports,
            'premium_expiring_soon': premium_expiring_soon
        }
    }

# ============================================
# USER MANAGEMENT
# ============================================

@router.get("/users")
async def get_users(
    admin = Depends(get_current_admin),
    search: Optional[str] = Query(None),
    filter: Optional[str] = Query("all"),  # all, premium, banned, guests
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100)
):
    """Get paginated list of users with search and filter"""
    users_collection = get_users_collection()
    guests_collection = get_guests_collection()
    
    # Build query
    query = {}
    if search:
        query['$or'] = [
            {'username': {'$regex': search, '$options': 'i'}},
            {'email': {'$regex': search, '$options': 'i'}},
            {'user_id': {'$regex': search, '$options': 'i'}}
        ]
    
    if filter == 'premium':
        query['premium_status'] = True
    elif filter == 'banned':
        query['is_banned'] = True
    
    # Get counts
    total_users = await users_collection.count_documents(query)
    
    # Paginate
    skip = (page - 1) * limit
    users_cursor = users_collection.find(query, {'_id': 0, 'password_hash': 0}).skip(skip).limit(limit).sort('created_at', -1)
    users = await users_cursor.to_list(length=limit)
    
    # Get guest count for stats
    total_guests = await guests_collection.count_documents({})
    premium_count = await users_collection.count_documents({'premium_status': True})
    banned_count = await users_collection.count_documents({'is_banned': True})
    
    # If filter is guests, get guests instead
    guests = []
    if filter == 'guests':
        guests_cursor = guests_collection.find({}, {'_id': 0}).skip(skip).limit(limit).sort('created_at', -1)
        guests = await guests_cursor.to_list(length=limit)
    
    return {
        'users': users if filter != 'guests' else [],
        'guests': guests if filter == 'guests' else [],
        'pagination': {
            'page': page,
            'limit': limit,
            'total': total_users if filter != 'guests' else total_guests,
            'pages': (total_users // limit) + (1 if total_users % limit else 0)
        },
        'stats': {
            'total': total_users,
            'premium': premium_count,
            'banned': banned_count,
            'guests': total_guests,
            'active': await users_collection.count_documents({
                'last_active': {'$gte': (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()}
            })
        }
    }

@router.get("/users/{user_id}")
async def get_user_details(user_id: str, admin = Depends(get_current_admin)):
    """Get detailed user profile for admin view"""
    users_collection = get_users_collection()
    guests_collection = get_guests_collection()
    matches_collection = get_matches_collection()
    messages_collection = get_messages_collection()
    reports_collection = get_reports_collection()
    
    # Try to find user
    user = await users_collection.find_one({'user_id': user_id}, {'_id': 0, 'password_hash': 0})
    is_guest = False
    
    if not user:
        # Try guest
        user = await guests_collection.find_one({'guest_id': user_id}, {'_id': 0})
        is_guest = True
        
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    # Get activity stats
    user_id_field = 'guest_id' if is_guest else 'user_id'
    actual_id = user.get(user_id_field)
    
    # Match count
    match_count = await matches_collection.count_documents({
        '$or': [
            {'user1_id': actual_id},
            {'user2_id': actual_id}
        ]
    })
    
    # Message count
    message_count = await messages_collection.count_documents({
        'sender_id': actual_id
    })
    
    # Report stats
    reports_received = await reports_collection.count_documents({
        'reported_id': actual_id
    })
    reports_made = await reports_collection.count_documents({
        'reporter_id': actual_id
    })
    
    # Recent matches
    recent_matches = await matches_collection.find({
        '$or': [
            {'user1_id': actual_id},
            {'user2_id': actual_id}
        ]
    }, {'_id': 0}).sort('created_at', -1).limit(10).to_list(length=10)
    
    # Calculate time on platform
    created_at = user.get('created_at')
    if created_at:
        if isinstance(created_at, str):
            created_dt = datetime.fromisoformat(created_at.replace('Z', '+00:00'))
        else:
            created_dt = created_at
        days_on_platform = (datetime.now(timezone.utc) - created_dt).days
    else:
        days_on_platform = 0
    
    return {
        'user': user,
        'is_guest': is_guest,
        'stats': {
            'total_matches': match_count,
            'total_messages': message_count,
            'reports_received': reports_received,
            'reports_made': reports_made,
            'days_on_platform': days_on_platform
        },
        'recent_matches': recent_matches
    }

@router.post("/users/{user_id}/ban")
async def ban_user(user_id: str, data: BanUpdate, request: Request, admin = Depends(get_current_admin)):
    """Ban or unban a user with optional duration and full audit logging"""
    target_user, is_guest = await ban_service.find_target(user_id)
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")
    
    # Get client IP for audit
    client_ip = request.client.host
    forwarded_for = request.headers.get('X-Forwarded-For')
    if forwarded_for:
        client_ip = forwarded_for.split(',')[0].strip()
    
    if data.is_banned:
        # Ban user using ban service
        result = await ban_service.ban_user(
            user_id=user_id,
            reason=data.reason,
            duration_hours=data.duration_hours,
            banned_by=admin['user_id'],
            is_guest=is_guest
        )

        # Apply the ban immediately to a live session, instead of only
        # blocking the user's next authenticate/join_queue call.
        force_ban_disconnect = getattr(request.app.state, 'force_ban_disconnect', None)
        if force_ban_disconnect is not None:
            await force_ban_disconnect(user_id, is_guest, data.reason, result.get('expires_at'))

        # Determine action type for audit log
        action_type = AdminActionType.TEMP_BAN_USER if data.duration_hours else AdminActionType.BAN_USER
        
        # Log the action
        await admin_log_service.log_action(
            action_type=action_type,
            admin_id=admin['user_id'],
            admin_username=admin.get('username', 'Admin'),
            target_id=user_id,
            target_type='user',
            target_username=target_user.get('username'),
            details={
                'reason': data.reason,
                'duration_hours': data.duration_hours,
                'ban_type': 'temporary' if data.duration_hours else 'permanent',
                'expires_at': result.get('expires_at')
            },
            ip_address=client_ip
        )
        
        action = "banned"
        duration = f" for {data.duration_hours} hours" if data.duration_hours else " permanently"
    else:
        # Unban user
        await ban_service.unban_user(
            user_id=user_id,
            unbanned_by=admin['user_id'],
            is_guest=is_guest
        )
        
        # Log the unban action
        await admin_log_service.log_action(
            action_type=AdminActionType.UNBAN_USER,
            admin_id=admin['user_id'],
            admin_username=admin.get('username', 'Admin'),
            target_id=user_id,
            target_type='user',
            target_username=target_user.get('username'),
            details={'previous_reason': data.reason},
            ip_address=client_ip
        )
        
        action = "unbanned"
        duration = ""
    
    return {'message': f'User {action}{duration}', 'success': True}

@router.post("/users/{user_id}/premium")
async def update_premium(user_id: str, data: PremiumUpdate, request: Request, admin = Depends(get_current_admin)):
    """Update user premium status with optional duration and full audit logging"""
    users_collection = get_users_collection()
    
    # Get target user info for logging
    target_user = await users_collection.find_one({'user_id': user_id}, {'_id': 0, 'username': 1})
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")
    
    # Get client IP for audit
    client_ip = request.client.host
    forwarded_for = request.headers.get('X-Forwarded-For')
    if forwarded_for:
        client_ip = forwarded_for.split(',')[0].strip()
    
    if data.premium:
        # Grant premium using premium service
        result = await premium_service.grant_premium(
            user_id=user_id,
            duration_days=data.duration_days,
            tier='premium',
            granted_by=admin['user_id'],
            reason='admin_grant'
        )
        
        # Log the action
        await admin_log_service.log_action(
            action_type=AdminActionType.GRANT_PREMIUM,
            admin_id=admin['user_id'],
            admin_username=admin.get('username', 'Admin'),
            target_id=user_id,
            target_type='user',
            target_username=target_user.get('username'),
            details={
                'duration_days': data.duration_days,
                'grant_type': 'temporary' if data.duration_days else 'lifetime',
                'expires_at': result.get('expires_at')
            },
            ip_address=client_ip
        )
        
        action = "granted"
        duration = f" for {data.duration_days} days" if data.duration_days else " (lifetime)"
    else:
        # Remove premium
        await premium_service.remove_premium(
            user_id=user_id,
            removed_by=admin['user_id'],
            reason='admin_removal'
        )
        
        # Log the removal action
        await admin_log_service.log_action(
            action_type=AdminActionType.REMOVE_PREMIUM,
            admin_id=admin['user_id'],
            admin_username=admin.get('username', 'Admin'),
            target_id=user_id,
            target_type='user',
            target_username=target_user.get('username'),
            details={'reason': 'admin_removal'},
            ip_address=client_ip
        )
        
        action = "removed"
        duration = ""
    
    return {'message': f'Premium {action}{duration}', 'success': True}

@router.post("/users/{user_id}/admin")
async def update_admin_status(user_id: str, data: AdminUpdate, request: Request, admin = Depends(get_current_admin)):
    """Update user admin status with audit logging"""
    users_collection = get_users_collection()
    
    # Get target user info for logging
    target_user = await users_collection.find_one({'user_id': user_id}, {'_id': 0, 'username': 1})
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")
    
    # Get client IP for audit
    client_ip = request.client.host
    forwarded_for = request.headers.get('X-Forwarded-For')
    if forwarded_for:
        client_ip = forwarded_for.split(',')[0].strip()
    
    result = await users_collection.update_one(
        {'user_id': user_id},
        {'$set': {'is_admin': data.is_admin}}
    )
    
    if result.modified_count == 0:
        raise HTTPException(status_code=404, detail="User not found or no change")
    
    # Log the action
    action_type = AdminActionType.GRANT_ADMIN if data.is_admin else AdminActionType.REMOVE_ADMIN
    await admin_log_service.log_action(
        action_type=action_type,
        admin_id=admin['user_id'],
        admin_username=admin.get('username', 'Admin'),
        target_id=user_id,
        target_type='user',
        target_username=target_user.get('username'),
        details={'new_admin_status': data.is_admin},
        ip_address=client_ip
    )
    
    return {'message': f'Admin status updated to {data.is_admin}', 'success': True}

# ============================================
# REPORTS MANAGEMENT
# ============================================

@router.get("/reports")
async def get_reports(
    admin = Depends(get_current_admin),
    status: Optional[str] = Query(None),  # pending, reviewed, ignored, actioned
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100)
):
    """Get paginated list of reports"""
    reports_collection = get_reports_collection()
    
    query = {}
    if status:
        query['status'] = status
    
    total = await reports_collection.count_documents(query)
    skip = (page - 1) * limit
    
    reports_cursor = reports_collection.find(query, {'_id': 0}).skip(skip).limit(limit).sort('created_at', -1)
    reports = await reports_cursor.to_list(length=limit)
    
    # Get stats
    pending = await reports_collection.count_documents({'status': 'pending'})
    reviewed = await reports_collection.count_documents({'status': 'reviewed'})
    actioned = await reports_collection.count_documents({'status': 'actioned'})
    
    return {
        'reports': reports,
        'pagination': {
            'page': page,
            'limit': limit,
            'total': total,
            'pages': (total // limit) + (1 if total % limit else 0)
        },
        'stats': {
            'pending': pending,
            'reviewed': reviewed,
            'actioned': actioned,
            'total': total
        }
    }

@router.post("/reports/{report_id}/action")
async def action_report(report_id: str, data: ReportAction, request: Request, admin = Depends(get_current_admin)):
    """Take action on a report with full audit logging"""
    reports_collection = get_reports_collection()
    report = await reports_collection.find_one({'report_id': report_id}, {'_id': 0})
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")

    if data.ban_user and report.get('reported_id'):
        reported_user, is_guest = await ban_service.find_target(
            report['reported_id'], report.get('reported_is_guest')
        )
        if not reported_user:
            raise HTTPException(status_code=404, detail="Reported user not found")

    # Get client IP for audit
    client_ip = request.client.host
    forwarded_for = request.headers.get('X-Forwarded-For')
    if forwarded_for:
        client_ip = forwarded_for.split(',')[0].strip()
    
    update_data = {
        'status': data.status,
        'admin_notes': data.admin_notes,
        'reviewed_at': datetime.now(timezone.utc).isoformat(),
        'reviewed_by': admin['user_id']
    }
    
    await reports_collection.update_one(
        {'report_id': report_id},
        {'$set': update_data}
    )
    
    # Determine action type for audit log
    if data.status == 'actioned':
        action_type = AdminActionType.ACTION_REPORT
    elif data.status == 'ignored':
        action_type = AdminActionType.DISMISS_REPORT
    else:
        action_type = AdminActionType.REVIEW_REPORT
    
    # Log the report action
    await admin_log_service.log_action(
        action_type=action_type,
        admin_id=admin['user_id'],
        admin_username=admin.get('username', 'Admin'),
        target_id=report_id,
        target_type='report',
        target_username=report.get('reported_username'),
        details={
            'status': data.status,
            'admin_notes': data.admin_notes,
            'reported_id': report.get('reported_id'),
            'reporter_id': report.get('reporter_id'),
            'reason': report.get('reason'),
            'ban_user': data.ban_user,
            'ban_duration_hours': data.ban_duration_hours
        },
        ip_address=client_ip
    )
    
    # Ban user if requested
    if data.ban_user and report.get('reported_id'):
        await ban_service.ban_user(
            user_id=report['reported_id'],
            reason=f"Banned from report: {report.get('reason')}",
            duration_hours=data.ban_duration_hours,
            banned_by=admin['user_id'],
            is_guest=is_guest
        )
        
        # Log the ban action separately
        action_type = AdminActionType.TEMP_BAN_USER if data.ban_duration_hours else AdminActionType.BAN_USER
        await admin_log_service.log_action(
            action_type=action_type,
            admin_id=admin['user_id'],
            admin_username=admin.get('username', 'Admin'),
            target_id=report['reported_id'],
            target_type='user',
            target_username=reported_user.get('username') if reported_user else None,
            details={
                'reason': f"Banned from report: {report.get('reason')}",
                'duration_hours': data.ban_duration_hours,
                'from_report_id': report_id
            },
            ip_address=client_ip
        )
    
    return {'message': 'Report updated', 'success': True}

# ============================================
# MATCHES & SESSIONS
# ============================================

@router.get("/matches")
async def get_matches(
    admin = Depends(get_current_admin),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    user_id: Optional[str] = Query(None)
):
    """Get match history"""
    matches_collection = get_matches_collection()
    
    query = {}
    if user_id:
        query['$or'] = [
            {'user1_id': user_id},
            {'user2_id': user_id}
        ]
    
    total = await matches_collection.count_documents(query)
    skip = (page - 1) * limit
    
    matches_cursor = matches_collection.find(query, {'_id': 0}).skip(skip).limit(limit).sort('created_at', -1)
    matches = await matches_cursor.to_list(length=limit)
    
    return {
        'matches': matches,
        'pagination': {
            'page': page,
            'limit': limit,
            'total': total,
            'pages': (total // limit) + (1 if total % limit else 0)
        }
    }

@router.get("/matches/{session_id}/messages")
async def get_session_messages(session_id: str, admin = Depends(get_current_admin)):
    """Get messages from a specific session"""
    messages_collection = get_messages_collection()
    
    messages_cursor = messages_collection.find(
        {'session_id': session_id}, 
        {'_id': 0}
    ).sort('timestamp', 1)
    messages = await messages_cursor.to_list(length=1000)
    
    return {'messages': messages, 'count': len(messages)}

# ============================================
# PREMIUM MANAGEMENT
# ============================================

@router.get("/premium")
async def get_premium_users(
    admin = Depends(get_current_admin),
    filter: Optional[str] = Query("active"),  # active, expired, expiring
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100)
):
    """Get premium users with filters"""
    users_collection = get_users_collection()
    now = datetime.now(timezone.utc).isoformat()
    
    query = {}
    if filter == 'active':
        query['premium_status'] = True
    elif filter == 'expired':
        query['$and'] = [
            {'premium_status': False},
            {'premium_expires_at': {'$exists': True, '$ne': None}}
        ]
    elif filter == 'expiring':
        week_later = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
        query['$and'] = [
            {'premium_status': True},
            {'premium_expires_at': {'$lte': week_later, '$gte': now}}
        ]
    
    total = await users_collection.count_documents(query)
    skip = (page - 1) * limit
    
    users_cursor = users_collection.find(query, {'_id': 0, 'password_hash': 0}).skip(skip).limit(limit).sort('premium_granted_at', -1)
    users = await users_cursor.to_list(length=limit)
    
    # Stats
    active_premium = await users_collection.count_documents({'premium_status': True})
    expiring_soon = await users_collection.count_documents({
        'premium_status': True,
        'premium_expires_at': {
            '$lte': (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
            '$gte': now
        }
    })
    
    return {
        'users': users,
        'pagination': {
            'page': page,
            'limit': limit,
            'total': total,
            'pages': (total // limit) + (1 if total % limit else 0)
        },
        'stats': {
            'active': active_premium,
            'expiring_soon': expiring_soon
        }
    }


@router.get("/payments")
async def get_payments(
    admin = Depends(get_current_admin),
    search: Optional[str] = Query(None),
    status: Optional[str] = Query("all"),  # all, active, cancelled, expired
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100)
):
    """Get a paginated list of Premium purchases, newest first."""
    db = get_database()
    subscriptions_collection = db['subscriptions']
    users_collection = get_users_collection()

    query = {}
    if status and status != 'all':
        query['status'] = status

    if search:
        matching_users = await users_collection.find(
            {'$or': [
                {'username': {'$regex': search, '$options': 'i'}},
                {'email': {'$regex': search, '$options': 'i'}},
                {'user_id': {'$regex': search, '$options': 'i'}}
            ]},
            {'_id': 0, 'user_id': 1}
        ).to_list(length=500)
        matching_ids = [u['user_id'] for u in matching_users]
        if not matching_ids:
            return {
                'payments': [],
                'pagination': {'page': page, 'limit': limit, 'total': 0, 'pages': 0},
                'stats': {'total_revenue': 0, 'total_payments': 0}
            }
        query['user_id'] = {'$in': matching_ids}

    total = await subscriptions_collection.count_documents(query)
    skip = (page - 1) * limit

    cursor = subscriptions_collection.find(query, {'_id': 0}).sort('created_at', -1).skip(skip).limit(limit)
    payments = await cursor.to_list(length=limit)

    # Resolve buyer username/email for this page only
    buyer_ids = list({p['user_id'] for p in payments})
    buyers_list = await users_collection.find(
        {'user_id': {'$in': buyer_ids}},
        {'_id': 0, 'user_id': 1, 'username': 1, 'email': 1}
    ).to_list(length=len(buyer_ids) or 1)
    buyers = {u['user_id']: u for u in buyers_list}

    results = []
    for p in payments:
        plan = get_plan_by_id(p.get('plan_id', ''))
        buyer = buyers.get(p['user_id'])
        results.append({
            'payment_id': p['subscription_id'],
            'user_id': p['user_id'],
            'username': buyer['username'] if buyer else None,
            'email': buyer['email'] if buyer else None,
            'plan_id': p.get('plan_id'),
            'plan_name': plan.display_name if plan else p.get('plan_type'),
            'duration_days': plan.billing_period_days if plan else None,
            'amount': (p.get('amount_paid', 0) or 0) / 100,
            'currency': p.get('currency', 'usd'),
            'card_brand': p.get('card_brand'),
            'card_last4': p.get('card_last4'),
            'provider': p.get('provider'),
            'status': p.get('status'),
            'start_date': p.get('start_date'),
            'expiry_date': p.get('expiry_date'),
            'created_at': p.get('created_at')
        })

    # Revenue total across the full filtered set, not just this page
    revenue_agg = await subscriptions_collection.aggregate([
        {'$match': query},
        {'$group': {'_id': None, 'total': {'$sum': '$amount_paid'}}}
    ]).to_list(length=1)
    total_revenue = (revenue_agg[0]['total'] / 100) if revenue_agg else 0

    return {
        'payments': results,
        'pagination': {
            'page': page,
            'limit': limit,
            'total': total,
            'pages': (total // limit) + (1 if total % limit else 0)
        },
        'stats': {
            'total_revenue': total_revenue,
            'total_payments': total
        }
    }

# ============================================
# SETUP / UTILITY
# ============================================

@router.get("/logs")
async def get_admin_logs(
    admin = Depends(get_current_admin),
    admin_id: Optional[str] = Query(None),
    target_id: Optional[str] = Query(None),
    action_type: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=100)
):
    """Get admin action audit logs with filters"""
    result = await admin_log_service.get_logs(
        admin_id=admin_id,
        target_id=target_id,
        action_type=action_type,
        page=page,
        limit=limit
    )
    return result

@router.get("/logs/user/{user_id}")
async def get_user_admin_history(user_id: str, admin = Depends(get_current_admin)):
    """Get all admin actions taken on a specific user"""
    logs = await admin_log_service.get_user_action_history(user_id)
    return {'logs': logs, 'count': len(logs)}

@router.post("/process-expired")
async def process_expired_items(admin = Depends(get_current_admin)):
    """Manually trigger processing of expired bans and premiums"""
    unbanned_count = await ban_service.process_expired_bans()
    expired_premium_count = await premium_service.process_expired_premiums()
    
    return {
        'success': True,
        'unbanned_users': unbanned_count,
        'expired_premiums': expired_premium_count
    }

# ============================================
# CHARTS DATA
# ============================================

@router.get("/charts/users-growth")
async def get_users_growth(admin = Depends(get_current_admin), days: int = Query(7, ge=1, le=30)):
    """Get daily user growth data for charts"""
    users_collection = get_users_collection()
    guests_collection = get_guests_collection()
    
    now = datetime.now(timezone.utc)
    data = []
    
    for i in range(days - 1, -1, -1):
        day_start = (now - timedelta(days=i)).replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        
        new_users = await users_collection.count_documents({
            'created_at': {
                '$gte': day_start.isoformat(),
                '$lt': day_end.isoformat()
            }
        })
        new_guests = await guests_collection.count_documents({
            'created_at': {
                '$gte': day_start.isoformat(),
                '$lt': day_end.isoformat()
            }
        })
        
        data.append({
            'date': day_start.strftime('%Y-%m-%d'),
            'label': day_start.strftime('%b %d'),
            'users': new_users,
            'guests': new_guests,
            'total': new_users + new_guests
        })
    
    return {'data': data, 'days': days}


@router.get("/charts/activity")
async def get_activity_chart(admin = Depends(get_current_admin), hours: int = Query(24, ge=1, le=48)):
    """Get hourly activity data for charts."""
    series = (
        (get_users_collection(), 'last_active', 'active_users'),
        (get_guests_collection(), 'last_active', 'active_guests'),
        (get_matches_collection(), 'created_at', 'matches'),
    )
    messages_collection = get_messages_collection()
    current_hour = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    first_hour = current_hour - timedelta(hours=hours - 1)
    hour_starts = [first_hour + timedelta(hours=i) for i in range(hours)]
    boundaries = [hour.isoformat() for hour in hour_starts] + [
        (current_hour + timedelta(hours=1)).isoformat()
    ]
    data = [{'time': hour.strftime('%H:%M'), 'hour': hour.hour} for hour in hour_starts]

    for collection, field, key in series:
        rows = await collection.aggregate([
            {'$match': {field: {'$gte': boundaries[0], '$lt': boundaries[-1]}}},
            {'$bucket': {
                'groupBy': {'$cond': [{'$isArray': f'${field}'}, None, f'${field}']},
                'boundaries': boundaries,
                'default': 'unbucketed',
            }},
        ]).to_list(length=hours + 1)
        counts = {row['_id']: row['count'] for row in rows}
        for point, start, end in zip(data, boundaries, boundaries[1:]):
            if 'unbucketed' in counts:
                # A legacy timestamp array can satisfy more than one hourly query.
                point[key] = await collection.count_documents({field: {'$gte': start, '$lt': end}})
            else:
                point[key] = counts.get(start, 0)

    for point, start, end in zip(data, boundaries, boundaries[1:]):
        point['messages'] = await messages_collection.count_documents({
            'timestamp': {'$gte': start, '$lt': end},
        })

    return {'data': data, 'hours': hours}


@router.get("/charts/geo")
async def get_geo_stats(admin = Depends(get_current_admin)):
    """Get geographic distribution of users"""
    users_collection = get_users_collection()
    guests_collection = get_guests_collection()
    
    # Aggregate by country
    user_countries = await users_collection.aggregate([
        {'$match': {'country_code': {'$exists': True, '$ne': None}}},
        {'$group': {'_id': '$country_code', 'count': {'$sum': 1}}},
        {'$sort': {'count': -1}},
        {'$limit': 10}
    ]).to_list(10)
    
    guest_countries = await guests_collection.aggregate([
        {'$match': {'country_code': {'$exists': True, '$ne': None}}},
        {'$group': {'_id': '$country_code', 'count': {'$sum': 1}}},
        {'$sort': {'count': -1}},
        {'$limit': 10}
    ]).to_list(10)
    
    # Combine and sort
    country_map = {}
    for c in user_countries:
        country_map[c['_id']] = {'users': c['count'], 'guests': 0}
    for c in guest_countries:
        if c['_id'] in country_map:
            country_map[c['_id']]['guests'] = c['count']
        else:
            country_map[c['_id']] = {'users': 0, 'guests': c['count']}
    
    # Convert to list
    countries = [
        {'country': k, 'users': v['users'], 'guests': v['guests'], 'total': v['users'] + v['guests']}
        for k, v in country_map.items()
    ]
    countries.sort(key=lambda x: x['total'], reverse=True)
    
    return {'countries': countries[:10]}


# ============================================
# SYSTEM HEALTH
# ============================================

@router.get("/system/health")
async def get_system_health(admin = Depends(get_current_admin)):
    """Get system health metrics"""
    from services.db_service import DatabaseService
    import time
    
    # Test database latency
    start = time.time()
    try:
        db = DatabaseService.get_db()
        await db.command('ping')
        db_latency = round((time.time() - start) * 1000, 2)
        db_status = 'healthy'
    except Exception as e:
        db_latency = 0
        db_status = f'error: {str(e)}'
    
    # Get active socket connections (from memory - tracked by socket handlers)
    # This is a placeholder - actual implementation would track connections
    active_connections = 0  # Would be tracked by socket manager
    
    return {
        'status': 'healthy' if db_status == 'healthy' else 'degraded',
        'database': {
            'status': db_status,
            'latency_ms': db_latency
        },
        'sockets': {
            'active_connections': active_connections
        },
        'timestamp': datetime.now(timezone.utc).isoformat()
    }


# ============================================
# LIVE SESSIONS
# ============================================

def _session_start_microseconds(field: str) -> dict:
    """Build a MongoDB expression for a BSON Date or ISO session timestamp."""
    timestamp = f'${field}'
    iso_timestamp = (
        r'^((?!0000)[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2})'
        r'(?:(:[0-9]{2})(?:\.([0-9]{1,6}))?)?(Z|[+-](?:[01][0-9]|2[0-3]):?[0-5][0-9])?\z'
    )
    # Parse whole seconds first because BSON Date conversion can round fractions near the epoch.
    whole_seconds = {'$convert': {
        'input': {'$concat': [
            {'$arrayElemAt': ['$$iso.captures', 0]},
            {'$ifNull': [{'$arrayElemAt': ['$$iso.captures', 1]}, ':00']},
            {'$ifNull': [{'$arrayElemAt': ['$$iso.captures', 3]}, 'Z']},
        ]},
        'to': 'date',
        'onError': None,
        'onNull': None,
    }}
    fractional_microseconds = {'$toInt': {'$substrBytes': [{'$concat': [
        {'$ifNull': [{'$arrayElemAt': ['$$iso.captures', 2]}, '']}, '000000',
    ]}, 0, 6]}}
    return {'$switch': {
        'branches': [
            {'case': {'$eq': [{'$type': timestamp}, 'date']},
             'then': {'$multiply': [{'$toLong': timestamp}, 1000]}},
            {'case': {'$eq': [{'$type': timestamp}, 'string']}, 'then': {'$let': {
                'vars': {'iso': {'$regexFind': {'input': timestamp, 'regex': iso_timestamp}}},
                'in': {'$cond': [
                    {'$ne': ['$$iso', None]},
                    {'$add': [{'$multiply': [{'$toLong': whole_seconds}, 1000]}, fractional_microseconds]},
                    None,
                ]},
            }}},
        ],
        'default': None,
    }}


@router.get("/sessions/live")
async def get_live_sessions(admin = Depends(get_current_admin), limit: int = Query(20, ge=1, le=100)):
    """Get currently active sessions."""
    rows = await get_sessions_collection().aggregate([
        {'$match': {'status': {'$in': ['active', 'searching']}}},
        {'$project': {
            '_id': 0,
            'session': '$$ROOT',
            'start_microseconds': {'$ifNull': [
                _session_start_microseconds('start_time'),
                _session_start_microseconds('started_at'),
            ]},
        }},
        {'$sort': {'start_microseconds': -1, 'session._id': 1}},
        {'$limit': limit},
        {'$unset': 'session._id'},
    ]).to_list(limit)

    sessions = []
    now = datetime.now(timezone.utc)
    now_microseconds = (now - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(microseconds=1)
    for row in rows:
        session = row['session']
        started = row['start_microseconds']
        if started is not None:
            session['duration_minutes'] = round(max(0, now_microseconds - started) / 60_000_000, 1)
        elif session.get('start_time') or session.get('started_at'):
            session['duration_minutes'] = 0
        sessions.append(session)

    return {'sessions': sessions, 'count': len(sessions)}


@router.post("/sessions/{session_id}/disconnect")
async def disconnect_session(session_id: str, request: Request, admin = Depends(get_current_admin)):
    """End an exact match without disconnecting the participants' sockets."""
    force_end_match = getattr(request.app.state, 'force_end_match', None)
    if force_end_match is None:
        raise HTTPException(status_code=503, detail="Session disconnect unavailable")

    async def audit(ended_by):
        if await admin_log_service.get_collection().find_one(
            {'action_type': AdminActionType.SESSION_TERMINATE.value, 'target_id': session_id, 'target_type': 'session'},
            {'_id': 1},
        ):
            return
        admin_username = admin.get('username', 'Admin')
        if ended_by != admin['user_id']:
            original_admin = await get_users_collection().find_one({'user_id': ended_by}, {'username': 1})
            admin_username = (original_admin or {}).get('username', 'Admin')
        await admin_log_service.log_action(
            action_type=AdminActionType.SESSION_TERMINATE,
            admin_id=ended_by,
            admin_username=admin_username,
            target_id=session_id,
            target_type='session',
            details={'reason': 'Admin forced disconnect'},
        )

    if not await force_end_match(session_id, admin['user_id'], audit):
        raise HTTPException(status_code=404, detail="Session not found")

    return {'success': True, 'session_id': session_id}

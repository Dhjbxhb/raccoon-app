"""
Socket.IO Event Handlers for the Raccoon App
PERFORMANCE OPTIMIZED - Target: <100ms game response

Handles all real-time communication including:
- Authentication
- Matching queue management
- Chat messaging with moderation
- WebRTC signaling
- Game events (Raccoon Feud, UNO, Draw & Guess)
- Private Rooms
- Premium feature enforcement
"""

import socketio
import logging
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import count
import uuid
import asyncio
from time import monotonic, perf_counter
from typing import Callable
from bson import ObjectId
from pymongo.results import UpdateResult
from services.matching_service import matching_queue
from services.auth_service import AuthService, token_is_current, token_issued_at, new_revocation_cutoff
from services.ban_service import ban_service
from services.premium_service import premium_service
from services.stats_service import stats_service
from middleware.premium_guard import premium_guard, PremiumFeature
from services.db_service import (
    get_users_collection, 
    get_guests_collection, 
    get_blocked_users_collection, 
    get_messages_collection,
    get_sessions_collection
)
from services.game_service import feud_service
from services.moderation_service import content_moderator
from services.user_notifier import register_user_notifier
from services.admin_notifier import register_admin_notifier
from services.admin_access import AdminAccessError, still_admin, verify_admin_token
from services.moderation_enforcement import (
    ACTION_WARNING,
    CAMERA_SUSPENDED,
    CAMERA_WARNING,
    TEXT_WARNING_LIMIT,
    VIOLATION_SUSPENSION_MINUTES,
    handle_camera_violation,
    handle_text_violation,
)
from services.camera_moderation import STATUS_CONFIRMED, camera_verifier
from models.message import MessageCreate
import services.room_service as room_service
from utils.validators import calculate_age

# PERFORMANCE: Reduce logging overhead
logger = logging.getLogger(__name__)
logger.setLevel(logging.WARNING)  # Only warnings and errors

CURRENT_SESSION_FIELD = 'currentSessionId'
DISCONNECT_IO_TIMEOUT_SECONDS = 3.0


@dataclass(eq=False)
class SocketOwner:
    sid: str
    user_id: str
    is_guest: bool
    generation: int
    issued_at: float
    closing: bool = False
    revoked: bool = False


active_user_sockets: dict[str, SocketOwner] = {}
CAMERA_FRAME_MIN_INTERVAL = 10  # seconds between verified frames per sender
CAMERA_FRAME_TRACKING_LIMIT = 10_000
camera_frame_last_sent: dict[str, float] = {}


def build_partner_payload(partner_user: dict) -> dict:
    """Shared shape for the matched partner's profile info - shown while
    connecting and kept in a small overlay once the video call starts."""
    return {
        'user_id': partner_user.get('user_id') or partner_user.get('guest_id'),
        'username': partner_user.get('username'),
        'gender': partner_user.get('gender'),
        'age': calculate_age(partner_user.get('date_of_birth')),
        'country': partner_user.get('country'),
        'country_code': partner_user.get('country_code'),
        'country_flag': partner_user.get('country_flag'),
        'avatar_url': partner_user.get('avatar_url') or partner_user.get('photo_url'),
        'is_premium': partner_user.get('premium_status', partner_user.get('premium', False)),
    }


def get_actor_collection(is_guest: bool):
    return get_guests_collection() if is_guest else get_users_collection()


def get_actor_query(user_id: str, is_guest: bool) -> dict:
    return {'guest_id': user_id} if is_guest else {'user_id': user_id}


async def set_current_session_id(
    user_id: str, is_guest: bool, session_id: str | None, *, expected_session_id: str | None,
) -> UpdateResult:
    collection = get_actor_collection(is_guest)
    query = get_actor_query(user_id, is_guest)
    query[CURRENT_SESSION_FIELD] = expected_session_id
    return await collection.update_one(
        query,
        {
            '$set': {
                CURRENT_SESSION_FIELD: session_id,
                'last_active': datetime.now(timezone.utc).isoformat()
            }
        }
    )


def get_session_participants(session_data: dict | None) -> list[dict]:
    if not session_data:
        return []

    return [
        {
            'user_id': session_data['user1'].get('user_id'),
            'is_guest': session_data['user1'].get('is_guest', False)
        },
        {
            'user_id': session_data['user2'].get('user_id'),
            'is_guest': session_data['user2'].get('is_guest', False)
        }
    ]


async def sync_users_current_session(
    participants: list[dict], session_id: str | None, *, expected_session_id: str,
) -> None:
    valid_participants = [participant for participant in participants if participant.get('user_id')]
    if not valid_participants:
        return

    await asyncio.gather(*[
        set_current_session_id(
            participant['user_id'], participant.get('is_guest', False), session_id,
            expected_session_id=expected_session_id,
        )
        for participant in valid_participants
    ])


# PERFORMANCE: Async helper for parallel emissions
async def emit_to_both_fast(sio, event, data, socket1, socket2):
    """Emit to both players in parallel for faster delivery"""
    await asyncio.gather(
        sio.emit(event, data, room=socket1),
        sio.emit(event, data, room=socket2)
    )


async def get_active_game_state(session_id: str) -> dict:
    """Get active game state for session (used for reconnection)"""
    from services.uno_service import uno_service
    
    # Check for active UNO game
    uno_game = uno_service.get_game(session_id)
    if uno_game and uno_game.get('status') == 'active':
        return {'game_type': 'uno', 'game_state': uno_game}
    
    # Check for active Feud game
    feud_game = feud_service.get_game(session_id)
    if feud_game and feud_game.get('status') == 'active':
        return {'game_type': 'feud', 'game_state': feud_game}
    
    return None


async def register_socket_handlers(
    sio: socketio.AsyncServer,
    *,
    observe_realtime: Callable[[str, float], None] | None = None,
    accepting_traffic: Callable[[], bool] | None = None,
):
    """Register all Socket.IO event handlers"""

    async def _notify_connected_user(user_id: str, event: str, data: dict, disconnect: bool) -> None:
        owner = active_user_sockets.get(user_id)
        if owner is None or owner.closing:
            return
        await sio.emit(event, data, room=owner.sid)
        if disconnect:
            await sio.disconnect(owner.sid)

    register_user_notifier(_notify_connected_user)

    admin_report_subscribers: dict[str, tuple[str, float]] = {}

    async def _notify_admin_subscribers(event: str, data: dict) -> None:
        for sid, (user_id, issued_at) in list(admin_report_subscribers.items()):
            if not await still_admin(user_id, issued_at, get_users_collection()):
                admin_report_subscribers.pop(sid, None)
                await sio.emit('admin_session_ended', {}, room=sid)
                continue
            await sio.emit(event, data, room=sid)

    register_admin_notifier(_notify_admin_subscribers)

    @sio.event
    async def admin_subscribe_reports(sid, data):
        """Admin dashboard opts in to realtime report events. Verified server-side each time."""
        token = data.get('token') if isinstance(data, dict) else None
        if not isinstance(token, str) or not token:
            await sio.emit('admin_subscribe_failed', {'detail': 'Missing token'}, room=sid)
            return
        try:
            payload = await verify_admin_token(token, get_users_collection())
        except AdminAccessError as e:
            await sio.emit('admin_subscribe_failed', {'detail': e.detail}, room=sid)
            return
        except Exception as e:
            logger.error('Admin subscription check failed (%s)', type(e).__name__)
            await sio.emit('admin_subscribe_failed', {'detail': 'Admin check unavailable'}, room=sid)
            return
        admin_report_subscribers[sid] = (payload['user_id'], token_issued_at(payload))
        await sio.emit('admin_subscribed', {}, room=sid)

    @dataclass
    class RoomMatchAttempt:
        cancelled: bool = False

    room_match_attempts: dict[str, RoomMatchAttempt] = {}
    connected_sockets: dict[str, int] = {}
    disconnect_tasks: set[asyncio.Task] = set()
    reservation_tasks: set[asyncio.Task[bool]] = set()
    draining_realtime_writes = False
    admin_disconnect_tasks: dict[str, asyncio.Task] = {}
    competing_match_starts: Counter[str] = Counter()

    @contextmanager
    def track_competing_start(session_id):
        competing_match_starts[session_id] += 1
        try:
            yield
        finally:
            competing_match_starts[session_id] -= 1
            if not competing_match_starts[session_id]:
                del competing_match_starts[session_id]

    def disconnect_finished(task):
        disconnect_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error('Disconnect task failed unexpectedly (%s)', type(task.exception()).__name__)

    async def drain_realtime_writes():
        nonlocal draining_realtime_writes
        draining_realtime_writes = True
        while disconnect_tasks or reservation_tasks:
            await asyncio.gather(*disconnect_tasks, *reservation_tasks, return_exceptions=True)

    def accepting_reservations() -> bool:
        return not draining_realtime_writes and (accepting_traffic is None or accepting_traffic())

    generations = count(1)
    pending_authentications: dict[tuple[str, bool], dict[int, float]] = {}

    def is_current_owner(owner: SocketOwner | None) -> bool:
        return (
            owner is not None and not owner.closing and not owner.revoked and owner.sid in connected_sockets
            and active_user_sockets.get(owner.user_id) is owner
        )

    def is_current_match(owner: SocketOwner | None, session_id: str) -> bool:
        if not is_current_owner(owner):
            return False
        current = matching_queue.get_session(owner.user_id)
        return current is not None and current['session_id'] == session_id

    def is_current_room(owner: SocketOwner | None, room_code: str) -> bool:
        return is_current_owner(owner) and room_service.get_player_room_code(owner.user_id) == room_code

    def is_current_context(owner: SocketOwner | None, context: dict | None) -> bool:
        if not context:
            return False
        if context['context_type'] == 'room':
            return is_current_room(owner, context['room_code'])
        return is_current_match(owner, context['session_id'])

    @asynccontextmanager
    async def owned_session(sid):
        try:
            session = await sio.get_session(sid)
        except KeyError:
            session = {}
        # Snapshot the ownership generation so a later reauthentication cannot
        # give a handler that was already suspended authority over another session.
        owner = session.get('owner')
        yield dict(session) if is_current_owner(owner) and owner.sid == sid else {}

    async def get_live_user_payload(user_id: str, fallback_username: str = 'Player'):
        owner = active_user_sockets.get(user_id)
        if not is_current_owner(owner):
            return None, 'Both room players must stay connected before starting.'

        sid = owner.sid
        async with owned_session(sid) as socket_session:
            is_guest = socket_session.get('is_guest', False)
            username = socket_session.get('username', fallback_username)

        collection = get_actor_collection(is_guest)
        user_doc = await collection.find_one(get_actor_query(user_id, is_guest), {'_id': 0})
        if not user_doc:
            return None, 'Player data could not be loaded.'

        premium_status = False
        if not is_guest:
            premium_status, _tier, _expires = await premium_service.check_premium_status(user_id)

        if not is_current_owner(owner):
            return None, 'Both room players must stay connected before starting.'

        return {
            'user_id': user_id,
            'socket_id': sid,
            'username': user_doc.get('username', username),
            'gender': user_doc.get('gender', 'any'),
            'country': user_doc.get('country', 'Unknown'),
            'country_code': user_doc.get('country_code', ''),
            'is_guest': is_guest,
            'premium_status': premium_status,
            'premium': premium_status,
        }, None

    async def get_live_room_players(room_code: str):
        room_players = room_service.get_room_players(room_code)
        resolved_players = []
        for room_player in room_players:
            resolved_player, error = await get_live_user_payload(room_player['id'], room_player.get('username', 'Player'))
            if error:
                return None, error
            resolved_players.append(resolved_player)
        return resolved_players, None

    async def retry_match_operation(operation, *, description):
        for _ in range(2):
            try:
                await operation()
                return True
            except Exception as exc:
                logger.warning('Match %s failed (%s)', description, type(exc).__name__)
        return False

    async def persist_match_reservation(match, *, room_is_current=None):
        session_id = match['session_id']
        players = (match['user1'], match['user2'])
        owners = [active_user_sockets.get(player['user_id']) for player in players]
        participants = get_session_participants(match)
        record = {'_id': ObjectId(), 'session_id': session_id}
        started = perf_counter() if observe_realtime is not None else None
        insert_attempted = pointers_attempted = committed = False

        def is_pending():
            return (
                accepting_reservations()
                and matching_queue.can_commit_reservation(session_id)
                and all(is_current_owner(owner) and owner.sid == player['socket_id']
                        for owner, player in zip(owners, players))
                and (room_is_current is None or room_is_current())
            )

        async def clear_pointer(participant):
            return await retry_match_operation(
                lambda: set_current_session_id(**participant, session_id=None, expected_session_id=session_id),
                description='reservation pointer rollback',
            )

        try:
            if not is_pending():
                return False
            sessions = get_sessions_collection()
            insert_attempted = True
            await sessions.insert_one({
                **record,
                'user1_id': players[0]['user_id'],
                'user2_id': players[1]['user_id'],
                'user1_username': players[0].get('username', ''),
                'user2_username': players[1].get('username', ''),
                'user1_is_guest': players[0].get('is_guest', False),
                'user2_is_guest': players[1].get('is_guest', False),
                'user1_country': players[0].get('country', ''),
                'user2_country': players[1].get('country', ''),
                'start_time': match['created_at'],
                'end_time': None,
                'status': 'pending',
                'duration_seconds': 0,
                'message_count': 0,
                'end_reason': None,
            })
            if not is_pending():
                return False

            pointers_attempted = True
            # Wait for both writes to settle before attempting compensation.
            results = await asyncio.gather(*(
                set_current_session_id(**participant, session_id=session_id, expected_session_id=None)
                for participant in participants
            ), return_exceptions=True)
            if any(isinstance(result, BaseException) or result.matched_count != 1 for result in results):
                raise RuntimeError('Match pointer claim did not succeed for both participants')
            if not is_pending():
                return False

            result = await sessions.update_one({**record, 'status': 'pending'}, {'$set': {'status': 'active'}})
            if result.matched_count != 1:
                raise RuntimeError('Pending match document could not be activated')
            if not is_pending() or not matching_queue.commit_reservation(session_id):
                return False

            committed = True
            for player in players:
                stats_service.start_match_session(player['user_id'])
            if started is not None:
                observe_realtime('match_persistence', (perf_counter() - started) * 1000)
            return True
        except Exception as exc:
            logger.warning('Match reservation persistence failed (%s)', type(exc).__name__)
            return committed
        finally:
            if not committed:
                rollback = []
                if insert_attempted:
                    rollback.append(retry_match_operation(
                        lambda: sessions.delete_one(record), description='reservation document rollback'
                    ))
                if pointers_attempted:
                    rollback.extend(clear_pointer(participant) for participant in participants)
                clean = False
                try:
                    clean = all(await asyncio.gather(*rollback))
                finally:
                    matching_queue.rollback_reservation(session_id, {
                        owner.user_id for owner in owners if is_current_owner(owner)
                    } if clean and accepting_reservations() else set())

    async def commit_match(match, owner, *, room_is_current=None):
        if not accepting_reservations():
            matching_queue.rollback_reservation(match['session_id'], set())
            return False

        # The Socket.IO request may be cancelled while a database write is in
        # flight. Let the bounded driver operation settle before compensating.
        task = asyncio.create_task(persist_match_reservation(match, room_is_current=room_is_current))
        reservation_tasks.add(task)
        task.add_done_callback(reservation_tasks.discard)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            matching_queue.cancel_reservation(owner.user_id, owner.sid, session_id=match['session_id'])
            await asyncio.shield(task)
            raise

    async def announce_match(match, *, recipient=None, room_code=None, initiator_id=None):
        session_id = match['session_id']
        started = perf_counter() if observe_realtime is not None else None
        for user, partner in ((match['user1'], match['user2']), (match['user2'], match['user1'])):
            if recipient is not None and recipient != user['user_id']:
                continue
            payload = {'session_id': session_id, 'partner': build_partner_payload(partner)}
            event = 'match_found'
            if room_code is not None:
                event = 'private_room_match_started'
                payload.update(room_code=room_code, initiator_id=initiator_id, auto_start_game=None)

            async def emit_if_current():
                owner = active_user_sockets.get(user['user_id'])
                if is_current_match(owner, session_id):
                    await sio.emit(event, payload, room=owner.sid)

            await retry_match_operation(emit_if_current, description='committed notification')
        if started is not None and recipient is None:
            observe_realtime('match_emit', (perf_counter() - started) * 1000)

    async def notify_unmatched_players(match):
        for participant in get_session_participants(match):
            user_id = participant['user_id']

            async def emit_if_unmatched():
                owner = active_user_sockets.get(user_id)
                if (
                    is_current_owner(owner) and not matching_queue.get_reservation_id(user_id)
                    and not matching_queue.is_user_in_queue(user_id) and not matching_queue.is_user_in_session(user_id)
                ):
                    await sio.emit('queue_left', {'message': 'Left queue', 'was_in_queue': True}, room=owner.sid)

            await retry_match_operation(emit_if_unmatched, description='reservation release notification')

    async def restore_room_waiting_state_for_user(user_id: str):
        room = room_service.get_player_room(user_id)
        if not room:
            return None

        if room.get('status') == 'matching':
            updated_room = room_service.stop_group_matching(room['code'])
            await sio.emit('room_updated', updated_room, room=f"room_{room['code']}")
            return updated_room

        return room

    async def build_room_context_for_user(user_id: str):
        room = room_service.get_player_room(user_id)
        if not room:
            return None

        room_code = room['code']
        room_players = room_service.get_room_players(room_code)
        if not room_players:
            return None

        resolved_players = []
        for room_player in room_players:
            resolved_player, error = await get_live_user_payload(room_player['id'], room_player.get('username', 'Player'))
            if error:
                continue
            resolved_players.append(resolved_player)

        if not resolved_players:
            return None

        context = {
            'context_type': 'room',
            'room_code': room_code,
            'session_id': room['room_id'],
            'created_at': room.get('created_at'),
            'room': room,
            'user1': resolved_players[0],
            'user2': resolved_players[1] if len(resolved_players) > 1 else None,
        }
        return context

    async def get_realtime_context(user_id: str, requested_context_type: str | None = None):
        if requested_context_type == 'room':
            return await build_room_context_for_user(user_id)

        active_session = matching_queue.get_session(user_id)
        if requested_context_type == 'match':
            if not active_session:
                return None
            return {
                'context_type': 'match',
                'room_code': None,
                'session_id': active_session['session_id'],
                'created_at': active_session.get('created_at'),
                'room': None,
                'user1': active_session['user1'],
                'user2': active_session['user2'],
            }

        if active_session:
            return {
                'context_type': 'match',
                'room_code': None,
                'session_id': active_session['session_id'],
                'created_at': active_session.get('created_at'),
                'room': None,
                'user1': active_session['user1'],
                'user2': active_session['user2'],
            }

        return await build_room_context_for_user(user_id)

    def get_partner_from_context(context: dict | None, user_id: str):
        if not context:
            return None

        user1 = context.get('user1')
        user2 = context.get('user2')
        if user1 and user1.get('user_id') == user_id:
            return user2
        if user2 and user2.get('user_id') == user_id:
            return user1
        return None
    
    # ============================================
    # CONNECTION HANDLERS
    # ============================================
    
    @sio.event
    async def connect(sid, environ):
        connected_sockets[sid] = 0
        logger.info(f'Client connected: {sid}')
        await sio.emit('connected', {'sid': sid}, room=sid)

    async def run_disconnect_io(operation, *, description, result=None, attempts=1):
        for _ in range(attempts):
            try:
                async with asyncio.timeout(DISCONNECT_IO_TIMEOUT_SECONDS):
                    await operation()
                return
            except Exception as exc:
                failure_type = type(exc).__name__

        if result is None:
            logger.error('Disconnect %s failed (%s)', description, failure_type)
        else:
            ended_side = 'user1' if result['ended_by'] == result['session']['user1_id'] else 'user2'
            logger.error(
                'Disconnect %s failed (%s) session_id=%s ended_side=%s ended_at=%s duration_seconds=%s message_count=%s',
                description, failure_type, result['session_id'], ended_side, result['session']['ended_at'],
                result['duration_seconds'], result['message_count'],
            )

    def close_session_games(session_id):
        for service in (uno_service, feud_service, draw_game_service):
            try:
                service.end_game(session_id)
            except Exception as exc:
                logger.warning('Session game cleanup failed (%s)', type(exc).__name__)

    async def disconnect_owner(owner: SocketOwner):
        user_id, sid = owner.user_id, owner.sid
        if owner.closing or active_user_sockets.get(user_id) is not owner:
            return
        owner.closing = True
        del active_user_sockets[user_id]
        started = perf_counter() if observe_realtime is not None else None
        ended_at = datetime.now(timezone.utc)

        # Claim local teardown and detach time trackers before any I/O. A
        # replacement socket can create fresh state while this write is pending.
        matching_queue.cancel_reservation(user_id, sid)
        session_data = matching_queue.get_session(user_id)
        if matching_queue.get_socket_id(user_id) == sid:
            matching_queue.remove_from_queue(user_id)

        result = None
        partner_owner = None
        if session_data is not None:
            partner_id = matching_queue.get_partner_id(user_id)
            partner_owner = active_user_sockets.get(partner_id)
            if partner_owner and partner_owner.sid != matching_queue.get_partner_socket(user_id):
                partner_owner = None
            result = matching_queue.end_session(
                user_id, reason='disconnected', expected_session_id=session_data['session_id'], expected_socket_id=sid
            )

        participants = get_session_participants(session_data) if result else []
        platform_seconds = stats_service.detach_platform_session(user_id, ended_at)
        departing_match_seconds = stats_service.detach_match_session(user_id, ended_at) if result else None
        stats = [(user_id, owner.is_guest, platform_seconds, departing_match_seconds)]
        if result:
            for participant in participants:
                if participant['user_id'] != user_id:
                    stats.append((
                        participant['user_id'], participant['is_guest'], 0,
                        stats_service.detach_match_session(participant['user_id'], ended_at),
                    ))
            close_session_games(result['session_id'])

        room = room_service.get_player_room(user_id)
        room_game_ended = room is not None and room['status'] == 'in_game'
        if room:
            attempt = room_match_attempts.get(room['room_id'])
            if attempt:
                attempt.cancelled = True
            close_session_games(room['room_id'])
            if room['status'] in ('in_game', 'matching'):
                room_service.end_room_game(room['code'])
            room_service.leave_room(user_id)

        if started is not None:
            stage = 'disconnect_cleanup_match' if result else 'disconnect_cleanup_idle'
            observe_realtime(stage, (perf_counter() - started) * 1000)

        async def notify_match_partner():
            for event, payload in (
                ('session_ended', {'reason': 'partner_disconnected', 'success': True, 'can_rejoin': True}),
                ('partner_disconnected', {'reason': 'partner_disconnected'}),
            ):
                if not is_current_owner(partner_owner) or matching_queue.is_user_in_session(partner_owner.user_id):
                    return
                await run_disconnect_io(
                    lambda: sio.emit(event, payload, room=partner_owner.sid),
                    description=event, result=result,
                )
            if started is not None:
                observe_realtime('disconnect_partner_notification', (perf_counter() - started) * 1000)

        async def notify_room_players():
            room_code = room['code']
            events = ('player_left', 'room_updated')
            if room_game_ended:
                events += ('room_game_ended',)
            for player in room['players']:
                recipient = active_user_sockets.get(player['id'])
                for event in events:
                    if (
                        not is_current_room(recipient, room_code) or room_service.get_room(room_code) is not room
                        or room_service.get_player_room_code(user_id) == room_code
                    ):
                        break
                    if event == 'room_game_ended' and room['status'] != 'waiting':
                        continue
                    state = room_service.get_room_state(room)
                    payload = {'player_id': user_id, 'room': state} if event == 'player_left' else state
                    await run_disconnect_io(
                        lambda: sio.emit(event, payload, room=recipient.sid), description=event
                    )

        async def finalize_session():
            outcome = await get_sessions_collection().update_one(
                {'session_id': result['session_id'], 'end_reason': {'$ne': 'admin_disconnect'}},
                {'$set': {
                    'status': 'ended',
                    'end_time': result['session']['ended_at'],
                    'ended_by': user_id,
                    'end_reason': 'disconnected',
                    'duration_seconds': result['duration_seconds'],
                    'message_count': result['message_count'],
                }},
            )
            if outcome.matched_count != 1:
                if await get_sessions_collection().find_one({
                    'session_id': result['session_id'], 'end_reason': 'admin_disconnect',
                }, {'_id': 1}):
                    return
                raise RuntimeError('Disconnect session document unavailable')

        async def finish_disconnect():
            try:
                if result:
                    await notify_match_partner()
                if room:
                    await notify_room_players()
            finally:
                persistence_started = perf_counter() if observe_realtime is not None else None
                # Statistics increments cannot be safely replayed after a lost
                # acknowledgement. History and pointer writes are idempotent.
                operations = [
                    run_disconnect_io(
                        lambda snapshot=snapshot: stats_service.persist_disconnect_stats(*snapshot),
                        description='statistics update', result=result,
                    ) for snapshot in stats
                ]
                if result:
                    operations.append(run_disconnect_io(
                        finalize_session, description='session finalization', result=result, attempts=2
                    ))
                    operations.extend(run_disconnect_io(
                        lambda participant=participant: set_current_session_id(
                            **participant, session_id=None, expected_session_id=result['session_id']
                        ),
                        description='session pointer cleanup', result=result, attempts=2,
                    ) for participant in participants)
                await asyncio.gather(*operations)
                if persistence_started is not None:
                    stage = 'disconnect_persistence_match' if result else 'disconnect_persistence_idle'
                    observe_realtime(stage, (perf_counter() - persistence_started) * 1000)

        task = asyncio.create_task(finish_disconnect())
        disconnect_tasks.add(task)
        task.add_done_callback(disconnect_finished)
        await asyncio.shield(task)

    async def complete_admin_disconnect(session_id: str, admin_id: str, audit) -> bool:
        # A reservation may already have activated its MongoDB row while its
        # local commit is still pending. It is not an established match yet.
        if matching_queue.has_reservation(session_id):
            return False
        ended_at = datetime.now(timezone.utc)
        ended_stamp = ended_at.isoformat()
        sessions = get_sessions_collection()
        record = await sessions.find_one_and_update(
            {'session_id': session_id, 'status': {'$in': ['active', 'searching']}},
            {'$set': {
                'status': 'ended', 'end_time': ended_stamp, 'ended_at': ended_stamp,
                'end_reason': 'admin_disconnect', 'ended_by': admin_id,
            }},
        )
        if record is None:
            record = await sessions.find_one({'session_id': session_id, 'status': 'ended'})
            if record is None:
                return False
            if record.get('end_reason') != 'admin_disconnect':
                return True
            # Retry a committed termination whose acknowledgement or audit failed.
            ended_stamp = record.get('end_time') or record.get('ended_at')
            admin_id = record.get('ended_by') or admin_id

        user_id = record.get('user1_id')
        match = matching_queue.get_session(user_id) if user_id else None
        local_result = None
        owners = []
        stats = []
        if match and match['session_id'] == session_id:
            participants = get_session_participants(match)
            local_result = matching_queue.end_session(
                user_id, reason='admin_disconnect', expected_session_id=session_id,
            )
            if local_result:
                for participant in participants:
                    actor_id = participant['user_id']
                    owners.append(active_user_sockets.get(actor_id))
                    stats.append((actor_id, participant['is_guest'], 0,
                                  stats_service.detach_match_session(actor_id, ended_at)))
                close_session_games(session_id)
        else:
            participants = [
                {'user_id': record.get(f'user{side}_id'), 'is_guest': record.get(f'user{side}_is_guest', False)}
                for side in (1, 2)
            ]

        try:
            for owner in owners:
                if is_current_owner(owner) and not matching_queue.is_user_in_session(owner.user_id):
                    await run_disconnect_io(
                        lambda: sio.emit('session_ended', {
                            'reason': 'admin_disconnect', 'success': True, 'can_rejoin': True,
                        }, room=owner.sid),
                        description='admin session notification',
                    )
        finally:
            operations = [
                run_disconnect_io(
                    lambda participant=participant: set_current_session_id(
                        **participant, session_id=None, expected_session_id=session_id,
                    ),
                    description='admin session pointer cleanup', attempts=2,
                ) for participant in participants if participant['user_id']
            ]
            operations.extend(
                run_disconnect_io(
                    lambda snapshot=snapshot: stats_service.persist_disconnect_stats(*snapshot),
                    description='admin match statistics',
                ) for snapshot in stats
            )
            if local_result:
                operations.append(run_disconnect_io(
                    lambda: sessions.update_one(
                        {'session_id': session_id, 'end_reason': 'admin_disconnect', 'end_time': ended_stamp},
                        {'$set': {
                            'duration_seconds': local_result['duration_seconds'],
                            'message_count': local_result['message_count'],
                        }},
                    ),
                    description='admin session totals', attempts=2,
                ))
            await asyncio.gather(*operations)
            await audit(admin_id)
        return True

    async def force_end_match(session_id: str, admin_id: str, audit) -> bool:
        task = admin_disconnect_tasks.get(session_id)
        if task is None:
            task = asyncio.create_task(complete_admin_disconnect(session_id, admin_id, audit))
            admin_disconnect_tasks[session_id] = task
            disconnect_tasks.add(task)

            def finished(done):
                admin_disconnect_tasks.pop(session_id, None)
                disconnect_finished(done)

            task.add_done_callback(finished)
        return await asyncio.shield(task)

    @sio.event
    async def disconnect(sid):
        admin_report_subscribers.pop(sid, None)
        if connected_sockets.pop(sid, None) is None:
            return
        logger.info(f'Client disconnected: {sid}')
        try:
            session = await sio.get_session(sid)
        except KeyError:
            return
        owner = session.get('owner')
        if owner is not None:
            await disconnect_owner(owner)

    async def revoke_socket_tokens(user_id: str, is_guest: bool, cutoff: float):
        # A pending authentication may have read the account before the write.
        pending = pending_authentications.get((user_id, is_guest), {})
        for attempt, previous_cutoff in pending.items():
            pending[attempt] = max(previous_cutoff, cutoff)

        owner = active_user_sockets.get(user_id)
        if owner is None or owner.is_guest != is_guest or owner.revoked or token_is_current(owner.issued_at, cutoff):
            return

        # Invalidate authority before the first await. Block reauthentication
        # on this SID while the normal generation-scoped disconnect runs.
        owner.revoked = True
        try:
            await sio.disconnect(owner.sid)
        except Exception as exc:
            logger.warning('Revoked socket transport disconnect failed (%s)', type(exc).__name__)
        finally:
            await disconnect_owner(owner)

    async def force_ban_disconnect(user_id: str, is_guest: bool, reason: str | None, expires_at: str | None):
        """Immediately disconnect a user's live socket when an admin bans them,
        instead of only blocking their next authenticate/join_queue call.
        Reuses revoke_socket_tokens so the normal disconnect_owner cleanup runs:
        any active match/game session ends and the partner is notified, same
        as any other disconnect."""
        owner = active_user_sockets.get(user_id)
        if owner is None or owner.is_guest != is_guest or owner.revoked:
            return
        try:
            await sio.emit('user_banned', {
                'reason': reason or 'Your account has been banned',
                'expires_at': expires_at,
            }, room=owner.sid)
        except Exception as exc:
            logger.warning('Ban notice emit failed (%s)', type(exc).__name__)
        await revoke_socket_tokens(user_id, is_guest, new_revocation_cutoff())

    # ============================================
    # AUTHENTICATION
    # ============================================
    
    @sio.event
    async def authenticate(sid, data):
        """Verify the token before claiming the controlling socket for the actor."""
        if sid not in connected_sockets:
            return
        attempt = next(generations)
        connected_sockets[sid] = attempt
        pending = None
        try:
            token = data.get('token') if isinstance(data, dict) else None
            if not token:
                await sio.emit('error', {'message': 'No token provided'}, room=sid)
                return

            payload = AuthService.decode_token(token) if isinstance(token, str) else None
            if not payload:
                await sio.emit('error', {'message': 'Invalid token'}, room=sid)
                return

            user_id = payload['user_id']
            is_guest = payload.get('is_guest', False)
            issued_at = token_issued_at(payload)
            account_key = (user_id, is_guest)
            pending = pending_authentications.setdefault(account_key, {})
            pending[attempt] = 0
            is_banned, ban_reason, ban_expires = await ban_service.check_ban_status(user_id, is_guest)
            if is_banned:
                await sio.emit('user_banned', {
                    'reason': ban_reason or 'Your account has been banned',
                    'expires_at': ban_expires
                }, room=sid)
                logger.warning(f'Banned user {user_id} attempted to authenticate')
                return

            collection = get_actor_collection(is_guest)
            user_data = await collection.find_one(get_actor_query(user_id, is_guest), {'_id': 0})
            if not user_data or not token_is_current(issued_at, user_data.get('token_valid_after')):
                await sio.emit('error', {'message': 'Invalid token'}, room=sid)
                return
            if not is_guest:
                is_premium, tier, _ = await premium_service.check_premium_status(user_id)
                user_data['premium_status'] = is_premium
                user_data['premium_tier'] = tier

            if connected_sockets.get(sid) != attempt:
                return
            previous = (await sio.get_session(sid)).get('owner')
            if connected_sockets.get(sid) != attempt or (previous is not None and previous.revoked):
                return
            if not token_is_current(issued_at, pending[attempt]):
                await sio.emit('error', {'message': 'Invalid token'}, room=sid)
                return
            if previous is not None and previous.user_id != user_id:
                previous_room = room_service.get_player_room_code(previous.user_id)
                await disconnect_owner(previous)
                if previous_room:
                    await sio.leave_room(sid, f'room_{previous_room}')

            async with sio.session(sid) as session:
                if connected_sockets.get(sid) != attempt or (previous is not None and previous.revoked):
                    return
                if not token_is_current(issued_at, pending[attempt]):
                    await sio.emit('error', {'message': 'Invalid token'}, room=sid)
                    return
                current = active_user_sockets.get(user_id)
                if current is not None and current.generation > attempt:
                    return
                if previous is not None and previous.user_id == user_id and current is not previous:
                    # A superseded tab may refresh its token, but cannot reclaim
                    # ownership on the same transport.
                    return

                owner = current if current is previous and is_current_owner(current) else SocketOwner(
                    sid, user_id, is_guest, attempt, issued_at
                )
                owner.issued_at = issued_at
                session.update(
                    owner=owner, user_id=user_id, is_guest=is_guest,
                    username=user_data.get('username', 'Player') if user_data else 'Player',
                    is_premium=user_data.get('premium_status', False) if user_data else False,
                )
                active_user_sockets[user_id] = owner
                matching_queue.update_socket_id(user_id, sid)
                stats_service.start_platform_session(user_id)

            room_code = room_service.get_player_room_code(user_id)
            if room_code and is_current_owner(owner):
                if current is not None and current.sid != sid:
                    await sio.leave_room(current.sid, f'room_{room_code}')
                if is_current_owner(owner):
                    await sio.enter_room(sid, f'room_{room_code}')

            if not is_current_owner(owner):
                return
            persisted_session_id = user_data.get(CURRENT_SESSION_FIELD) if user_data else None
            if (
                persisted_session_id is not None and not matching_queue.get_reservation_id(user_id)
                and not matching_queue.is_user_in_session(user_id)
            ):
                await set_current_session_id(user_id, is_guest, None, expected_session_id=persisted_session_id)

            if not is_current_owner(owner) or connected_sockets.get(sid) != attempt:
                return
            await sio.emit('authenticated', {
                'user_id': user_id,
                'username': user_data.get('username') if user_data else 'User',
                'is_guest': is_guest,
                'premium_status': user_data.get('premium_status', False) if user_data else False
            }, room=sid)
            logger.info(f'User {user_id} authenticated on socket {sid}')

        except Exception as exc:
            logger.error('Socket authentication failed (%s)', type(exc).__name__)
            await sio.emit('error', {'message': 'Authentication failed'}, room=sid)
        finally:
            if pending is not None:
                del pending[attempt]
                if not pending:
                    del pending_authentications[account_key]

    # ============================================
    # TIME TRACKING (Heartbeat)
    # ============================================
    
    @sio.event
    async def heartbeat(sid, data=None):
        """
        Process heartbeat from client for time tracking.
        Should be called every 30 seconds by the frontend.
        """
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                is_guest = session.get('is_guest', False)
                
                if not user_id:
                    return
            
            # Process heartbeat and update time
            seconds_added = await stats_service.process_heartbeat(user_id, is_guest)
            
            # Get updated stats
            stats = await stats_service.get_user_stats(user_id, is_guest)
            
            # Send back current stats
            if not is_current_owner(session.get('owner')):
                return
            await sio.emit('heartbeat_ack', {
                'success': True,
                'seconds_added': seconds_added,
                'total_time_spent': stats['total_time_spent']
            }, room=sid)
            
        except Exception as e:
            logger.error(f"Heartbeat error: {e}")
    
    # ============================================
    # MATCHING QUEUE
    # ============================================
    
    @sio.event
    async def join_queue(sid, data):
        """Add user to matching queue with ban, premium, and filter enforcement"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                is_guest = session.get('is_guest', False)
                
                if not user_id:
                    await sio.emit('error', {'message': 'Not authenticated'}, room=sid)
                    return
            
            # ENFORCE BAN - Double check ban status before allowing queue join
            is_banned, ban_reason, ban_expires = await ban_service.check_ban_status(user_id, is_guest)
            if not is_current_owner(session.get('owner')):
                return
            if is_banned:
                await sio.emit('user_banned', {
                    'reason': ban_reason or 'Your account has been banned',
                    'expires_at': ban_expires
                }, room=sid)
                logger.warning(f"Banned user {user_id} attempted to join queue")
                return
            
            existing = matching_queue.get_session(user_id)
            if existing:
                await announce_match(existing, recipient=user_id)
                return
            if matching_queue.get_reservation_id(user_id):
                return

            # Get user data
            if is_guest:
                guests = get_guests_collection()
                user_data = await guests.find_one({'guest_id': user_id}, {'_id': 0})
            else:
                users = get_users_collection()
                user_data = await users.find_one({'user_id': user_id}, {'_id': 0})
                
                # Check and enforce premium status (auto-expire if needed)
                if user_data:
                    is_premium, tier, expires = await premium_service.check_premium_status(user_id)
                    user_data['premium_status'] = is_premium
                    user_data['premium_tier'] = tier
            
            if not is_current_owner(session.get('owner')):
                return
            if not user_data:
                await sio.emit('error', {'message': 'User not found'}, room=sid)
                return

            if (
                user_data.get(CURRENT_SESSION_FIELD) is not None
                and not matching_queue.is_user_in_session(user_id)
                and not matching_queue.get_reservation_id(user_id)
            ):
                logger.warning(f"[JOIN_QUEUE] Clearing persisted stale session for {user_id}: {user_data.get(CURRENT_SESSION_FIELD)}")
                await set_current_session_id(user_id, is_guest, None, expected_session_id=user_data[CURRENT_SESSION_FIELD])
                user_data[CURRENT_SESSION_FIELD] = None
            
            # Prepare user data for queue
            user_data['socket_id'] = sid
            user_data['is_guest'] = is_guest
            user_data['premium_status'] = user_data.get('premium_status', False)
            
            # Update socket metadata only for the owner that began this join.
            async with sio.session(sid) as stored_session:
                if not is_current_owner(session.get('owner')):
                    return
                stored_session['username'] = user_data.get('username', 'Player')
                stored_session['is_premium'] = user_data.get('premium_status', False)
            
            # Get filters from request
            requested_gender = data.get('gender_filter', 'any')
            requested_country = data.get('country_filter', 'ANY')
            
            # ========== PREMIUM FILTER ENFORCEMENT ==========
            # Display premium and filter entitlement can come from different sources.
            # Share the authoritative filter decision only within this join.
            filter_entitlement = None
            if not is_guest:
                filter_entitlement, _ = await premium_guard.check_premium_status(user_id)
            
            # Validate gender filter
            gender_allowed, gender_msg, gender_filter = await premium_guard.validate_gender_filter(
                user_id, requested_gender, is_guest, filter_entitlement=filter_entitlement
            )
            
            # Validate country filter
            country_allowed, country_msg, country_filter = await premium_guard.validate_country_filter(
                user_id, requested_country, is_guest, filter_entitlement=filter_entitlement
            )
            
            # Notify user if filters were downgraded
            filter_warnings = []
            if not gender_allowed:
                filter_warnings.append(gender_msg)
            if not country_allowed:
                filter_warnings.append(country_msg)
            
            if filter_warnings:
                await sio.emit('premium_filter_blocked', {
                    'warnings': filter_warnings,
                    'applied_gender': gender_filter,
                    'applied_country': country_filter,
                    'requested_gender': requested_gender,
                    'requested_country': requested_country
                }, room=sid)
                logger.info(f"User {user_id} filter downgraded: {filter_warnings}")
            
            # Use the validated (potentially downgraded) filters
            effective_gender = gender_filter
            effective_country = country_filter
            
            # ========== END PREMIUM ENFORCEMENT ==========
            
            if not is_current_owner(session.get('owner')):
                return
            existing = matching_queue.get_session(user_id)
            if existing:
                await announce_match(existing, recipient=user_id)
                return
            if matching_queue.get_reservation_id(user_id):
                return
            match = matching_queue.add_to_queue(
                user_id, user_data, effective_gender, effective_country, observe=observe_realtime
            )

            if match:
                try:
                    committed = await commit_match(match, session['owner'])
                except asyncio.CancelledError:
                    await notify_unmatched_players(match)
                    raise
                if committed:
                    await announce_match(match)
                else:
                    await notify_unmatched_players(match)
                    if is_current_owner(session.get('owner')):
                        await sio.emit('error', {'message': 'Failed to join queue'}, room=sid)
            else:
                # Added to queue, waiting
                position = matching_queue.get_queue_position(user_id)
                stats = matching_queue.get_queue_stats()
                
                await sio.emit('queue_joined', {
                    'position': position,
                    'message': 'Searching for a match...',
                    'total_waiting': stats['total_waiting'],
                    'applied_filters': {
                        'gender': effective_gender,
                        'country': effective_country
                    }
                }, room=sid)
        
        except Exception as e:
            logger.error(f"Error joining queue: {e}")
            await sio.emit('error', {'message': 'Failed to join queue'}, room=sid)
    
    @sio.event
    async def leave_queue(sid):
        """Remove user from queue"""
        started = perf_counter() if observe_realtime is not None else None
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if user_id:
                    removed = matching_queue.cancel_reservation(user_id, sid)
                    if not removed:
                        removed = matching_queue.remove_from_queue(user_id, observe=observe_realtime)
                    await sio.emit('queue_left', {
                        'message': 'Left queue',
                        'was_in_queue': removed
                    }, room=sid)
                    if started is not None:
                        stage = "queue_cancel" if removed else "queue_cancel_already_left"
                        observe_realtime(stage, (perf_counter() - started) * 1000)
        except Exception as e:
            logger.error(f"Error leaving queue: {e}")
    
    @sio.event
    async def skip_match(sid):
        """
        Skip current match - CRITICAL: Must terminate BOTH users cleanly.
        
        REQUIREMENT:
        1. Terminate BOTH peer connections
        2. Clear BOTH user sessions
        3. Emit session_ended to BOTH users
        """
        started = perf_counter() if observe_realtime is not None else None
        owner = None
        original_session_id = None
        try:
            async with owned_session(sid) as session:
                owner = session.get('owner')
                user_id = session.get('user_id')
                is_guest = session.get('is_guest', False)
                if not user_id:
                    logger.warning(f"Skip match called with no user_id for sid {sid}")
                    await sio.emit('skip_failed', {'message': 'Not authenticated'}, room=sid)
                    return
            
            matching_queue.cancel_reservation(user_id, sid)
            logger.info(f"[SKIP] Skip match requested by user {user_id}")
            session_data = matching_queue.get_session(user_id)
            original_session_id = session_data['session_id'] if session_data else None
            
            # Get partner info BEFORE ending session
            partner_socket = matching_queue.get_partner_socket(user_id)
            partner_id = matching_queue.get_partner_id(user_id)
            partner_is_guest = False
            
            if partner_id:
                partner_session = matching_queue.get_session(partner_id)
                if partner_session:
                    if partner_session['user1']['user_id'] == partner_id:
                        partner_is_guest = partner_session['user1'].get('is_guest', False)
                    else:
                        partner_is_guest = partner_session['user2'].get('is_guest', False)
            
            # End the session (this cleans up BOTH users in matching_queue)
            result = matching_queue.end_session(
                user_id, reason='skipped', expected_session_id=original_session_id, expected_socket_id=sid,
            ) if session_data else None
            
            if result:
                close_session_games(result['session_id'])
                await sync_users_current_session(
                    get_session_participants(session_data), None, expected_session_id=result['session_id']
                )
                await restore_room_waiting_state_for_user(user_id)
                if partner_id:
                    await restore_room_waiting_state_for_user(partner_id)
                # End match sessions and update stats for BOTH users
                await stats_service.end_match_session(user_id, is_guest)
                if partner_id:
                    await stats_service.end_match_session(partner_id, partner_is_guest)
                
                # CRITICAL: Emit session_ended to BOTH users so they can:
                # 1. Close WebRTC connections
                # 2. Clear local state
                # 3. Return to queue
                
                # Notify the skipper
                await sio.emit('session_ended', {
                    'reason': 'skipped',
                    'success': True,
                    'can_rejoin': True
                }, room=sid)
                await sio.emit('match_ended', {'reason': 'skipped', 'success': True}, room=sid)
                
                # Notify partner - CRITICAL they also cleanup
                if partner_socket:
                    await sio.emit('session_ended', {
                        'reason': 'partner_skipped',
                        'success': True,
                        'can_rejoin': True
                    }, room=partner_socket)
                    await sio.emit('match_ended', {'reason': 'partner_skipped'}, room=partner_socket)
                
                    if started is not None:
                        observe_realtime("skip_partner_notification", (perf_counter() - started) * 1000)

                # Update session in DB (async, don't block)
                sessions = get_sessions_collection()
                await sessions.update_one(
                    {'session_id': result['session_id'], 'end_reason': {'$ne': 'admin_disconnect'}},
                    {'$set': {
                        'status': 'ended',
                        'end_time': datetime.now(timezone.utc).isoformat(),
                        'ended_by': user_id,
                        'end_reason': 'skipped',
                        'duration_seconds': result['duration_seconds'],
                        'message_count': result['message_count']
                    }}
                )
                
                if started is not None:
                    observe_realtime("skip_cleanup", (perf_counter() - started) * 1000)
                logger.info(f"[SKIP] Session ended for BOTH users: {user_id} and {partner_id}")
            else:
                matching_queue.remove_from_queue(user_id)
                
                await sio.emit('session_ended', {
                    'reason': 'no_session',
                    'success': True,
                    'can_rejoin': True
                }, room=sid)
                await sio.emit('match_ended', {'reason': 'no_session', 'success': True}, room=sid)
                if started is not None:
                    observe_realtime("skip_no_session", (perf_counter() - started) * 1000)
        
        except Exception as e:
            logger.error(f"[SKIP] Error skipping match: {e}")
            if not is_current_owner(owner):
                return
            current = matching_queue.get_session(owner.user_id)
            if (
                (current and current['session_id'] != original_session_id)
                or matching_queue.get_reservation_id(owner.user_id) or matching_queue.is_user_in_queue(owner.user_id)
            ):
                return
            await sio.emit('skip_failed', {'message': 'Skip failed, please try again'}, room=sid)


    @sio.event
    async def end_current_game(sid):
        """End ONLY the active game, keep the match session alive."""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    await sio.emit('error', {'message': 'Not authenticated'}, room=sid)
                    return

            session_data = matching_queue.get_session(user_id)
            if not session_data:
                await sio.emit('game_closed', {'reason': 'no_session'}, room=sid)
                return

            session_id = session_data['session_id']
            partner_socket = matching_queue.get_partner_socket(user_id)

            from services.uno_service import uno_service
            from services.draw_game_service import draw_game_service

            try:
                uno_service.end_game(session_id)
            except Exception:
                pass
            try:
                feud_service.end_game(session_id)
            except Exception:
                pass
            try:
                draw_game_service.end_game(session_id)
            except Exception:
                pass

            # Notify both players the game ended — match stays alive
            await sio.emit('game_closed', {'reason': 'ended_by_user', 'success': True}, room=sid)
            if partner_socket:
                await sio.emit('game_closed', {'reason': 'partner_ended_game', 'success': True}, room=partner_socket)

            logger.info(f"Game ended (match kept alive) by {user_id} in session {session_id}")

        except Exception as e:
            logger.error(f"Error in end_current_game: {e}")
            await sio.emit('error', {'message': 'Failed to end game'}, room=sid)

    @sio.event
    async def end_game_session(sid):
        """End the active match for both users from within a game."""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                is_guest = session.get('is_guest', False)
                if not user_id:
                    await sio.emit('error', {'message': 'Not authenticated'}, room=sid)
                    return

            session_data = matching_queue.get_session(user_id)
            if not session_data:
                await sio.emit('session_ended', {
                    'reason': 'game_ended_no_session',
                    'success': True,
                    'can_rejoin': False
                }, room=sid)
                if not is_current_owner(session.get('owner')):
                    return
                return

            session_id = session_data['session_id']
            partner_socket = matching_queue.get_partner_socket(user_id)
            partner_id = matching_queue.get_partner_id(user_id)
            partner_is_guest = False
            if partner_id == session_data['user1']['user_id']:
                partner_is_guest = session_data['user1'].get('is_guest', False)
            elif partner_id == session_data['user2']['user_id']:
                partner_is_guest = session_data['user2'].get('is_guest', False)

            from services.uno_service import uno_service
            from services.draw_game_service import draw_game_service

            try:
                uno_service.end_game(session_id)
            except Exception:
                pass

            try:
                feud_service.end_game(session_id)
            except Exception:
                pass

            try:
                draw_game_service.end_game(session_id)
            except Exception:
                pass

            result = matching_queue.end_session(user_id, reason='game_ended')
            if not result:
                await sio.emit('session_ended', {
                    'reason': 'game_ended_no_session',
                    'success': True,
                    'can_rejoin': False
                }, room=sid)
                return

            await sync_users_current_session(
                get_session_participants(session_data), None, expected_session_id=result['session_id']
            )
            await restore_room_waiting_state_for_user(user_id)
            if partner_id:
                await restore_room_waiting_state_for_user(partner_id)
            await stats_service.end_match_session(user_id, is_guest)
            if partner_id:
                await stats_service.end_match_session(partner_id, partner_is_guest)

            await sio.emit('session_ended', {
                'reason': 'game_ended_by_user',
                'success': True,
                'can_rejoin': False
            }, room=sid)
            await sio.emit('match_ended', {'reason': 'game_ended', 'success': True}, room=sid)

            if partner_socket:
                await sio.emit('session_ended', {
                    'reason': 'partner_ended_game',
                    'success': True,
                    'can_rejoin': False
                }, room=partner_socket)
                await sio.emit('match_ended', {'reason': 'partner_ended_game', 'success': True}, room=partner_socket)

            sessions = get_sessions_collection()
            await sessions.update_one(
                {'session_id': result['session_id'], 'end_reason': {'$ne': 'admin_disconnect'}},
                {'$set': {
                    'status': 'ended',
                    'end_time': datetime.now(timezone.utc).isoformat(),
                    'ended_by': user_id,
                    'end_reason': 'game_ended',
                    'duration_seconds': result['duration_seconds'],
                    'message_count': result['message_count']
                }}
            )

        except Exception as e:
            logger.error(f"[END_GAME_SESSION] Error ending match from game: {e}")
            await sio.emit('error', {'message': 'Failed to end the game session'}, room=sid)
    
    @sio.event
    async def block_user(sid, data):
        """Block a user and end session"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            blocked_id = data.get('blocked_id')
            if not blocked_id:
                return

            session_data = matching_queue.get_session(user_id)
            session_id = (
                session_data['session_id']
                if session_data and matching_queue.get_partner_id(user_id) == blocked_id
                else None
            )
            
            # Store block in DB
            blocked_users = get_blocked_users_collection()
            await blocked_users.insert_one({
                'blocker_id': user_id,
                'blocked_id': blocked_id,
                'created_at': datetime.now(timezone.utc).isoformat(),
                'reason': data.get('reason', 'User blocked')
            })
            
            if not is_current_owner(session.get('owner')):
                return
            # End session
            result = None
            if session_id and is_current_match(session.get('owner'), session_id):
                partner_socket = matching_queue.get_partner_socket(user_id)
                result = matching_queue.end_session(
                    user_id, reason='blocked', expected_session_id=session_id, expected_socket_id=sid,
                )
            
            if result:
                close_session_games(result['session_id'])
                await sync_users_current_session(
                    get_session_participants(session_data), None, expected_session_id=result['session_id']
                )
                await sio.emit('session_ended', {'reason': 'blocked', 'success': True}, room=sid)
                await sio.emit('match_ended', {'reason': 'blocked'}, room=sid)
                if partner_socket:
                    await sio.emit('session_ended', {'reason': 'partner_blocked', 'success': True}, room=partner_socket)
                    await sio.emit('match_ended', {'reason': 'partner_left'}, room=partner_socket)
                
                # Update session in DB
                sessions = get_sessions_collection()
                await sessions.update_one(
                    {'session_id': result['session_id'], 'end_reason': {'$ne': 'admin_disconnect'}},
                    {'$set': {
                        'status': 'ended',
                        'end_time': datetime.now(timezone.utc).isoformat(),
                        'ended_by': user_id,
                        'end_reason': 'blocked',
                        'duration_seconds': result['duration_seconds'],
                        'message_count': result['message_count']
                    }}
                )
            
            await sio.emit('user_blocked', {'blocked_id': blocked_id}, room=sid)
            logger.info(f"User {user_id} blocked {blocked_id}")
        
        except Exception as e:
            logger.error(f"Error blocking user: {e}")
    
    # ============================================
    # CHAT MESSAGING - Room-based, persistent, real-time
    # ============================================
    
    @sio.event
    async def send_message(sid, data):
        """
        Send message to partner with content moderation.
        
        FLOW:
        1. Validate sender and session
        2. Apply moderation
        3. Store in MongoDB FIRST
        4. Emit confirmed message to BOTH users in room
        5. Return message_confirmed event with final message data
        """
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    await sio.emit('message_failed', {
                        'temp_id': data.get('temp_id'),
                        'error': 'Not authenticated'
                    }, room=sid)
                    return
            
            raw_content = data.get('content')
            temp_id = data.get('temp_id')  # Client-side temporary ID for optimistic UI
            
            context = await get_realtime_context(user_id, data.get('context_type'))
            if not context:
                await sio.emit('message_failed', {
                    'temp_id': temp_id,
                    'error': 'No active room or match'
                }, room=sid)
                return
            
            room_id = context['session_id']
            partner_data = get_partner_from_context(context, user_id)
            
            if data.get('session_id') and data['session_id'] != room_id:
                await sio.emit('message_failed', {
                    'temp_id': temp_id, 'error': 'This conversation has ended.', 'retryable': False
                }, room=sid)
                return

            try:
                content = MessageCreate(
                    content=raw_content.strip() if isinstance(raw_content, str) else '',
                    session_id=room_id,
                ).content
            except ValueError:
                await sio.emit('message_failed', {
                    'temp_id': temp_id,
                    'error': 'Enter a message of up to 1,000 characters.',
                    'retryable': False,
                }, room=sid)
                return

            moderation_result = await content_moderator.moderate(content, user_id, use_ai=True)
            if not is_current_context(session.get('owner'), context):
                return
            if moderation_result.violation:
                # Confirmed violation: not delivered. Warnings for the first two offenses in
                # 24 hours, then a timed suspension with admin notice on the third.
                owner = session.get('owner')
                is_guest = bool(owner.is_guest) if owner else False
                action, expiry, warnings_issued = await handle_text_violation(
                    user_id, is_guest, moderation_result.violation
                )
                if action == ACTION_WARNING:
                    remaining = TEXT_WARNING_LIMIT - warnings_issued
                    await sio.emit('message_failed', {
                        'temp_id': temp_id,
                        'error': (
                            f'Warning {warnings_issued} of {TEXT_WARNING_LIMIT}: your message broke '
                            'the community guidelines and was not sent. '
                            f'{remaining} more warning(s) before your account is suspended.'
                        ),
                        'reason': 'violation_warning',
                        'retryable': False,
                    }, room=sid)
                    return
                await sio.emit('user_banned', {
                    'reason': (
                        'Your account is suspended for '
                        f'{VIOLATION_SUSPENSION_MINUTES} minutes after repeated community guideline violations.'
                    ),
                    'expires_at': expiry,
                }, room=sid)
                logger.warning('Automatic suspension applied to %s (%s)', user_id, moderation_result.violation)
                await sio.disconnect(sid)
                return
            if moderation_result.action in ('block', 'retry'):
                retry = moderation_result.action == 'retry'
                limited = moderation_result.reason == 'rate_limit'
                error = 'Message blocked by community guidelines.'
                if retry:
                    error = 'Message not sent. Safety check unavailable. Please retry.'
                elif limited:
                    error = 'Too many messages. Please wait before retrying.'
                await sio.emit('message_failed', {
                    'temp_id': temp_id, 'error': error, 'reason': moderation_result.reason,
                    'retryable': retry or limited,
                }, room=sid)
                return
            if moderation_result.action == 'warn':
                content = moderation_result.filtered_text or content
                await sio.emit('message_warning', {
                    'reason': moderation_result.reason,
                    'message': 'Your message was filtered.' if moderation_result.filtered_text
                               else 'Please be mindful of our community guidelines.'
                }, room=sid)

            # Get sender info
            if context['user1'] and context['user1']['user_id'] == user_id:
                sender = context['user1']
            else:
                sender = context.get('user2') or context['user1']
            receiver_id = partner_data['user_id'] if partner_data else None
            
            # Create message with server-generated ID
            message_id = str(uuid.uuid4())
            timestamp = datetime.now(timezone.utc).isoformat()
            
            # Build the confirmed message object
            confirmed_message = {
                'message_id': message_id,
                'temp_id': temp_id,  # Include temp_id for client reconciliation
                'room_id': room_id,
                'session_id': room_id,
                'sender_id': user_id,
                'sender_username': sender.get('username', 'User'),
                'receiver_id': receiver_id,
                'content': content,
                'timestamp': timestamp,
                'premium': sender.get('premium', False),
                'moderated': moderation_result.is_flagged,
                'status': 'delivered'
            }
            
            if not is_current_context(session.get('owner'), context):
                return
            # Store in MongoDB FIRST (before emitting)
            messages_collection = get_messages_collection()
            try:
                await messages_collection.insert_one({
                    'message_id': message_id,
                    'session_id': room_id,
                    'sender_id': user_id,
                    'sender_username': sender.get('username', 'User'),
                    'receiver_id': receiver_id,
                    'content': content,
                    'timestamp': timestamp,
                    'moderated': moderation_result.is_flagged,
                    'moderation_data': moderation_result.to_dict() if moderation_result.is_flagged else None,
                    'status': 'delivered'
                })
            except Exception as db_error:
                logger.error(f"Failed to store message in DB: {db_error}")
                await sio.emit('message_failed', {
                    'temp_id': temp_id,
                    'error': 'Failed to save message'
                }, room=sid)
                return
            
            if not is_current_context(session.get('owner'), context):
                return
            if context['context_type'] == 'match':
                matching_queue.record_message(user_id, expected_session_id=room_id)
            
            # Get partner socket
            partner_socket = partner_data.get('socket_id') if partner_data else None
            
            # Emit to SENDER - message confirmed
            await sio.emit('message_confirmed', confirmed_message, room=sid)
            
            # Emit to RECEIVER - new message
            if partner_socket:
                await sio.emit('receive_message', confirmed_message, room=partner_socket)
            
            logger.debug(f"Message {message_id} sent in room {room_id}: {user_id} -> {receiver_id}")
            
        except Exception as e:
            logger.error(f"Error sending message: {e}")
            await sio.emit('message_failed', {
                'temp_id': data.get('temp_id') if data else None,
                'error': 'Server error'
            }, room=sid)
    
    @sio.event
    async def camera_frame(sid, data):
        """Verify a frame of the partner's camera that the client flagged.

        The offender is taken from the server-side match context, never from the
        payload. Frames are checked, then discarded. They are not stored or logged.
        """
        data = data if isinstance(data, dict) else {}
        async with owned_session(sid) as session:
            user_id = session.get('user_id')
            owner = session.get('owner')
            if not user_id:
                return
            context = await get_realtime_context(user_id, data.get('context_type'))
            if not context or data.get('session_id') != context['session_id']:
                return  # stale or foreign frame
            partner = get_partner_from_context(context, user_id)
            if not partner or not partner.get('user_id'):
                return
            now = monotonic()
            last = camera_frame_last_sent.get(user_id)
            if last is not None and now - last < CAMERA_FRAME_MIN_INTERVAL:
                return
            if len(camera_frame_last_sent) >= CAMERA_FRAME_TRACKING_LIMIT:
                camera_frame_last_sent.clear()
            camera_frame_last_sent[user_id] = now

        partner_id = partner['user_id']
        status, category = await camera_verifier.verify(data.get('frame'))
        if not is_current_context(owner, context):
            return
        await sio.emit('camera_check', {'status': status}, room=sid)
        if status != STATUS_CONFIRMED:
            return

        _, partner_is_guest = await ban_service.find_target(partner_id)
        action, expiry, warnings_issued = await handle_camera_violation(partner_id, partner_is_guest, category)
        partner_socket = partner.get('socket_id')
        if not partner_socket:
            return
        if action == CAMERA_WARNING:
            remaining = TEXT_WARNING_LIMIT - warnings_issued
            await sio.emit('message_warning', {
                'reason': 'camera',
                'message': (
                    f'Warning {warnings_issued} of {TEXT_WARNING_LIMIT}: your camera showed content '
                    f'that is not allowed. {remaining} more warning(s) before your account is '
                    f'suspended for {VIOLATION_SUSPENSION_MINUTES} minutes.'
                ),
            }, room=partner_socket)
        elif action == CAMERA_SUSPENDED:
            await sio.emit('user_banned', {
                'reason': (
                    f'Your account is suspended for {VIOLATION_SUSPENSION_MINUTES} minutes '
                    'after repeated camera violations.'
                ),
                'expires_at': expiry,
            }, room=partner_socket)
            await sio.disconnect(partner_socket)

    @sio.event
    async def fetch_chat_history(sid, data):
        """
        Fetch chat history for current session (reconnection support).
        Called when user reconnects or refreshes while in active match.
        """
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    await sio.emit('error', {'message': 'Not authenticated'}, room=sid)
                    return
            
            context = await get_realtime_context(user_id, data.get('context_type'))
            if not is_current_owner(session.get('owner')):
                return
            if not context:
                await sio.emit('chat_history', {'messages': [], 'session_id': None}, room=sid)
                return
            
            room_id = context['session_id']
            
            # Fetch messages from MongoDB
            messages_collection = get_messages_collection()
            cursor = messages_collection.find(
                {'session_id': room_id},
                {'_id': 0}  # Exclude MongoDB _id
            ).sort('timestamp', 1)  # Oldest first
            
            messages = await cursor.to_list(length=500)  # Max 500 messages
            if not is_current_context(session.get('owner'), context):
                return
            
            await sio.emit('chat_history', {
                'session_id': room_id,
                'messages': messages
            }, room=sid)
            
            logger.info(f"Sent {len(messages)} messages for session {room_id} to user {user_id}")
            
        except Exception as e:
            logger.error(f"Error fetching chat history: {e}")
            await sio.emit('chat_history', {'messages': [], 'error': str(e)}, room=sid)
    
    @sio.event
    async def rejoin_session(sid, data):
        """
        Rejoin an active session after reconnection.
        Restores chat history after authentication has transferred ownership.
        """
        started = perf_counter() if observe_realtime is not None else None
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    await sio.emit('error', {'message': 'Not authenticated'}, room=sid)
                    return
            
            context = await get_realtime_context(user_id, data.get('context_type'))
            if not is_current_owner(session.get('owner')):
                return
            if not context:
                await sio.emit('session_not_found', {'message': 'No active session or room'}, room=sid)
                if started is not None:
                    observe_realtime("rejoin_not_found", (perf_counter() - started) * 1000)
                return

            room_id = context['session_id']
            partner_data = get_partner_from_context(context, user_id) or {}
            
            # Fetch chat history
            messages_collection = get_messages_collection()
            cursor = messages_collection.find(
                {'session_id': room_id},
                {'_id': 0}
            ).sort('timestamp', 1)
            messages = await cursor.to_list(length=500)
            
            owner = session.get('owner')
            if not is_current_owner(owner):
                return
            if not is_current_context(owner, context):
                await sio.emit('session_not_found', {'message': 'No active session or room'}, room=sid)
                return

            active_game = await get_active_game_state(room_id) if context['context_type'] == 'match' else None
            if not is_current_context(owner, context):
                return
            # Send session restored event with all data
            await sio.emit('session_restored', {
                'session_id': room_id,
                'partner': build_partner_payload(partner_data),
                'messages': messages,
                'created_at': context.get('created_at'),
                'active_game': active_game,
                'context_type': context['context_type'],
                'room_code': context.get('room_code')
            }, room=sid)

            await restore_draw_canvas(owner, context)
            
            # Notify the partner only while this restore still owns the context.
            partner_socket = partner_data.get('socket_id')
            if partner_socket and is_current_context(owner, context):
                await sio.emit('partner_reconnected', {
                    'user_id': user_id
                }, room=partner_socket)
            
            if started is not None:
                observe_realtime("rejoin_restored", (perf_counter() - started) * 1000)
            logger.info(f"User {user_id} rejoined session {room_id}")
            
        except Exception as e:
            logger.error(f"Error rejoining session: {e}")
            await sio.emit('error', {'message': 'Failed to rejoin session'}, room=sid)
    
    @sio.event
    async def typing_start(sid, data=None):
        """Notify partner that user is typing"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            context = await get_realtime_context(user_id, (data or {}).get('context_type'))
            if not is_current_context(session.get('owner'), context):
                return
            partner = get_partner_from_context(context, user_id)
            partner_socket = partner.get('socket_id') if partner else None
            if partner_socket:
                await sio.emit('partner_typing', room=partner_socket)
        except Exception as e:
            logger.error(f"Error in typing_start: {e}")
    
    @sio.event
    async def typing_stop(sid, data=None):
        """Notify partner that user stopped typing"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            context = await get_realtime_context(user_id, (data or {}).get('context_type'))
            if not is_current_context(session.get('owner'), context):
                return
            partner = get_partner_from_context(context, user_id)
            partner_socket = partner.get('socket_id') if partner else None
            if partner_socket:
                await sio.emit('partner_stopped_typing', room=partner_socket)
        except Exception as e:
            logger.error(f"Error in typing_stop: {e}")
    
    # ============================================
    # RACCOON FEUD GAME HANDLERS
    # ============================================
    
    @sio.event
    async def start_feud_game(sid):
        """Start a Raccoon Feud game between matched users - PREMIUM ONLY"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                is_guest = session.get('is_guest', False)
                if not user_id:
                    return
            
            # ========== PREMIUM GAME ENFORCEMENT ==========
            allowed, message = await premium_guard.validate_game_access(user_id, 'Raccoon Feud', is_guest)
            if not is_current_owner(session.get('owner')):
                return
            if not allowed:
                await sio.emit('premium_required', {
                    'feature': 'mini_games',
                    'game': 'Raccoon Feud',
                    'message': message
                }, room=sid)
                logger.info(f"Non-premium user {user_id} blocked from starting Feud game")
                return
            # ========== END PREMIUM ENFORCEMENT ==========
            
            session_data = matching_queue.get_session(user_id)
            if not session_data:
                logger.warning(f"No session found for user {user_id} trying to start Feud game")
                await sio.emit('feud_error', {'message': 'No active match session. Please reconnect.'}, room=sid)
                return
            
            session_id = session_data['session_id']
            player1_id = session_data['user1']['user_id']
            player2_id = session_data['user2']['user_id']
            player1_username = session_data['user1'].get('username', 'Player 1')
            player2_username = session_data['user2'].get('username', 'Player 2')
            player1_is_guest = session_data['user1'].get('is_guest', False)
            player2_is_guest = session_data['user2'].get('is_guest', False)
            
            if uno_service.has_active_game(session_id):
                await sio.emit('feud_error', {'message': 'UNO is already active'}, room=sid)
                return

            with track_competing_start(session_id):
                # Increment games_played for both players
                await stats_service.increment_games_played(player1_id, player1_is_guest)
                await stats_service.increment_games_played(player2_id, player2_is_guest)

                if not is_current_match(session.get('owner'), session_id):
                    return
                # Mark game as active
                matching_queue.set_game_active(user_id, 'feud')

                # Create game with usernames
                game = feud_service.create_game(
                    session_id,
                    player1_id,
                    player2_id,
                    player1_username,
                    player2_username
                )

            # Notify both players
            player1_socket = session_data['user1']['socket_id']
            player2_socket = session_data['user2']['socket_id']
            
            await sio.emit('feud_game_started', {
                'game_state': game,
                'your_id': player1_id
            }, room=player1_socket)
            
            await sio.emit('feud_game_started', {
                'game_state': game,
                'your_id': player2_id
            }, room=player2_socket)
            
            logger.info(f"Feud game started for session {session_id}: {player1_username} vs {player2_username}")
        
        except Exception as e:
            logger.error(f"Error starting Feud game: {e}")
            await sio.emit('feud_error', {'message': 'Failed to start game'}, room=sid)
    
    @sio.event
    async def feud_guess(sid, data):
        """Submit a guess in Raccoon Feud"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    logger.warning("Feud guess: No user_id in session")
                    return
            
            session_data = await get_realtime_context(user_id)
            if not is_current_context(session.get('owner'), session_data):
                logger.warning(f"Feud guess: No active session for user {user_id}")
                return
            
            session_id = session_data['session_id']
            guess = data.get('guess', '').strip()
            
            if not guess:
                await sio.emit('feud_error', {'message': 'Empty guess'}, room=sid)
                return
            
            logger.info(f"Feud guess: User {user_id} guessed '{guess}' in session {session_id}")
            
            result = feud_service.submit_guess(session_id, user_id, guess)
            
            if 'error' in result:
                logger.warning(f"Feud guess error: {result['error']}")
                await sio.emit('feud_error', {'message': result['error']}, room=sid)
                return
            
            # Notify both players of the result
            player1_socket = session_data['user1']['socket_id']
            player2_socket = session_data['user2']['socket_id']
            
            logger.info(f"Feud guess result: correct={result.get('correct')}, points={result.get('points', 0)}, emitting to both players")
            
            await sio.emit('feud_guess_result', result, room=player1_socket)
            await sio.emit('feud_guess_result', result, room=player2_socket)
            
            # Check if round ended (all answers claimed)
            if result.get('round_ended'):
                # End the round
                if not is_current_context(session.get('owner'), session_data):
                    return
                round_result = feud_service._end_round(
                    feud_service.active_games.get(session_id), 
                    reason='all_claimed'
                )
                await sio.emit('feud_round_ended', round_result, room=player1_socket)
                await sio.emit('feud_round_ended', round_result, room=player2_socket)
                
                if round_result.get('game_over'):
                    await feud_service.save_to_db(session_id)
                    await _emit_feud_game_ended(sio, session_data, round_result)
                    logger.info(f"Feud game ended: {round_result.get('winner_username')} wins!")
            
            # Check if game ended via submit_guess (status change)
            elif result['game_state']['status'] == 'finished':
                # Save result to DB
                await feud_service.save_to_db(session_id)
                
                # Track games won for the winner
                winner_id = result['game_state']['winner_id']
                if winner_id:
                    # Determine if winner is guest
                    winner_is_guest = False
                    if winner_id == session_data['user1']['user_id']:
                        winner_is_guest = session_data['user1'].get('is_guest', False)
                    else:
                        winner_is_guest = session_data['user2'].get('is_guest', False)
                    await stats_service.increment_games_won(winner_id, winner_is_guest)
                
                # Send game ended event
                await sio.emit('feud_game_ended', {
                    'winner_id': result['game_state']['winner_id'],
                    'winner_username': result['game_state']['winner_username'],
                    'player1_score': result['game_state']['player1_score'],
                    'player2_score': result['game_state']['player2_score'],
                    'game_state': result['game_state']
                }, room=player1_socket)
                
                await sio.emit('feud_game_ended', {
                    'winner_id': result['game_state']['winner_id'],
                    'winner_username': result['game_state']['winner_username'],
                    'player1_score': result['game_state']['player1_score'],
                    'player2_score': result['game_state']['player2_score'],
                    'game_state': result['game_state']
                }, room=player2_socket)
                
                logger.info(f"Feud game ended: {result['game_state']['winner_username']} wins!")
        
        except Exception as e:
            logger.error(f"Error in Feud guess: {e}")
            await sio.emit('error', {'message': 'Failed to process guess'}, room=sid)
    
    @sio.event
    async def end_feud_game(sid):
        """End Feud game early"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            session_data = await get_realtime_context(user_id)
            if not is_current_context(session.get('owner'), session_data):
                return
            
            session_id = session_data['session_id']
            result = feud_service.end_game(session_id)
            
            if result:
                player1_socket = session_data['user1']['socket_id']
                player2_socket = session_data['user2']['socket_id']
                
                await sio.emit('feud_game_ended', {
                    'reason': 'ended_early',
                    'game_state': result
                }, room=player1_socket)
                
                await sio.emit('feud_game_ended', {
                    'reason': 'ended_early', 
                    'game_state': result
                }, room=player2_socket)
        
        except Exception as e:
            logger.error(f"Error ending Feud game: {e}")
    
    @sio.event
    async def feud_skip_round(sid):
        """Skip the current round in Speed Feud"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            session_data = await get_realtime_context(user_id)
            if not is_current_context(session.get('owner'), session_data):
                return
            
            session_id = session_data['session_id']
            result = feud_service.skip_round(session_id)
            
            if 'error' in result:
                await sio.emit('feud_error', {'message': result['error']}, room=sid)
                return
            
            # Notify both players
            player1_socket = session_data['user1']['socket_id']
            player2_socket = session_data['user2']['socket_id']
            
            await sio.emit('feud_round_ended', result, room=player1_socket)
            await sio.emit('feud_round_ended', result, room=player2_socket)
            
            # Check if game ended
            if result.get('game_over'):
                await feud_service.save_to_db(session_id)
                await _emit_feud_game_ended(sio, session_data, result)
            
            logger.info(f"Feud round skipped in session {session_id}")
        
        except Exception as e:
            logger.error(f"Error in feud_skip_round: {e}")
    
    @sio.event
    async def feud_time_up(sid):
        """Handle round timeout in Speed Feud"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            session_data = await get_realtime_context(user_id)
            if not is_current_context(session.get('owner'), session_data):
                return
            
            session_id = session_data['session_id']
            result = feud_service.time_up(session_id)
            
            if 'error' in result:
                return  # Round already ended
            
            # Notify both players
            player1_socket = session_data['user1']['socket_id']
            player2_socket = session_data['user2']['socket_id']
            
            await sio.emit('feud_round_ended', result, room=player1_socket)
            await sio.emit('feud_round_ended', result, room=player2_socket)
            
            # Check if game ended
            if result.get('game_over'):
                await feud_service.save_to_db(session_id)
                await _emit_feud_game_ended(sio, session_data, result)
            
            logger.info(f"Feud round timed out in session {session_id}")
        
        except Exception as e:
            logger.error(f"Error in feud_time_up: {e}")
    
    @sio.event
    async def feud_next_round(sid):
        """Start next round in Speed Feud"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            session_data = await get_realtime_context(user_id)
            if not is_current_context(session.get('owner'), session_data):
                return
            
            session_id = session_data['session_id']
            result = feud_service.next_round(session_id)
            
            if 'error' in result:
                await sio.emit('feud_error', {'message': result['error']}, room=sid)
                return
            
            # Notify both players
            player1_socket = session_data['user1']['socket_id']
            player2_socket = session_data['user2']['socket_id']
            
            await sio.emit('feud_round_started', {
                'round': result['round'],
                'game_state': result['game_state']
            }, room=player1_socket)
            
            await sio.emit('feud_round_started', {
                'round': result['round'],
                'game_state': result['game_state']
            }, room=player2_socket)
            
            logger.info(f"Feud round {result['round']} started in session {session_id}")
        
        except Exception as e:
            logger.error(f"Error in feud_next_round: {e}")
    
    async def _emit_feud_game_ended(sio, session_data, result):
        """Helper to emit feud game ended event"""
        player1_socket = session_data['user1']['socket_id']
        player2_socket = session_data['user2']['socket_id']
        
        # Track games won for the winner
        winner_id = result.get('winner_id')
        if winner_id and winner_id != 'tie':
            winner_is_guest = False
            if winner_id == session_data['user1']['user_id']:
                winner_is_guest = session_data['user1'].get('is_guest', False)
            else:
                winner_is_guest = session_data['user2'].get('is_guest', False)
            await stats_service.increment_games_won(winner_id, winner_is_guest)
        
        game_end_data = {
            'winner_id': result.get('winner_id'),
            'winner_username': result.get('winner_username'),
            'player1_score': result.get('player1_score', 0),
            'player2_score': result.get('player2_score', 0),
            'game_state': result.get('game_state')
        }
        
        await sio.emit('feud_game_ended', game_end_data, room=player1_socket)
        await sio.emit('feud_game_ended', game_end_data, room=player2_socket)
    
    # ============================================
    # WEBRTC SIGNALING HANDLERS
    # ============================================
    
    @sio.event
    async def webrtc_offer(sid, data):
        """Handle WebRTC offer"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            context = await get_realtime_context(user_id, data.get('context_type'))
            if not is_current_context(session.get('owner'), context):
                return
            partner = get_partner_from_context(context, user_id)
            if not partner or not partner.get('socket_id'):
                return
            
            partner_socket = partner.get('socket_id')
            if partner_socket:
                await sio.emit('webrtc_offer', {
                    'offer': data.get('offer'),
                    'from_user': user_id
                }, room=partner_socket)
                logger.debug(f"WebRTC offer forwarded from {user_id}")
        
        except Exception as e:
            logger.error(f"Error in webrtc_offer: {e}")
    
    @sio.event
    async def webrtc_answer(sid, data):
        """Handle WebRTC answer"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            context = await get_realtime_context(user_id, data.get('context_type'))
            if not is_current_context(session.get('owner'), context):
                return
            partner = get_partner_from_context(context, user_id)
            if not partner or not partner.get('socket_id'):
                return
            
            partner_socket = partner.get('socket_id')
            if partner_socket:
                await sio.emit('webrtc_answer', {
                    'answer': data.get('answer'),
                    'from_user': user_id
                }, room=partner_socket)
                logger.debug(f"WebRTC answer forwarded from {user_id}")
        
        except Exception as e:
            logger.error(f"Error in webrtc_answer: {e}")
    
    @sio.event
    async def webrtc_ice_candidate(sid, data):
        """Handle WebRTC ICE candidate"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            context = await get_realtime_context(user_id, data.get('context_type'))
            if not is_current_context(session.get('owner'), context):
                return
            partner = get_partner_from_context(context, user_id)
            if not partner or not partner.get('socket_id'):
                return
            
            partner_socket = partner.get('socket_id')
            if partner_socket:
                await sio.emit('webrtc_ice_candidate', {
                    'candidate': data.get('candidate'),
                    'from_user': user_id
                }, room=partner_socket)
        
        except Exception as e:
            logger.error(f"Error in webrtc_ice_candidate: {e}")
    
    @sio.event
    async def webrtc_end_call(sid, data):
        """Handle WebRTC call end"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            context = await get_realtime_context(user_id)
            if not is_current_context(session.get('owner'), context):
                return
            partner = get_partner_from_context(context, user_id)
            partner_socket = partner.get('socket_id') if partner else None
            if partner_socket:
                await sio.emit('webrtc_end_call', {
                    'from_user': user_id
                }, room=partner_socket)
                logger.info(f"WebRTC call ended by {user_id}")
        
        except Exception as e:
            logger.error(f"Error in webrtc_end_call: {e}")

    # ============================================
    # UNO GAME HANDLERS
    # ============================================
    
    from services.uno_service import uno_service
    
    async def announce_uno_start(session_id, claim, players, *, context_is_current, room_code=None):
        for player in players:
            recipient = active_user_sockets.get(player['user_id'])
            if not uno_service.is_current_start(session_id, claim) or not context_is_current():
                return
            if not is_current_owner(recipient):
                continue
            if room_code is None and not is_current_match(recipient, session_id):
                continue
            if room_code is not None and not is_current_room(recipient, room_code):
                continue
            if claim.announced_to.get(recipient.user_id) == recipient.sid:
                continue

            state = uno_service.get_player_state(session_id, recipient.user_id)
            if state is None:
                continue
            claim.announced_to[recipient.user_id] = recipient.sid
            payload = {'game_state': state, 'started_by': claim.started_by}
            if room_code is not None:
                payload.update(room_code=room_code, context_type='room')
            try:
                await sio.emit('uno_game_started', payload, room=recipient.sid)
            except Exception as exc:
                # Delivery may have partially succeeded. Do not duplicate it
                # on this SID. A replacement SID can request the same game.
                logger.warning('UNO start delivery failed game_id=%s (%s)', claim.game_id, type(exc).__name__)

    async def record_uno_start(claim, players):
        results = await asyncio.gather(*(
            stats_service.increment_games_played(player['user_id'], player.get('is_guest', False))
            for player in players
        ), return_exceptions=True)
        if any(result is not True for result in results):
            logger.warning('UNO start statistics incomplete game_id=%s', claim.game_id)

    def other_game_is_active(session_id):
        return any(
            game and game['status'] == 'active'
            for game in (feud_service.get_game(session_id), draw_game_service.get_game(session_id))
        )

    @sio.event
    async def start_uno_game(sid):
        """Authorize and claim UNO for the match in which this request arrived."""
        owner = None
        session_id = None
        try:
            async with owned_session(sid) as session:
                owner = session.get('owner')
            if not owner:
                await sio.emit('uno_error', {'message': 'Not authenticated'}, room=sid)
                return

            match = matching_queue.get_session(owner.user_id)
            session_id = match['session_id'] if match else None
            token = uno_service.start_token(session_id) if session_id else None

            is_premium, _, _ = await premium_service.check_premium_status(owner.user_id, owner.is_guest)
            if not is_current_owner(owner):
                return
            if session_id and (not is_current_match(owner, session_id) or not uno_service.can_start(session_id, token)):
                return
            if not is_premium:
                await sio.emit('premium_required', {
                    'game': 'UNO', 'message': 'Premium subscription required to play UNO',
                }, room=sid)
                return
            if not match:
                await sio.emit('uno_error', {'message': 'No active match session. Please reconnect.'}, room=sid)
                return
            if competing_match_starts[session_id] or other_game_is_active(session_id):
                await sio.emit('uno_error', {'message': 'Another game is already starting or active'}, room=sid)
                return

            players = (match['user1'], match['user2'])
            if not all(is_current_match(active_user_sockets.get(player['user_id']), session_id) for player in players):
                return
            claim, created = uno_service.claim_start(session_id, token, players, owner.user_id)
            if claim is None:
                return
            recipients = players if created else tuple(player for player in players if player['user_id'] == owner.user_id)

            def match_is_current():
                return all(is_current_match(active_user_sockets.get(player['user_id']), session_id) for player in players)

            delivery = announce_uno_start(session_id, claim, recipients, context_is_current=match_is_current)
            if created:
                await asyncio.gather(delivery, record_uno_start(claim, players))
            else:
                await delivery

        except Exception as exc:
            logger.warning('UNO start failed (%s)', type(exc).__name__)
            if session_id and is_current_match(owner, session_id):
                await sio.emit('uno_error', {'message': 'Failed to start game'}, room=sid)

    @sio.event
    async def uno_play_card(sid, data):
        """Handle UNO card play"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            session_data = await get_realtime_context(user_id)
            if not is_current_context(session.get('owner'), session_data):
                return
            
            room_id = session_data['session_id']
            card_id = data.get('card_id')
            chosen_color = data.get('chosen_color')
            
            result = uno_service.play_card(room_id, user_id, card_id, chosen_color)
            
            if 'error' in result:
                await sio.emit('uno_error', {'message': result['error']}, room=sid)
                return
            
            # Emit updated state to both players
            await _emit_uno_state_to_both(sio, session_data, room_id, 'uno_card_played', {
                'player_id': user_id,
                'card': result['card'],
                'effect': result.get('effect'),
                'new_color': result.get('new_color'),
                'uno_penalty': result.get('uno_penalty', False),
                'penalty_cards': result.get('penalty_cards', 0)
            })
            
            # Check for game over
            game_state = uno_service.get_game(room_id)
            if game_state and game_state['status'] == 'finished':
                # Track games won for winner
                winner_id = game_state.get('winner_id')
                if winner_id:
                    winner_is_guest = False
                    if session_data['user1']['user_id'] == winner_id:
                        winner_is_guest = session_data['user1'].get('is_guest', False)
                    elif session_data['user2']['user_id'] == winner_id:
                        winner_is_guest = session_data['user2'].get('is_guest', False)
                    await stats_service.increment_games_won(winner_id, winner_is_guest)
                
                await _emit_uno_state_to_both(sio, session_data, room_id, 'uno_game_ended', {
                    'winner_id': game_state['winner_id'],
                    'winner_username': game_state['winner_username']
                })
            
        except Exception as e:
            logger.error(f"Error in uno_play_card: {e}")
            await sio.emit('uno_error', {'message': 'Failed to play card'}, room=sid)
    
    @sio.event
    async def uno_draw_card(sid):
        """Handle UNO card draw"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            session_data = await get_realtime_context(user_id)
            if not is_current_context(session.get('owner'), session_data):
                return
            
            room_id = session_data['session_id']
            
            result = uno_service.draw_card(room_id, user_id)
            
            if 'error' in result:
                await sio.emit('uno_error', {'message': result['error']}, room=sid)
                return
            
            # Emit updated state to both players
            await _emit_uno_state_to_both(sio, session_data, room_id, 'uno_card_drawn', {
                'player_id': user_id,
                'can_play_drawn': result.get('can_play_drawn', False)
            })
            
        except Exception as e:
            logger.error(f"Error in uno_draw_card: {e}")
            await sio.emit('uno_error', {'message': 'Failed to draw card'}, room=sid)
    
    @sio.event
    async def uno_call_uno(sid):
        """Handle UNO call"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            session_data = await get_realtime_context(user_id)
            if not is_current_context(session.get('owner'), session_data):
                return
            
            room_id = session_data['session_id']
            
            result = uno_service.call_uno(room_id, user_id)
            
            if 'error' in result:
                await sio.emit('uno_error', {'message': result['error']}, room=sid)
                return
            
            # Notify both players
            partner_data = get_partner_from_context(session_data, user_id)
            partner_socket = partner_data.get('socket_id') if partner_data else None
            
            await sio.emit('uno_called', {
                'player_id': user_id,
                'player_username': result['player_username']
            }, room=sid)
            
            if partner_socket:
                await sio.emit('uno_called', {
                    'player_id': user_id,
                    'player_username': result['player_username']
                }, room=partner_socket)
            
        except Exception as e:
            logger.error(f"Error in uno_call_uno: {e}")
    
    @sio.event
    async def end_uno_game(sid):
        """End the current UNO game"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            session_data = await get_realtime_context(user_id)
            if not is_current_context(session.get('owner'), session_data):
                return
            
            room_id = session_data['session_id']
            
            uno_service.end_game(room_id)
            
            # Notify both players
            partner_data = get_partner_from_context(session_data, user_id)
            partner_socket = partner_data.get('socket_id') if partner_data else None
            
            await sio.emit('uno_game_ended', {
                'ended_by': user_id,
                'reason': 'quit'
            }, room=sid)
            
            if partner_socket:
                await sio.emit('uno_game_ended', {
                    'ended_by': user_id,
                    'reason': 'quit'
                }, room=partner_socket)
            
            logger.info(f"UNO game ended in session {room_id} by {user_id}")
            
        except Exception as e:
            logger.error(f"Error ending UNO game: {e}")
    
    async def _emit_uno_state_to_both(sio, session_data, room_id, event_name, extra_data=None):
        """Helper to emit UNO state to both players"""
        player1_id = session_data['user1']['user_id']
        player2_id = session_data['user2']['user_id']
        
        player1_state = uno_service.get_player_state(room_id, player1_id)
        player2_state = uno_service.get_player_state(room_id, player2_id)
        
        player1_socket = session_data['user1'].get('socket_id') or matching_queue.get_socket_id(player1_id)
        player2_socket = session_data['user2'].get('socket_id') or matching_queue.get_socket_id(player2_id)
        
        payload1 = {'game_state': player1_state}
        payload2 = {'game_state': player2_state}
        
        if extra_data:
            payload1.update(extra_data)
            payload2.update(extra_data)
        
        if player1_socket:
            await sio.emit(event_name, payload1, room=player1_socket)
        if player2_socket:
            await sio.emit(event_name, payload2, room=player2_socket)

    
    # ============================================
    # UTILITY HANDLERS
    # ============================================
    
    @sio.event
    async def get_queue_stats(sid):
        """Get current queue statistics"""
        try:
            stats = matching_queue.get_queue_stats()
            await sio.emit('queue_stats', stats, room=sid)
        except Exception as e:
            logger.error(f"Error getting queue stats: {e}")



    # ============================================
    # PRIVATE ROOM HANDLERS
    # ============================================
    
    @sio.event
    async def create_room(sid, data=None):
        """Create a private room (premium only)"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id') or session.get('guest_id')
                if not user_id:
                    await sio.emit('room_error', {'message': 'Not authenticated'}, room=sid)
                    return
                
                username = session.get('username', 'Player')
                is_guest = session.get('is_guest', False)
            
            # ALWAYS do a fresh backend premium check
            is_premium, tier, expires = await premium_service.check_premium_status(user_id, is_guest)
            
            logger.info(f"[ROOM] Create room request from {user_id}, premium={is_premium}, is_guest={is_guest}")
            
            if not is_current_owner(session.get('owner')):
                return
            result = room_service.create_room(user_id, username, is_premium)
            
            if 'error' in result:
                await sio.emit('room_error', {'message': result['error']}, room=sid)
                return
            
            room = result['room']
            room_code = room['code']
            
            # Join socket room before emitting updates
            await sio.enter_room(sid, f"room_{room_code}")
            
            await sio.emit('room_created', room, room=sid)
            
        except Exception as e:
            logger.error(f"Error creating room: {e}")
            await sio.emit('room_error', {'message': 'Failed to create room'}, room=sid)
    
    @sio.event
    async def join_room(sid, data):
        """Join a private room by code"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id') or session.get('guest_id')
                if not user_id:
                    await sio.emit('room_error', {'message': 'Not authenticated'}, room=sid)
                    return
                
                username = session.get('username', 'Player')
            
            room_code = data.get('code', '').upper()
            if not room_code:
                await sio.emit('room_error', {'message': 'Room code required'}, room=sid)
                return
            
            result = room_service.join_room(room_code, user_id, username)
            
            if 'error' in result:
                await sio.emit('room_error', {'message': result['error']}, room=sid)
                return
            
            room = result['room']
            
            # Join socket room before emitting updates
            await sio.enter_room(sid, f"room_{room_code}")
            
            # Notify all room members
            await sio.emit('room_updated', room, room=f"room_{room_code}")
            await sio.emit('player_joined', {
                'player_id': user_id,
                'username': username,
                'room': room
            }, room=f"room_{room_code}")
            
        except Exception as e:
            logger.error(f"Error joining room: {e}")
            await sio.emit('room_error', {'message': 'Failed to join room'}, room=sid)
    
    @sio.event
    async def leave_room(sid, data=None):
        """Leave current room"""
        try:
            async with owned_session(sid) as session:
                owner = session.get('owner')
                user_id = session.get('user_id') or session.get('guest_id')
                if not user_id:
                    return
            
            room_code = room_service.get_player_room_code(user_id)
            
            if not room_code:
                await sio.emit('room_error', {'message': 'Not in a room'}, room=sid)
                return
            
            room = room_service.get_room(room_code)
            room_game_ended = room and room.get('current_game') in ('uno', 'draw', 'feud')
            if room:
                attempt = room_match_attempts.get(room['room_id'])
                if attempt:
                    attempt.cancelled = True
                close_session_games(room['room_id'])
                if room_game_ended:
                    room_service.end_room_game(room_code)
            room_service.leave_room(user_id)
            
            # Leave socket room before notifying others
            await sio.leave_room(sid, f"room_{room_code}")
            
            if is_current_owner(owner) and room_service.get_player_room_code(user_id) is None:
                await sio.emit('room_left', {'success': True}, room=sid)

            for event in ('player_left', 'room_updated', 'room_game_ended'):
                if (
                    not room or room_service.get_room(room_code) is not room
                    or room_service.get_player_room_code(user_id) == room_code
                ):
                    break
                if event == 'room_game_ended' and (not room_game_ended or room['status'] != 'waiting'):
                    break
                state = room_service.get_room_state(room)
                payload = {'player_id': user_id, 'room': state} if event == 'player_left' else state
                await sio.emit(event, payload, room=f"room_{room_code}")
            
        except Exception as e:
            logger.error(f"Error leaving room: {e}")
    
    async def start_room_uno(owner, room_code):
        sid = owner.sid
        error = room_service.room_game_start_error(room_code, owner.user_id)
        if error:
            await sio.emit('room_error', {'message': error}, room=sid)
            return

        room = room_service.get_room(room_code)
        session_id = room['room_id']
        player_ids = {player['id'] for player in room['players']}
        token = uno_service.start_token(session_id)

        def room_is_current():
            return (
                room_service.get_room(room_code) is room
                and {player['id'] for player in room['players']} == player_ids
            )

        is_premium, _, _ = await premium_service.check_premium_status(owner.user_id, owner.is_guest)
        if not is_current_room(owner, room_code) or not room_is_current() or not uno_service.can_start(session_id, token):
            return
        if not is_premium:
            await sio.emit('premium_required', {
                'game': 'UNO', 'message': 'Premium subscription required to play UNO',
            }, room=sid)
            return

        live_players, error = await get_live_room_players(room_code)
        if not is_current_room(owner, room_code) or not room_is_current() or not uno_service.can_start(session_id, token):
            return
        error = error or room_service.room_game_start_error(room_code, owner.user_id)
        if not error and room['status'] == 'in_game' and room['current_game'] != 'uno':
            error = 'Another game is already starting or active'
        if error:
            await sio.emit('room_error', {'message': error}, room=sid)
            return
        for player in live_players:
            current = active_user_sockets.get(player['user_id'])
            if not is_current_room(current, room_code) or current.sid != player['socket_id']:
                return

        claim, created = uno_service.claim_start(session_id, token, tuple(live_players), owner.user_id)
        if claim is None:
            return
        if created:
            try:
                result = room_service.start_room_game(room_code, 'uno', owner.user_id)
                if 'error' in result:
                    raise RuntimeError('Room UNO could not be activated')
            except Exception:
                uno_service.end_game(session_id)
                raise
            try:
                await sio.emit('room_game_started', {
                    'game_type': 'uno', 'room': result['room'],
                }, room=f'room_{room_code}')
            except Exception as exc:
                logger.warning('UNO room start delivery failed game_id=%s (%s)', claim.game_id, type(exc).__name__)

        recipients = live_players if created else [player for player in live_players if player['user_id'] == owner.user_id]
        await announce_uno_start(session_id, claim, recipients, context_is_current=room_is_current, room_code=room_code)

    @sio.event
    async def start_room_game(sid, data):
        """Start a game inside the room"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id') or session.get('guest_id')
                is_guest = session.get('is_guest', False)
                if not user_id:
                    await sio.emit('room_error', {'message': 'Not authenticated'}, room=sid)
                    return
            
            game_type = data.get('game_type', 'uno')
            room_code = room_service.get_player_room_code(user_id)
            
            if not room_code:
                await sio.emit('room_error', {'message': 'Not in a room'}, room=sid)
                return
            
            if game_type == 'uno':
                await start_room_uno(session['owner'], room_code)
                return

            room = room_service.get_room(room_code)
            if room and uno_service.has_active_game(room['room_id']):
                await sio.emit('room_error', {'message': 'UNO is already active'}, room=sid)
                return

            result = room_service.start_room_game(room_code, game_type, user_id)
            
            if 'error' in result:
                await sio.emit('room_error', {'message': result['error']}, room=sid)
                return
            
            # Notify all room members
            await sio.emit('room_game_started', {
                'game_type': game_type,
                'room': result['room']
            }, room=f"room_{room_code}")

            live_players, players_error = await get_live_room_players(room_code)
            if not is_current_room(session.get('owner'), room_code) or room_service.get_room(room_code) is not room:
                return
            if room and (room.get('current_game') != game_type or uno_service.has_active_game(room['room_id'])):
                return
            if players_error:
                room_service.end_room_game(room_code)
                await sio.emit('room_error', {'message': players_error}, room=sid)
                return

            room = room_service.get_room(room_code)
            if not room:
                await sio.emit('room_error', {'message': 'Room not found'}, room=sid)
                return

            room_session_id = room['room_id']

            if game_type == 'feud':
                player1, player2 = live_players[0], live_players[1]
                feud_state = feud_service.create_game(
                    room_session_id,
                    player1['user_id'],
                    player2['user_id'],
                    player1.get('username', 'Player 1'),
                    player2.get('username', 'Player 2')
                )
                if 'error' in feud_state:
                    room_service.end_room_game(room_code)
                    await sio.emit('room_error', {'message': feud_state['error']}, room=sid)
                    return

                for current_player in (player1, player2):
                    await sio.emit('feud_game_started', {
                        'game_state': feud_state,
                        'started_by': user_id,
                        'room_code': room_code,
                        'context_type': 'room'
                    }, room=current_player['socket_id'])

            elif game_type == 'draw':
                draw_state = draw_game_service.create_game(room_session_id, live_players)
                if 'error' in draw_state:
                    room_service.end_room_game(room_code)
                    await sio.emit('room_error', {'message': draw_state['error']}, room=sid)
                    return

                for current_player in live_players:
                    player_state = draw_game_service.get_player_state(room_session_id, current_player['user_id'])
                    await sio.emit('draw_game_started', {
                        'game_state': player_state,
                        'started_by': user_id,
                        'room_code': room_code,
                        'context_type': 'room'
                    }, room=current_player['socket_id'])
            
        except Exception as e:
            logger.error(f"Error starting room game: {e}")
            await sio.emit('room_error', {'message': 'Failed to start game'}, room=sid)
    
    @sio.event
    async def end_room_game(sid, data=None):
        """End current game in room"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id') or session.get('guest_id')
                if not user_id:
                    return
            
            room_code = room_service.get_player_room_code(user_id)
            
            if not room_code:
                return
            
            room = room_service.get_room(room_code)
            room_session_id = room['room_id'] if room else None

            if room_session_id:
                uno_service.end_game(room_session_id)
            if room and room.get('current_game') == 'feud' and room_session_id:
                feud_service.end_game(room_session_id)
            elif room and room.get('current_game') == 'draw' and room_session_id:
                draw_game_service.end_game(room_session_id)

            result = room_service.end_room_game(room_code)
            
            if 'room' in result:
                await sio.emit('room_game_ended', result['room'], room=f"room_{room_code}")
            
        except Exception as e:
            logger.error(f"Error ending room game: {e}")
    
    @sio.event
    async def start_group_matching(sid, data=None):
        """Reserve a durable match for the current two room members."""
        async with owned_session(sid) as session:
            owner = session.get('owner')
        if not owner:
            await sio.emit('room_error', {'message': 'Not authenticated'}, room=sid)
            return

        room = room_service.get_player_room(owner.user_id)
        if not room:
            await sio.emit('room_error', {'message': 'Not in a room'}, room=sid)
            return

        room_id, room_code = room['room_id'], room['code']
        if room_id in room_match_attempts:
            return

        previous_status = room['status'] if room['status'] != 'matching' else 'waiting'
        result = room_service.start_group_matching(room_code, owner.user_id)
        if 'error' in result:
            await sio.emit('room_error', {'message': result['error']}, room=sid)
            return

        attempt = room_match_attempts[room_id] = RoomMatchAttempt()
        player_ids = {player['id'] for player in room['players']}
        completed = False

        def room_is_current():
            return (
                not attempt.cancelled and is_current_room(owner, room_code)
                and room_service.get_room(room_code) is room and room['status'] == 'matching'
                and {player['id'] for player in room['players']} == player_ids
            )

        try:
            await retry_match_operation(lambda: sio.emit('group_matching_started', {
                'room': result['room'], 'group_size': result['group_size'],
            }, room=f'room_{room_code}'), description='room matching notification')

            players, error = await get_live_room_players(room_code)
            if not room_is_current():
                return
            if error:
                await sio.emit('room_error', {'message': error}, room=sid)
                return

            match = matching_queue.get_session(players[0]['user_id'])
            if not match or {match['user1']['user_id'], match['user2']['user_id']} != player_ids:
                match = matching_queue.create_direct_session(*players)
                completed = match is not None and await commit_match(match, owner, room_is_current=room_is_current)
            else:
                completed = True

            if completed:
                await announce_match(match, room_code=room_code, initiator_id=owner.user_id)
            elif not attempt.cancelled and is_current_room(owner, room_code):
                await sio.emit('room_error', {'message': 'Failed to start matching'}, room=sid)
        except Exception as exc:
            logger.warning('Room match attempt failed (%s)', type(exc).__name__)
            if is_current_room(owner, room_code):
                await sio.emit('room_error', {'message': 'Failed to start matching'}, room=sid)
        finally:
            try:
                if not completed and room_service.get_room(room_code) is room and room['status'] == 'matching':
                    room['status'] = previous_status
                    await retry_match_operation(lambda: sio.emit(
                        'room_updated', room_service.get_room_state(room), room=f'room_{room_code}'
                    ), description='room matching rollback notification')
            finally:
                del room_match_attempts[room_id]

    @sio.event
    async def stop_group_matching(sid, data=None):
        """Stop group matching."""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return

            room = room_service.get_player_room(user_id)
            if not room:
                return
            attempt = room_match_attempts.get(room['room_id'])
            if attempt:
                attempt.cancelled = True
            result = room_service.stop_group_matching(room['code'])

            if 'room' in result:
                await sio.emit('group_matching_stopped', result['room'], room=f"room_{room['code']}")

        except Exception as e:
            logger.error(f"Error stopping group matching: {e}")

    @sio.event
    async def get_room_state(sid, data=None):
        """Get current room state"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id') or session.get('guest_id')
                if not user_id:
                    return
            
            room = room_service.get_player_room(user_id)
            
            if room:
                await sio.emit('room_state', room_service.get_room_state(room), room=sid)
            else:
                await sio.emit('room_state', None, room=sid)
            
        except Exception as e:
            logger.error(f"Error getting room state: {e}")



    # ============================================
    # DRAW & GUESS GAME HANDLERS
    # ============================================
    
    from services.draw_game_service import MAX_PENDING_CANVAS_CHANGES, draw_game_service

    def is_current_draw_context(owner, context):
        if not is_current_context(owner, context):
            return False
        if context['context_type'] == 'room':
            room = room_service.get_player_room(owner.user_id)
            return room is not None and room['room_id'] == context['session_id']
        return True

    def draw_game_for_user(user_id):
        match = matching_queue.get_session(user_id)
        if match is not None:
            session_id = match['session_id']
        else:
            room = room_service.get_player_room(user_id)
            session_id = room['room_id'] if room is not None else None
        return session_id, draw_game_service.active_games.get(session_id)

    async def restore_draw_canvas(owner, context):
        if not is_current_draw_context(owner, context):
            return
        session_id = context['session_id']
        game = draw_game_service.active_games.get(session_id)
        if game is None or game['status'] != 'active':
            return
        async with game['canvas_lock']:
            if (
                not is_current_draw_context(owner, context)
                or draw_game_service.active_games.get(session_id) is not game
                or game['status'] != 'active'
            ):
                return
            await sio.emit('draw_game_started', {
                'game_state': draw_game_service.get_player_state(session_id, owner.user_id),
                'started_by': owner.user_id,
                'context_type': context['context_type'],
                'room_code': context.get('room_code'),
            }, room=owner.sid)

    async def change_draw_canvas(sid, apply_change, event, payload):
        async with owned_session(sid) as session:
            owner = session.get('owner')
        if owner is None:
            return
        session_id, game = draw_game_for_user(owner.user_id)
        if session_id is None:
            return
        if game is None:
            await sio.emit('draw_error', {'message': 'Game not found'}, room=sid)
            return
        if game['pending_canvas_changes'] >= MAX_PENDING_CANVAS_CHANGES:
            await sio.emit('draw_error', {'message': 'Canvas is catching up. Try again.'}, room=sid)
            return
        round_number = game['current_round']
        game['pending_canvas_changes'] += 1
        try:
            # Keep accepted strokes, undo, clear and reconnect snapshots ordered.
            async with game['canvas_lock']:
                context = await get_realtime_context(owner.user_id)
                if (
                    not is_current_draw_context(owner, context)
                    or context['session_id'] != session_id
                    or draw_game_service.active_games.get(session_id) is not game
                    or game['current_round'] != round_number
                ):
                    return
                result = apply_change(session_id, owner.user_id)
                if 'error' in result:
                    await sio.emit('draw_error', {'message': result['error']}, room=sid)
                    return
                for player in (context['user1'], context['user2']):
                    if player is None or draw_game_service.active_games.get(session_id) is not game:
                        continue
                    recipient = active_user_sockets.get(player['user_id'])
                    if is_current_draw_context(recipient, context):
                        await sio.emit(event, payload(result), room=recipient.sid)
        finally:
            game['pending_canvas_changes'] -= 1
    
    @sio.event
    async def start_draw_game(sid):
        """Start a Draw & Guess game between matched users - PREMIUM ONLY"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                is_guest = session.get('is_guest', False)
                if not user_id:
                    await sio.emit('draw_error', {'message': 'Not authenticated'}, room=sid)
                    return
            
            # ========== PREMIUM GAME ENFORCEMENT ==========
            allowed, message = await premium_guard.validate_game_access(user_id, 'Draw & Guess', is_guest)
            if not is_current_owner(session.get('owner')):
                return
            if not allowed:
                await sio.emit('premium_required', {
                    'feature': 'mini_games',
                    'game': 'Draw & Guess',
                    'message': message
                }, room=sid)
                logger.info(f"Non-premium user {user_id} blocked from starting Draw game")
                return
            # ========== END PREMIUM ENFORCEMENT ==========
            
            session_data = matching_queue.get_session(user_id)
            if not session_data:
                logger.warning(f"No session found for user {user_id} trying to start Draw game")
                await sio.emit('draw_error', {'message': 'No active match session. Please reconnect.'}, room=sid)
                return
            
            session_id = session_data['session_id']
            
            # Build players list
            players = [
                {
                    'user_id': session_data['user1']['user_id'],
                    'username': session_data['user1'].get('username', 'Player 1'),
                    'socket_id': session_data['user1']['socket_id']
                },
                {
                    'user_id': session_data['user2']['user_id'],
                    'username': session_data['user2'].get('username', 'Player 2'),
                    'socket_id': session_data['user2']['socket_id']
                }
            ]
            
            if uno_service.has_active_game(session_id):
                await sio.emit('draw_error', {'message': 'UNO is already active'}, room=sid)
                return

            with track_competing_start(session_id):
                # Increment games_played for both players
                player1_is_guest = session_data['user1'].get('is_guest', False)
                player2_is_guest = session_data['user2'].get('is_guest', False)
                await stats_service.increment_games_played(players[0]['user_id'], player1_is_guest)
                await stats_service.increment_games_played(players[1]['user_id'], player2_is_guest)

                if not is_current_match(session.get('owner'), session_id):
                    return
                # Create game
                game = draw_game_service.create_game(session_id, players)

            if 'error' in game:
                await sio.emit('draw_error', {'message': game['error']}, room=sid)
                return
            
            # Send game started to both players with their respective states
            for player in players:
                player_state = draw_game_service.get_player_state(session_id, player['user_id'])
                player_socket = matching_queue.get_socket_id(player['user_id'])
                if player_socket:
                    await sio.emit('draw_game_started', {
                        'game_state': player_state,
                        'started_by': user_id
                    }, room=player_socket)
            
            logger.info(f"Draw & Guess game started for session {session_id}")
            
        except Exception as e:
            logger.error(f"Error starting Draw game: {e}")
            await sio.emit('draw_error', {'message': 'Failed to start game'}, room=sid)
    
    @sio.event
    async def draw_stroke(sid, data):
        stroke = data.get('stroke') if isinstance(data, dict) else None
        await change_draw_canvas(
            sid, lambda session_id, user_id: draw_game_service.add_stroke(session_id, user_id, stroke),
            'draw_stroke_received', lambda result: {'stroke': result['stroke']},
        )

    @sio.event
    async def draw_undo(sid):
        await change_draw_canvas(
            sid, draw_game_service.undo_stroke,
            'draw_undo', lambda result: {'removed_stroke_id': result.get('removed_stroke_id')},
        )

    @sio.event
    async def draw_clear(sid):
        await change_draw_canvas(sid, draw_game_service.clear_canvas, 'draw_canvas_cleared', lambda _: {})

    @sio.event
    async def draw_guess(sid, data):
        """Handle guess submission"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            session_data = await get_realtime_context(user_id)
            if not is_current_context(session.get('owner'), session_data):
                return
            
            session_id = session_data['session_id']
            guess = data.get('guess', '').strip()
            
            if not guess:
                await sio.emit('draw_error', {'message': 'Empty guess'}, room=sid)
                return
            
            result = draw_game_service.submit_guess(session_id, user_id, guess)
            
            if 'error' in result:
                await sio.emit('draw_error', {'message': result['error']}, room=sid)
                return
            
            # Emit guess result to all players
            await _emit_draw_state_to_both(sio, session_data, session_id, 'draw_guess_result', {
                'player_id': result['player_id'],
                'player_username': result.get('player_username'),
                'guess': result['guess'],
                'correct': result['correct'],
                'points_earned': result['points_earned'],
                'scores': result['scores']
            })
            
            # Check if round ended
            if result.get('round_complete'):
                await _emit_draw_state_to_both(sio, session_data, session_id, 'draw_round_ended', {
                    'reason': result.get('reason', 'all_guessed'),
                    'word': draw_game_service.active_games[session_id]['current_word'],
                    'scores': result['scores']
                })
            
        except Exception as e:
            logger.error(f"Error in draw_guess: {e}")
            await sio.emit('draw_error', {'message': 'Failed to process guess'}, room=sid)
    
    @sio.event
    async def draw_skip_turn(sid):
        """Drawer skips their turn"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            session_data = await get_realtime_context(user_id)
            if not is_current_context(session.get('owner'), session_data):
                return
            
            session_id = session_data['session_id']
            
            result = draw_game_service.skip_turn(session_id, user_id)
            
            if 'error' in result:
                await sio.emit('draw_error', {'message': result['error']}, room=sid)
                return
            
            # Emit round ended to all players
            await _emit_draw_state_to_both(sio, session_data, session_id, 'draw_round_ended', {
                'reason': 'skipped',
                'word': result.get('word'),
                'scores': result.get('scores', {})
            })
            
            # Check if game is over
            if result.get('game_over'):
                await _emit_draw_game_ended(sio, session_data, result)
            
        except Exception as e:
            logger.error(f"Error in draw_skip_turn: {e}")
    
    @sio.event
    async def draw_next_round(sid):
        """Start the next round"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            session_data = matching_queue.get_session(user_id)
            if not session_data:
                return
            
            session_id = session_data['session_id']
            
            game = draw_game_service.active_games.get(session_id)
            if game is None:
                await sio.emit('draw_error', {'message': 'Game not found'}, room=sid)
                return
            round_number = game['current_round']
            async with game['canvas_lock']:
                if (
                    not is_current_match(session.get('owner'), session_id)
                    or draw_game_service.active_games.get(session_id) is not game
                    or game['current_round'] != round_number
                ):
                    return
                result = draw_game_service.next_round(session_id)
                if 'error' in result:
                    await sio.emit('draw_error', {'message': result['error']}, room=sid)
                    return
                await _emit_draw_state_to_both(sio, session_data, session_id, 'draw_round_started', {
                    'round': result['round'], 'drawer_id': result['drawer_id']
                })

            logger.info(f"Draw & Guess round {result['round']} started in session {session_id}")
            
        except Exception as e:
            logger.error(f"Error in draw_next_round: {e}")
    
    @sio.event
    async def draw_time_up(sid):
        """Handle round timeout"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            session_data = await get_realtime_context(user_id)
            if not is_current_context(session.get('owner'), session_data):
                return
            
            session_id = session_data['session_id']
            
            # Only process if game is still active
            game = draw_game_service.get_game(session_id)
            if not game or not game.get('round_active'):
                return
            
            result = draw_game_service.end_round(session_id, reason='timeout')
            
            if 'error' in result:
                return
            
            # Emit round ended to all players
            await _emit_draw_state_to_both(sio, session_data, session_id, 'draw_round_ended', {
                'reason': 'timeout',
                'word': result.get('word'),
                'scores': result.get('scores', {})
            })
            
            # Check if game is over
            if result.get('game_over'):
                await _emit_draw_game_ended(sio, session_data, result)
            
        except Exception as e:
            logger.error(f"Error in draw_time_up: {e}")
    
    @sio.event
    async def end_draw_game(sid):
        """End the Draw & Guess game early"""
        try:
            async with owned_session(sid) as session:
                user_id = session.get('user_id')
                if not user_id:
                    return
            
            session_id, game = draw_game_for_user(user_id)
            if game is None:
                return

            session_data = await get_realtime_context(user_id)
            if (
                not is_current_draw_context(session.get('owner'), session_data)
                or session_data['session_id'] != session_id
                or draw_game_service.active_games.get(session_id) is not game
            ):
                return

            draw_game_service.end_game(session_id)
            
            # Notify both players
            await _emit_to_both_players(sio, session_data, 'draw_game_ended', {
                'ended_by': user_id,
                'reason': 'quit'
            })
            
            logger.info(f"Draw & Guess game ended in session {session_id} by {user_id}")
            
        except Exception as e:
            logger.error(f"Error ending Draw game: {e}")
    
    async def _emit_to_both_players(sio, session_data, event_name, data):
        """Helper to emit event to both players"""
        player1_socket = session_data['user1'].get('socket_id') or matching_queue.get_socket_id(session_data['user1']['user_id'])
        player2_socket = session_data['user2'].get('socket_id') or matching_queue.get_socket_id(session_data['user2']['user_id'])
        
        if player1_socket:
            await sio.emit(event_name, data, room=player1_socket)
        if player2_socket:
            await sio.emit(event_name, data, room=player2_socket)
    
    async def _emit_draw_state_to_both(sio, session_data, session_id, event_name, extra_data=None):
        """Helper to emit Draw game state to both players"""
        player1_id = session_data['user1']['user_id']
        player2_id = session_data['user2']['user_id']
        
        player1_state = draw_game_service.get_player_state(session_id, player1_id)
        player2_state = draw_game_service.get_player_state(session_id, player2_id)
        
        player1_socket = matching_queue.get_socket_id(player1_id)
        player2_socket = matching_queue.get_socket_id(player2_id)
        
        payload1 = {'game_state': player1_state}
        payload2 = {'game_state': player2_state}
        
        if extra_data:
            payload1.update(extra_data)
            payload2.update(extra_data)
        
        if player1_socket:
            await sio.emit(event_name, payload1, room=player1_socket)
        if player2_socket:
            await sio.emit(event_name, payload2, room=player2_socket)
    
    async def _emit_draw_game_ended(sio, session_data, result):
        """Helper to emit game ended event"""
        player1_socket = matching_queue.get_socket_id(session_data['user1']['user_id'])
        player2_socket = matching_queue.get_socket_id(session_data['user2']['user_id'])
        
        # Track games won for winner
        winner_id = result.get('winner_id')
        if winner_id:
            winner_is_guest = False
            if session_data['user1']['user_id'] == winner_id:
                winner_is_guest = session_data['user1'].get('is_guest', False)
            elif session_data['user2']['user_id'] == winner_id:
                winner_is_guest = session_data['user2'].get('is_guest', False)
            await stats_service.increment_games_won(winner_id, winner_is_guest)
        
        game_end_data = {
            'winner_id': result.get('winner_id'),
            'winner_username': result.get('winner_username'),
            'final_scores': result.get('final_scores', {}),
            'reason': 'complete'
        }
        
        if player1_socket:
            await sio.emit('draw_game_ended', game_end_data, room=player1_socket)
        if player2_socket:
            await sio.emit('draw_game_ended', game_end_data, room=player2_socket)

    return drain_realtime_writes, revoke_socket_tokens, force_end_match, force_ban_disconnect

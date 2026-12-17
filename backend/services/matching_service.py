"""
Matching Service - Real-time user pairing queue with session management.

Features:
- Duplicate entry prevention
- Strict gender + continent matching (neither is silently relaxed here -
  both Gender Filter and Continent Filter are paid features and must stay
  accurate). The Continent Filter's spec'd "fall back to Worldwide after a
  short wait" behavior is an explicit, visible client-driven rejoin
  (see join_queue in socket_handlers.py), not a silent server-side retry.
- Proper cleanup on disconnect/skip/cancel
- Session lifecycle tracking
- Queue statistics
"""

from typing import Callable, Dict, List, Optional, Set
from datetime import datetime, timezone
from dataclasses import dataclass, field
import logging
import uuid
import threading
from time import perf_counter

from services.continent_service import get_continent

logger = logging.getLogger(__name__)


@dataclass
class QueueEntry:
    """Represents a user in the matching queue"""
    user_id: str
    socket_id: str
    username: str
    gender: str
    country: str
    country_code: str
    is_guest: bool
    is_premium: bool
    gender_filter: str
    country_filter: str
    avatar_url: Optional[str] = None
    photo_url: Optional[str] = None
    date_of_birth: Optional[str] = None
    country_flag: Optional[str] = None
    joined_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    queued_at: Optional[float] = None


@dataclass  
class ActiveSession:
    """Represents an active match session"""
    session_id: str
    user1_id: str
    user2_id: str
    user1_socket: str
    user2_socket: str
    user1_data: dict
    user2_data: dict
    created_at: datetime
    message_count: int = 0
    game_active: Optional[str] = None


@dataclass
class MatchReservation:
    session: ActiveSession
    waiting: tuple[QueueEntry, ...]
    cancelled_by: set[str] = field(default_factory=set)


class MatchingQueue:
    """
    Thread-safe matching queue with optimized real-time pairing.
    
    Key features:
    - Prevents duplicate queue entries
    - Removes stale entries on disconnect
    - Strict gender + continent matching (both accurate, never silently relaxed)
    - Clean session lifecycle management
    """
    
    def __init__(self):
        self._lock = threading.RLock()
        
        # Queue structure: {this_persons_own_gender: [QueueEntry]} - bucketed
        # by what each waiting user IS, not by what they're searching for, so
        # a strict gender search can look candidates up directly.
        self.queues: Dict[str, List[QueueEntry]] = {
            'male': [],
            'female': [],
            'any': []
        }
        
        # Active sessions: {session_id: ActiveSession}
        self.active_sessions: Dict[str, ActiveSession] = {}
        
        # User to session mapping: {user_id: session_id}
        self.user_sessions: Dict[str, str] = {}
        self._reservations: dict[str, MatchReservation] = {}
        self._reserved_users: dict[str, str] = {}
        
        # Socket to user mapping: {socket_id: user_id}
        self.socket_users: Dict[str, str] = {}
        
        # Users currently in queue: {user_id}
        self.users_in_queue: Set[str] = set()
        
        logger.info("MatchingQueue initialized")
    
    def add_to_queue(
        self, 
        user_id: str, 
        user_data: dict, 
        gender_filter: str = 'any', 
        country_filter: str = 'ANY',
        *,
        observe: Callable[[str, float], None] | None = None,
    ) -> Optional[dict]:
        """
        Add user to queue and try to find a match.
        
        Args:
            user_id: Unique user identifier
            user_data: User profile data including socket_id
            gender_filter: Preferred match gender ('male', 'female', 'any')
            country_filter: Preferred continent name (see continent_service.CONTINENTS) or 'ANY'
            
        Returns:
            Match session data if match found, None if added to queue
        """
        with self._lock:
            if user_id in self.user_sessions or user_id in self._reserved_users:
                return None

            # Preserve the existing ability to change filters while waiting.
            if user_id in self.users_in_queue:
                logger.warning(f"User {user_id} already in queue, removing old entry")
                self._remove_from_queue_unsafe(user_id)
            
            # Normalize filters
            gender_filter = (gender_filter or 'any').lower()
            if gender_filter not in ['male', 'female', 'any']:
                gender_filter = 'any'
            
            # Normalize the "no preference" sentinel only - a continent name
            # (e.g. "Middle East", "North America") must keep its exact
            # casing to match CONTINENTS / continent_service's mapping.
            country_filter = (country_filter or 'ANY').strip()
            if country_filter.upper() == 'ANY':
                country_filter = 'ANY'
            
            # Create queue entry
            entry = QueueEntry(
                user_id=user_id,
                socket_id=user_data.get('socket_id', ''),
                username=user_data.get('username', 'User'),
                gender=user_data.get('gender', 'any'),
                country=user_data.get('country', 'Unknown'),
                country_code=user_data.get('country_code', ''),
                is_guest=user_data.get('is_guest', bool(user_data.get('guest_id'))),
                is_premium=user_data.get('premium_status', user_data.get('premium', False)),
                gender_filter=gender_filter,
                country_filter=country_filter,
                avatar_url=user_data.get('avatar_url'),
                photo_url=user_data.get('photo_url'),
                date_of_birth=user_data.get('date_of_birth'),
                country_flag=user_data.get('country_flag')
            )
            
            # Track socket
            if entry.socket_id:
                self.socket_users[entry.socket_id] = user_id
            
            # Try to find a match using progressive relaxation
            match = self._find_match_progressive(entry, observe=observe)
            if match:
                return match
            
            # No match found, add to a queue keyed by this user's OWN gender
            # (not their filter) - a strict search below looks up candidates
            # under the gender the searcher wants, so that bucket has to hold
            # people who actually ARE that gender for it to find anyone.
            bucket = entry.gender if entry.gender in ('male', 'female') else 'any'
            if observe is not None:
                entry.queued_at = perf_counter()
            self.queues[bucket].append(entry)
            self.users_in_queue.add(user_id)

            logger.info(
                f"User {user_id} added to queue (gender={bucket}, wants={gender_filter}). "
                f"Sizes: male={len(self.queues['male'])}, "
                f"female={len(self.queues['female'])}, "
                f"any={len(self.queues['any'])}"
            )

            return None
    
    def _find_match_progressive(self, entry: QueueEntry, *, observe=None) -> Optional[dict]:
        """
        Strict match only - both gender and continent filters are exactly
        honored. Neither is silently relaxed here: Gender Filter has no
        spec'd fallback at all (wait for the right gender), and Continent
        Filter's spec'd "fall back to Worldwide" is a visible client-driven
        rejoin after a short timeout (see join_queue in socket_handlers.py),
        not a silent retry a user would never notice happened.
        """
        match = self._try_match(entry, strict_country=True, strict_gender=True, observe=observe)
        if match:
            logger.info(f"Match found for {entry.user_id}")
        return match
    
    def _try_match(
        self, 
        entry: QueueEntry, 
        strict_country: bool = True, 
        strict_gender: bool = True,
        *,
        observe=None,
    ) -> Optional[dict]:
        """
        Try to find a compatible match in the queues.
        """
        scan_started = perf_counter() if observe is not None else None
        # Determine which queues to search
        if strict_gender and entry.gender_filter != 'any':
            search_queues = [entry.gender_filter]
        else:
            search_queues = ['male', 'female', 'any']
        
        for queue_name in search_queues:
            queue = self.queues[queue_name]
            
            # Sort by wait time (oldest first) for fairness
            sorted_queue = sorted(queue, key=lambda x: x.joined_at)
            
            for potential_match in sorted_queue:
                if self._is_compatible(entry, potential_match, strict_country, strict_gender):
                    if observe is not None:
                        matched_at = perf_counter()
                        observe("match_scan_found", (matched_at - scan_started) * 1000)
                        if potential_match.queued_at is not None:
                            observe("match_queue_wait", (matched_at - potential_match.queued_at) * 1000)
                    # Match found! Remove from queue
                    self._remove_entry_from_queue(potential_match)
                    
                    # Create session
                    return self._reserve_session(entry, potential_match, waiting=(potential_match,))
        
        if observe is not None:
            observe("match_scan_waiting", (perf_counter() - scan_started) * 1000)
        return None
    
    def _is_compatible(
        self,
        entry1: QueueEntry,
        entry2: QueueEntry,
        strict_country: bool,
        strict_gender: bool
    ) -> bool:
        """Check if two users are compatible for matching."""
        # Don't match with self
        if entry1.user_id == entry2.user_id:
            return False
        
        # Check gender compatibility
        if strict_gender:
            # Entry1 must accept entry2's gender
            if entry1.gender_filter != 'any' and entry1.gender_filter != entry2.gender:
                if entry2.gender != 'any':  # 'any' gender matches any filter
                    return False
            
            # Entry2 must accept entry1's gender
            if entry2.gender_filter != 'any' and entry2.gender_filter != entry1.gender:
                if entry1.gender != 'any':
                    return False
        
        # Check continent compatibility (country_filter holds a continent
        # name, e.g. "Asia", or "ANY" for Worldwide - see continent_service)
        if strict_country:
            # Entry1's continent filter
            if entry1.country_filter != 'ANY':
                if get_continent(entry2.country_code) != entry1.country_filter:
                    return False

            # Entry2's continent filter
            if entry2.country_filter != 'ANY':
                if get_continent(entry1.country_code) != entry2.country_filter:
                    return False

        return True
    
    def _reserve_session(
        self, user1: QueueEntry, user2: QueueEntry, *, waiting: tuple[QueueEntry, ...],
        session_id_override: Optional[str] = None,
    ) -> dict:
        """Claim both users before either session becomes visible."""
        session_id = session_id_override or str(uuid.uuid4())
        now = datetime.now(timezone.utc)
        
        session = ActiveSession(
            session_id=session_id,
            user1_id=user1.user_id,
            user2_id=user2.user_id,
            user1_socket=user1.socket_id,
            user2_socket=user2.socket_id,
            user1_data={
                'user_id': user1.user_id,
                'username': user1.username,
                'gender': user1.gender,
                'country': user1.country,
                'country_code': user1.country_code,
                'country_flag': user1.country_flag,
                'is_guest': user1.is_guest,
                'premium': user1.is_premium,
                'socket_id': user1.socket_id,
                'avatar_url': user1.avatar_url,
                'photo_url': user1.photo_url,
                'date_of_birth': user1.date_of_birth
            },
            user2_data={
                'user_id': user2.user_id,
                'username': user2.username,
                'gender': user2.gender,
                'country': user2.country,
                'country_code': user2.country_code,
                'country_flag': user2.country_flag,
                'is_guest': user2.is_guest,
                'premium': user2.is_premium,
                'socket_id': user2.socket_id,
                'avatar_url': user2.avatar_url,
                'photo_url': user2.photo_url,
                'date_of_birth': user2.date_of_birth
            },
            created_at=now
        )
        
        self._reservations[session_id] = MatchReservation(session, waiting)
        self._reserved_users[user1.user_id] = session_id
        self._reserved_users[user2.user_id] = session_id
        
        # Return data for socket emission
        return {
            'session_id': session_id,
            'user1': session.user1_data,
            'user2': session.user2_data,
            'created_at': now.isoformat()
        }

    def create_direct_session(
        self, user1_data: dict, user2_data: dict, session_id_override: Optional[str] = None,
    ) -> Optional[dict]:
        """Reserve a direct match without displacing an existing match or reservation."""
        with self._lock:
            user_ids = {user1_data.get('user_id'), user2_data.get('user_id')}
            if len(user_ids) != 2 or not all(user_ids):
                return None
            if any(user in self.user_sessions or user in self._reserved_users for user in user_ids):
                return None
            if session_id_override in self.active_sessions or session_id_override in self._reservations:
                return None
            waiting = tuple(entry for queue in self.queues.values() for entry in queue if entry.user_id in user_ids)
            for entry in waiting:
                self._remove_entry_from_queue(entry)

            entry1 = QueueEntry(
                user_id=user1_data.get('user_id', ''),
                socket_id=user1_data.get('socket_id', ''),
                username=user1_data.get('username', 'User'),
                gender=user1_data.get('gender', 'any'),
                country=user1_data.get('country', 'Unknown'),
                country_code=user1_data.get('country_code', ''),
                is_guest=user1_data.get('is_guest', False),
                is_premium=user1_data.get('premium_status', user1_data.get('premium', False)),
                gender_filter='any',
                country_filter='ANY',
                avatar_url=user1_data.get('avatar_url'),
                photo_url=user1_data.get('photo_url'),
                date_of_birth=user1_data.get('date_of_birth'),
                country_flag=user1_data.get('country_flag')
            )

            entry2 = QueueEntry(
                user_id=user2_data.get('user_id', ''),
                socket_id=user2_data.get('socket_id', ''),
                username=user2_data.get('username', 'User'),
                gender=user2_data.get('gender', 'any'),
                country=user2_data.get('country', 'Unknown'),
                country_code=user2_data.get('country_code', ''),
                is_guest=user2_data.get('is_guest', False),
                is_premium=user2_data.get('premium_status', user2_data.get('premium', False)),
                gender_filter='any',
                country_filter='ANY',
                avatar_url=user2_data.get('avatar_url'),
                photo_url=user2_data.get('photo_url'),
                date_of_birth=user2_data.get('date_of_birth'),
                country_flag=user2_data.get('country_flag')
            )

            if entry1.socket_id:
                self.socket_users[entry1.socket_id] = entry1.user_id
            if entry2.socket_id:
                self.socket_users[entry2.socket_id] = entry2.user_id

            return self._reserve_session(entry1, entry2, waiting=waiting, session_id_override=session_id_override)

    def get_reservation_id(self, user_id: str) -> Optional[str]:
        with self._lock:
            return self._reserved_users.get(user_id)

    def has_reservation(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._reservations

    def can_commit_reservation(self, session_id: str) -> bool:
        with self._lock:
            reservation = self._reservations.get(session_id)
            return reservation is not None and not reservation.cancelled_by

    def cancel_reservation(self, user_id: str, socket_id: str, *, session_id: Optional[str] = None) -> bool:
        with self._lock:
            current_id = self._reserved_users.get(user_id)
            if session_id is not None and current_id != session_id:
                return False
            reservation = self._reservations.get(current_id)
            if reservation is None:
                return False
            session = reservation.session
            expected_socket = session.user1_socket if user_id == session.user1_id else session.user2_socket
            if socket_id != expected_socket:
                return False
            reservation.cancelled_by.add(user_id)
            return True

    def _release_reservation(self, session_id: str) -> Optional[MatchReservation]:
        reservation = self._reservations.pop(session_id, None)
        if reservation is not None:
            session = reservation.session
            for user_id in (session.user1_id, session.user2_id):
                if self._reserved_users.get(user_id) == session_id:
                    del self._reserved_users[user_id]
        return reservation

    def commit_reservation(self, session_id: str) -> bool:
        with self._lock:
            if not self.can_commit_reservation(session_id):
                return False
            session = self._release_reservation(session_id).session
            self.active_sessions[session_id] = session
            for user_id, sid in ((session.user1_id, session.user1_socket), (session.user2_id, session.user2_socket)):
                self.user_sessions[user_id] = session_id
                if sid:
                    self.socket_users[sid] = user_id
            return True

    def rollback_reservation(self, session_id: str, requeue: set[str]) -> None:
        with self._lock:
            reservation = self._release_reservation(session_id)
            if reservation is None:
                return
            session = reservation.session
            for uid, sid in ((session.user1_id, session.user1_socket), (session.user2_id, session.user2_socket)):
                if self.socket_users.get(sid) == uid:
                    del self.socket_users[sid]
            for entry in reservation.waiting:
                if entry.user_id in requeue and entry.user_id not in reservation.cancelled_by:
                    bucket = entry.gender if entry.gender in ('male', 'female') else 'any'
                    self.queues[bucket].append(entry)
                    self.queues[bucket].sort(key=lambda item: item.joined_at)
                    self.users_in_queue.add(entry.user_id)
                    if entry.socket_id:
                        self.socket_users[entry.socket_id] = entry.user_id
    
    def _remove_entry_from_queue(self, entry: QueueEntry) -> None:
        """Remove a specific entry from all queues (internal use)."""
        for queue_name, queue in self.queues.items():
            for i, e in enumerate(queue):
                if e.user_id == entry.user_id:
                    queue.pop(i)
                    break
        
        self.users_in_queue.discard(entry.user_id)
        if entry.socket_id in self.socket_users:
            del self.socket_users[entry.socket_id]
    
    def _remove_from_queue_unsafe(self, user_id: str, *, observe=None) -> bool:
        """Remove user from queue (no lock, internal use)."""
        removed = False
        for queue_name, queue in self.queues.items():
            for i, entry in enumerate(queue):
                if entry.user_id == user_id:
                    if entry.socket_id in self.socket_users:
                        del self.socket_users[entry.socket_id]
                    queue.pop(i)
                    if observe is not None and entry.queued_at is not None:
                        observe("queue_cancel_wait", (perf_counter() - entry.queued_at) * 1000)
                    removed = True
                    break
        
        self.users_in_queue.discard(user_id)
        return removed
    
    def remove_from_queue(self, user_id: str, *, observe=None) -> bool:
        """Remove user from all queues."""
        with self._lock:
            removed = self._remove_from_queue_unsafe(user_id, observe=observe)
            if removed:
                logger.info(f"User {user_id} removed from queue")
            return removed
    
    def end_session(
        self, user_id: str, reason: str = 'disconnected', *,
        expected_session_id: Optional[str] = None, expected_socket_id: Optional[str] = None,
    ) -> Optional[dict]:
        """
        End a user's active session.
        
        Args:
            user_id: ID of the user ending the session
            reason: Why session is ending (skipped, disconnected, blocked, etc.)
            
        Returns:
            Session data for DB storage, or None if no session
        """
        with self._lock:
            session_id = self.user_sessions.get(user_id)
            if not session_id:
                return None
            if expected_session_id is not None and session_id != expected_session_id:
                return None
            
            session = self.active_sessions.get(session_id)
            if not session:
                # Clean up orphaned mapping
                del self.user_sessions[user_id]
                return None

            if expected_socket_id is not None:
                socket_id = session.user1_socket if session.user1_id == user_id else session.user2_socket
                if socket_id != expected_socket_id:
                    return None
            
            # Calculate duration
            now = datetime.now(timezone.utc)
            duration = (now - session.created_at).total_seconds()
            
            # Get partner info
            if session.user1_id == user_id:
                partner_id = session.user2_id
            else:
                partner_id = session.user1_id
            
            # Prepare result data
            result = {
                'session_id': session_id,
                'partner_id': partner_id,
                'ended_by': user_id,
                'end_reason': reason,
                'duration_seconds': int(duration),
                'message_count': session.message_count,
                'game_played': session.game_active,
                'session': {
                    'user1_id': session.user1_id,
                    'user2_id': session.user2_id,
                    'created_at': session.created_at.isoformat(),
                    'ended_at': now.isoformat()
                }
            }
            
            # Clean up session
            del self.active_sessions[session_id]
            
            # Clean up user mappings
            if session.user1_id in self.user_sessions:
                del self.user_sessions[session.user1_id]
            if session.user2_id in self.user_sessions:
                del self.user_sessions[session.user2_id]
            
            # Clean up socket mappings
            if session.user1_socket in self.socket_users:
                del self.socket_users[session.user1_socket]
            if session.user2_socket in self.socket_users:
                del self.socket_users[session.user2_socket]
            
            logger.info(f"Session {session_id} ended: {reason} by {user_id}")
            
            return result
    
    def get_session(self, user_id: str) -> Optional[dict]:
        """Get user's active session data."""
        with self._lock:
            session_id = self.user_sessions.get(user_id)
            if not session_id:
                return None
            
            session = self.active_sessions.get(session_id)
            if not session:
                return None
            
            return {
                'session_id': session.session_id,
                'user1': session.user1_data,
                'user2': session.user2_data,
                'created_at': session.created_at.isoformat(),
                'game_active': session.game_active
            }
    
    def get_partner_socket(self, user_id: str) -> Optional[str]:
        """Get partner's socket ID for a user."""
        with self._lock:
            session_id = self.user_sessions.get(user_id)
            if not session_id:
                return None
            
            session = self.active_sessions.get(session_id)
            if not session:
                return None
            
            if session.user1_id == user_id:
                return session.user2_socket
            else:
                return session.user1_socket
    
    def update_socket_id(self, user_id: str, new_socket_id: str) -> None:
        """Transfer queue or match routing to the current socket."""
        with self._lock:
            session_id = self.user_sessions.get(user_id)
            if not session_id:
                if user_id in self.users_in_queue:
                    for queue in self.queues.values():
                        for entry in queue:
                            if entry.user_id == user_id:
                                self.socket_users.pop(entry.socket_id, None)
                                entry.socket_id = new_socket_id
                                self.socket_users[new_socket_id] = user_id
                                return
                return
            
            session = self.active_sessions.get(session_id)
            if not session:
                return
            
            # Update socket in session
            if session.user1_id == user_id:
                old_socket = session.user1_socket
                session.user1_socket = new_socket_id
                session.user1_data['socket_id'] = new_socket_id
            else:
                old_socket = session.user2_socket
                session.user2_socket = new_socket_id
                session.user2_data['socket_id'] = new_socket_id
            
            # Update socket mapping
            if old_socket in self.socket_users:
                del self.socket_users[old_socket]
            self.socket_users[new_socket_id] = user_id
    
    def record_message(self, user_id: str, *, expected_session_id: str) -> bool:
        """Count a confirmed message in the live session that accepted it."""
        with self._lock:
            session_id = self.user_sessions.get(user_id)
            if session_id != expected_session_id:
                return False
            
            session = self.active_sessions.get(session_id)
            if not session:
                return False
            
            session.message_count += 1
            return True
    
    def set_game_active(self, user_id: str, game_type: str) -> bool:
        """Set active game for a session."""
        with self._lock:
            session_id = self.user_sessions.get(user_id)
            if not session_id:
                return False
            
            session = self.active_sessions.get(session_id)
            if not session:
                return False
            
            session.game_active = game_type
            return True
    
    def get_queue_position(self, user_id: str) -> Optional[int]:
        """Get user's position in their queue."""
        with self._lock:
            for queue in self.queues.values():
                for i, entry in enumerate(queue):
                    if entry.user_id == user_id:
                        return i + 1
            return None
    
    def get_queue_stats(self) -> dict:
        """Get current queue statistics."""
        with self._lock:
            return {
                'male_queue': len(self.queues['male']),
                'female_queue': len(self.queues['female']),
                'any_queue': len(self.queues['any']),
                'total_waiting': len(self.users_in_queue),
                'active_sessions': len(self.active_sessions)
            }
    
    def is_user_in_queue(self, user_id: str) -> bool:
        """Check if user is in queue."""
        with self._lock:
            return user_id in self.users_in_queue
    
    def is_user_in_session(self, user_id: str) -> bool:
        """Check if user is in active session."""
        with self._lock:
            return user_id in self.user_sessions
    
    def get_partner_id(self, user_id: str) -> Optional[str]:
        """Get partner's user ID for a user in session."""
        with self._lock:
            session_id = self.user_sessions.get(user_id)
            if not session_id:
                return None
            
            session = self.active_sessions.get(session_id)
            if not session:
                return None
            
            if session.user1_id == user_id:
                return session.user2_id
            else:
                return session.user1_id
    
    def get_socket_id(self, user_id: str) -> Optional[str]:
        """Get socket ID for a user (from active session or queue)."""
        with self._lock:
            # First check active sessions
            session_id = self.user_sessions.get(user_id)
            if session_id:
                session = self.active_sessions.get(session_id)
                if session:
                    if session.user1_id == user_id:
                        return session.user1_socket
                    else:
                        return session.user2_socket
            
            # Check queue entries
            for queue in self.queues.values():
                for entry in queue:
                    if entry.user_id == user_id:
                        return entry.socket_id
            
            # Check socket_users mapping
            for socket_id, uid in self.socket_users.items():
                if uid == user_id:
                    return socket_id
            
            return None
    
    def cleanup_stale_entries(self, max_age_seconds: int = 300) -> int:
        """Remove entries that have been in queue too long (cleanup job)."""
        with self._lock:
            now = datetime.now(timezone.utc)
            removed = 0
            
            for queue in self.queues.values():
                stale = [
                    entry for entry in queue 
                    if (now - entry.joined_at).total_seconds() > max_age_seconds
                ]
                for entry in stale:
                    self._remove_entry_from_queue(entry)
                    removed += 1
            
            if removed > 0:
                logger.info(f"Cleaned up {removed} stale queue entries")
            
            return removed
    
    def force_cleanup_user(self, user_id: str) -> dict:
        """
        FORCE cleanup user from ALL states.
        Used to fix "already in session" bugs and ensure clean state.
        
        Returns: Dict with cleanup actions taken
        """
        with self._lock:
            actions = {
                'removed_from_queue': False,
                'ended_session': False,
                'cleaned_socket_mapping': False,
                'session_id': None,
                'partner_id': None
            }
            
            # 1. Remove from queue if present
            if user_id in self.users_in_queue:
                self._remove_from_queue_unsafe(user_id)
                actions['removed_from_queue'] = True
                logger.info(f"Force cleanup: removed {user_id} from queue")
            
            # 2. End any active session
            session_id = self.user_sessions.get(user_id)
            if session_id:
                actions['session_id'] = session_id
                session = self.active_sessions.get(session_id)
                
                if session:
                    # Get partner ID
                    if session.user1_id == user_id:
                        actions['partner_id'] = session.user2_id
                    else:
                        actions['partner_id'] = session.user1_id
                    
                    # Clean up session
                    del self.active_sessions[session_id]
                    
                    # Clean up BOTH user mappings
                    if session.user1_id in self.user_sessions:
                        del self.user_sessions[session.user1_id]
                    if session.user2_id in self.user_sessions:
                        del self.user_sessions[session.user2_id]
                    
                    # Clean up socket mappings
                    if session.user1_socket in self.socket_users:
                        del self.socket_users[session.user1_socket]
                    if session.user2_socket in self.socket_users:
                        del self.socket_users[session.user2_socket]
                    
                    actions['ended_session'] = True
                    logger.info(f"Force cleanup: ended session {session_id} for {user_id}")
                else:
                    # Orphaned mapping - clean it
                    del self.user_sessions[user_id]
                    actions['cleaned_socket_mapping'] = True
            
            # 3. Clean any orphaned socket mappings for this user
            sockets_to_remove = [
                sid for sid, uid in self.socket_users.items() 
                if uid == user_id
            ]
            for sid in sockets_to_remove:
                del self.socket_users[sid]
                actions['cleaned_socket_mapping'] = True
            
            return actions


# Global queue instance
matching_queue = MatchingQueue()

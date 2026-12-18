import asyncio
import os
import unicodedata
import re
import logging
from bisect import bisect_right
from collections import OrderedDict
from threading import Lock
from time import monotonic
from typing import Optional, Dict
from dotenv import load_dotenv
from openai import AsyncOpenAI
from services.chat_moderation import check_message, has_profanity

load_dotenv()

logger = logging.getLogger(__name__)

# Banned words/patterns (basic list - extend as needed)
BANNED_WORDS = [
    # Explicit content
    'porn', 'pornography', 'xxx', 'nude', 'nudes', 'naked',
    # Sexual terms: a message containing these is never shown to the partner.
    'sex', 'sexual', 'sexting', 'blowjob', 'handjob',
    # Spam patterns
    'click here', 'free money', 'make money fast', 'earn cash',
    # Contact info spam
    'whatsapp me', 'telegram me', 'add me on', 'my instagram',
]

SPAM_PATTERNS = [
    r'https?://\S+',  # URLs
    r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b',  # Emails
    r'(?<!\w)\+?[1-9]\d{6,14}(?!\w)',  # Phone-like numbers, not ages or scores
]

# High-specificity phrases can be rejected locally. Broader signals below
# only request a contextual review and never establish a violation alone.
DIRECT_VIOLATIONS = {
    'threat': re.compile(
        r"\b(?:i(?:'ll| will| am going to)|i'm going to|i'm gonna|gonna|going to|we will|we'll)\s+"
        r"(?:find you and |come and )?(?:kill you|stab you|shoot you|break your (?:arms?|legs?|neck))\b"
    r"|\b(?:kill yourself|kys)\b"
        r"|\b(?:tumhe|tumhein|tujhe|tumko|tujh ko)\s+(?:jaan se )?maar (?:dunga|doonga|dungi)\b"
    ),
    'sexual_harassment': re.compile(
        r"\b(?:send|show) (?:me )?(?:your )?(?:nudes|(?:explicit|nude|naked) (?:photos?|pics?|videos?))\b"
    ),
    'hate': re.compile(
        r"\b(?:religion|ethnicity|race|nationality)\b.{0,60}\b(?:subhuman|should be killed)\b"
    ),
}
REVIEW_SIGNAL = re.compile(
    r"\b(?:kill|hurt|harm|stab|shoot|beat up|choke|attack|murder|threaten|harass|harassing|"
    r"violent|bloodshed|torture|burn|slaughter|rape|assault|racist|inferior|"
    r"subhuman|vermin|exterminate|go die|deserve to die|worthless|idiots?|moron|loser|"
    r"explicit|sexual|sex|strip|intimate|undress|blackmail|private (?:pics?|photos?|videos?)|"
    r"bewakoof|bewaqoof|jahil|kameena|kamina|harami|gadha|pagal|maar|mar dunga|jaan se|"
    r"goli mar|khatam kar dunga|dhamki|nafrat|badtameez|bakwas|"
    r"nangi|nanga|gandi (?:pics?|photos?))\b"
    r"|\b(?:break|smash|cut) (?:your|his|her|their)\b"
    r"|\b(?:hate|death to|wipe out|banish) (?:all |every |your |those )?\w+"
)


def review_text(text: str) -> str:
    text = unicodedata.normalize('NFKC', text).casefold().replace('\u2019', "'")
    text = re.sub(r'[\u200b-\u200d\ufeff]', '', text)
    return re.sub(r"[^\w']+|_", ' ', text).strip()


# Explicit-content terms are confirmed violations. Spam terms are not.
EXPLICIT_WORDS = {'porn', 'pornography', 'xxx', 'nude', 'nudes', 'naked',
                  'sex', 'sexual', 'sexting', 'blowjob', 'handjob'}


class ModerationResult:
    def __init__(
        self,
        is_flagged: bool,
        reason: Optional[str] = None,
        confidence: float = 0.0,
        flagged_content: Optional[str] = None,
        action: str = "allow",  # allow, warn, block
        violation: Optional[str] = None  # confirmed safety category; drives enforcement
    ):
        self.is_flagged = is_flagged
        self.reason = reason
        self.confidence = confidence
        self.flagged_content = flagged_content
        self.action = action
        self.violation = violation
        self.filtered_text: Optional[str] = None

    def to_dict(self) -> Dict:
        return {
            "is_flagged": self.is_flagged,
            "reason": self.reason,
            "confidence": self.confidence,
            "flagged_content": self.flagged_content,
            "action": self.action
        }


class RuleBasedModeration:
    """Simple rule-based content moderation"""
    
    @staticmethod
    def check_banned_words(text: str) -> ModerationResult:
        """Check for banned words"""
        text_lower = text.lower()
        
        for word in BANNED_WORDS:
            if re.search(r'\b' + re.escape(word) + r'\b', text_lower):
                return ModerationResult(
                    is_flagged=True,
                    reason="banned_word",
                    confidence=1.0,
                    flagged_content=word,
                    action="block",
                    violation="sexual_content" if word in EXPLICIT_WORDS else None
                )
        
        return ModerationResult(is_flagged=False)
    
    @staticmethod
    def check_spam_patterns(text: str) -> ModerationResult:
        """Check for spam patterns like URLs, emails, phone numbers"""
        for pattern in SPAM_PATTERNS:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                return ModerationResult(
                    is_flagged=True,
                    reason="spam_pattern",
                    confidence=0.9,
                    flagged_content=match.group(),
                    action="warn"
                )
        
        return ModerationResult(is_flagged=False)
    
    @staticmethod
    def check_repetition(text: str) -> ModerationResult:
        """Check for excessive character repetition (spam indicator)"""
        # Check for same character repeated 5+ times
        if re.search(r'(.)\1{4,}', text):
            return ModerationResult(
                is_flagged=True,
                reason="excessive_repetition",
                confidence=0.7,
                flagged_content="Character spam detected",
                action="warn"
            )
        
        return ModerationResult(is_flagged=False)
    
    @staticmethod
    def check_caps_ratio(text: str) -> ModerationResult:
        """Check for excessive CAPS (shouting)"""
        if len(text) < 10:
            return ModerationResult(is_flagged=False)
        
        letters = [c for c in text if c.isalpha()]
        if not letters:
            return ModerationResult(is_flagged=False)
        
        caps_ratio = sum(1 for c in letters if c.isupper()) / len(letters)
        
        if caps_ratio > 0.7:
            return ModerationResult(
                is_flagged=True,
                reason="excessive_caps",
                confidence=0.6,
                flagged_content="Too many capital letters",
                action="warn"
            )
        
        return ModerationResult(is_flagged=False)


MODERATION_MODEL = "omni-moderation-latest"
AI_TIMEOUT_SECONDS = 6
# Confirmed-violation categories from the Phase 2 plan (sexual, harassment, hate, violence).
VIOLATION_FIELDS = (
    'sexual', 'sexual_minors', 'harassment', 'harassment_threatening',
    'hate', 'hate_threatening', 'violence', 'violence_graphic',
)


class AIModeration:
    """Text moderation through OpenAI's free moderation endpoint.

    Disabled (and inert) when OPENAI_API_KEY is not set. Callers treat a disabled
    check as 'no AI signal' and rely on the rule-based checks.
    """

    def __init__(self):
        self.api_key = os.environ.get("OPENAI_API_KEY")
        self.enabled = bool(self.api_key)
        self._client = (
            AsyncOpenAI(api_key=self.api_key, timeout=AI_TIMEOUT_SECONDS, max_retries=0)
            if self.enabled else None
        )

    async def moderate(self, text: str) -> ModerationResult:
        if not self.enabled:
            return ModerationResult(is_flagged=False, reason="ai_disabled")

        try:
            response = await asyncio.wait_for(
                self._client.moderations.create(model=MODERATION_MODEL, input=text),
                timeout=AI_TIMEOUT_SECONDS + 2,
            )
            result = response.results[0]
            if not result.flagged:
                return ModerationResult(is_flagged=False)
            categories = result.categories.model_dump()
            hits = [name for name, hit in categories.items() if hit is True]
            violation = next((name for name in VIOLATION_FIELDS if name in hits), None)
            if violation:
                return ModerationResult(
                    True, reason=violation, confidence=1.0, action="block", violation=violation
                )
            # Flagged for a category outside the confirmed list (for example self-harm): advisory only.
            return ModerationResult(True, reason=hits[0] if hits else "other", action="warn")
        except Exception as e:
            logger.error("AI moderation unavailable (%s)", type(e).__name__)
            return ModerationResult(is_flagged=False, reason="ai_error")


class ContentModerator:
    """Combined moderation service"""

    # A process has no shared rate state. Refuse new entries at capacity
    # instead of evicting an actor whose window still applies.
    def __init__(self, *, max_messages: int = 10, window_seconds: int = 60, max_actors: int = 8192):
        if min(max_messages, window_seconds, max_actors) <= 0:
            raise ValueError("Moderation rate limits must be positive")
        self.rule_based = RuleBasedModeration()
        self.ai_moderation = AIModeration()
        self._max_messages = max_messages
        self._window_seconds = window_seconds
        self._max_actors = max_actors
        self._recent_attempts: OrderedDict[str, list[float]] = OrderedDict()
        self._rate_lock = Lock()

    def check_rate_limit(self, user_id: str) -> ModerationResult:
        """Apply the rolling limit, including attempts that were denied."""
        with self._rate_lock:
            now = monotonic()
            cutoff = now - self._window_seconds
            # Reclaim oldest idle actors in bounded batches after an idle period.
            for _ in range(64):
                oldest = next(iter(self._recent_attempts.values()), None)
                if oldest is None or oldest[-1] > cutoff:
                    break
                self._recent_attempts.popitem(last=False)

            attempts = self._recent_attempts.get(user_id)
            if attempts is None and len(self._recent_attempts) < self._max_actors:
                attempts = self._recent_attempts[user_id] = []
            limited = True
            if attempts is not None:
                del attempts[:bisect_right(attempts, cutoff)]
                limited = len(attempts) == self._max_messages
                # Older attempts expire before the latest N. Keeping those N
                # preserves every future admission decision for this actor.
                if limited:
                    del attempts[0]
                attempts.append(now)
                self._recent_attempts.move_to_end(user_id)

        if limited:
            return ModerationResult(
                is_flagged=True,
                reason="rate_limit",
                confidence=1.0,
                flagged_content=f"Too many messages ({self._max_messages} per {self._window_seconds}s)",
                action="block"
            )

        return ModerationResult(is_flagged=False)
    
    async def moderate(self, text: str, user_id: str, use_ai: bool = False) -> ModerationResult:
        """Full moderation pipeline"""
        
        # 1. Rate limiting
        rate_result = self.check_rate_limit(user_id)
        if rate_result.is_flagged:
            return rate_result
        
        normalized = review_text(text)
        for reason, pattern in DIRECT_VIOLATIONS.items():
            if pattern.search(normalized):
                return ModerationResult(True, reason=reason, action="block", violation=reason)

        # Check original text before masking. Never send a masked substitute to AI.
        banned = self.rule_based.check_banned_words(normalized)
        if banned.is_flagged:
            return banned

        clean, filtered, filter_reason = check_message(text)
        checks = [
            self.rule_based.check_spam_patterns(text),
            self.rule_based.check_repetition(text),
            self.rule_based.check_caps_ratio(text),
        ]
        warning = next((r for r in checks if r.is_flagged), None)
        if not clean:
            warning = ModerationResult(True, reason=filter_reason, action="warn")

        # Keep the existing long-message review and add short contextual signals.
        needs_review = warning or REVIEW_SIGNAL.search(normalized) or len(text) > 100
        if use_ai and needs_review:
            ai_result = await self.ai_moderation.moderate(text)
            if not ai_result.is_flagged and ai_result.reason == "ai_error":  # fail closed on outage only
                return ModerationResult(False, reason="moderation_unavailable", action="retry")
            if ai_result.is_flagged:
                if ai_result.action == "block":
                    return ai_result
                warning = ai_result

        result = warning or ModerationResult(False)
        if not clean:
            result.filtered_text = filtered
        if has_profanity(text):
            result.violation = "profanity"
        return result


# Global instance
content_moderator = ContentModerator()

"""
Chat Moderation Service - Filter offensive and inappropriate content
"""
import re
from typing import Optional, Tuple

# Offensive words list (basic - can be expanded)
OFFENSIVE_WORDS = {
    # Profanity
    'fuck', 'shit', 'ass', 'damn', 'bitch', 'bastard', 'crap', 'piss',
    'dick', 'cock', 'pussy', 'cunt', 'whore', 'slut', 'fag', 'faggot',
    # Racial slurs
    'nigger', 'nigga', 'chink', 'spic', 'wetback', 'kike',
    # Other offensive
    'retard', 'rape', 'kill yourself', 'kys', 'nazi',
    # Spam patterns
    'buy now', 'click here', 'free money', 'make money fast',
}

# Variations and leetspeak patterns
LEETSPEAK_MAP = {
    '@': 'a', '4': 'a', '3': 'e', '1': 'i', '!': 'i', '0': 'o',
    '$': 's', '5': 's', '7': 't', '+': 't'
}

# Match complete terms, including spaced-out letters and common substitutions.
# Using the original spans lets us mask every match without changing other text.
def _term_pattern(term: str) -> str:
    aliases = {}
    for symbol, letter in LEETSPEAK_MAP.items():
        aliases[letter] = aliases.get(letter, '') + symbol
    letters = (r'[' + re.escape(c + aliases.get(c, '')) + r']+'
               for c in term if c != ' ')
    return r'[\s._-]*'.join(letters)


SPAM_WORDS = {'buy now', 'click here', 'free money', 'make money fast'}
PROFANITY_WORDS = OFFENSIVE_WORDS - SPAM_WORDS


def _compile_terms(words) -> re.Pattern:
    return re.compile(
        r'(?<!\w)(?:' + '|'.join(_term_pattern(w) for w in sorted(words, key=len, reverse=True))
        + r')(?!\w)', re.IGNORECASE
    )


_OFFENSIVE = _compile_terms(OFFENSIVE_WORDS)
_PROFANITY = _compile_terms(PROFANITY_WORDS)
_LINK = re.compile(r'https?://\S+|www\.\S+', re.IGNORECASE)


def has_profanity(message: str) -> bool:
    """Violation check on the original text. Spam terms are excluded on purpose."""
    return bool(message) and _PROFANITY.search(message) is not None


def check_message(message: str) -> Tuple[bool, str, Optional[str]]:
    """Prepare the delivery copy. Classification always uses the original input."""
    if not message or not message.strip():
        return True, message, None
    filtered, links = _LINK.subn('[link removed]', message)
    filtered, matches = _OFFENSIVE.subn(lambda match: '*' * len(match[0]), filtered)
    if matches:
        return False, filtered, "Contains inappropriate language"
    if links:
        return False, filtered, "Contains links"
    return True, message, None


def filter_message(message: str) -> str:
    """Filter message and return cleaned version"""
    is_clean, filtered, reason = check_message(message)
    return filtered

def is_message_allowed(message: str) -> Tuple[bool, Optional[str]]:
    """Check if message is allowed to be sent"""
    is_clean, filtered, reason = check_message(message)
    return is_clean, reason

from concurrent.futures import ThreadPoolExecutor
from random import Random
from unittest.mock import AsyncMock

import pytest

from services import moderation_service


pytestmark = pytest.mark.unit


@pytest.fixture
def clock(monkeypatch):
    time = [0.0]
    monkeypatch.setattr(moderation_service, 'monotonic', lambda: time[0])
    return time


def test_sliding_window_matches_full_attempt_history(clock):
    moderator = moderation_service.ContentModerator()
    full_history = []
    time_steps = Random(2026)

    for _ in range(2000):
        clock[0] += time_steps.choice([0.0, 0.25, 1.0, 10.0, 59.0, 60.0])
        full_history = [stamp for stamp in full_history if stamp > clock[0] - 60]
        full_history.append(clock[0])
        result = moderator.check_rate_limit('actor')
        assert result.is_flagged == (len(full_history) > 10)
        if result.is_flagged:
            assert (result.reason, result.action, result.confidence) == ('rate_limit', 'block', 1.0)
        assert moderator._recent_attempts['actor'] == full_history[-10:]


def test_sustained_denials_keep_window_without_retaining_all_attempts(clock):
    moderator = moderation_service.ContentModerator()
    assert [moderator.check_rate_limit('actor').is_flagged for _ in range(10)] == [False] * 10
    for _ in range(300):
        clock[0] += 1
        assert moderator.check_rate_limit('actor').is_flagged
    assert len(moderator._recent_attempts['actor']) == 10
    clock[0] += 59
    assert not moderator.check_rate_limit('actor').is_flagged


def test_capacity_denies_new_actors_without_forgetting_tracked_windows(clock):
    moderator = moderation_service.ContentModerator(max_messages=2, window_seconds=10, max_actors=2)
    for actor in ('a', 'b'):
        assert not moderator.check_rate_limit(actor).is_flagged
        assert not moderator.check_rate_limit(actor).is_flagged
    clock[0] = 3.0
    for _ in range(100):
        assert moderator.check_rate_limit('new').is_flagged
        assert moderator.check_rate_limit('a').is_flagged
    assert set(moderator._recent_attempts) == {'a', 'b'}
    clock[0] = 10.0
    assert not moderator.check_rate_limit('new').is_flagged
    assert moderator.check_rate_limit('a').is_flagged
    assert set(moderator._recent_attempts) == {'new', 'a'}


def test_expired_idle_actors_are_reclaimed_in_bounded_batches(clock):
    moderator = moderation_service.ContentModerator(max_actors=130)
    for i in range(130):
        assert not moderator.check_rate_limit(str(i)).is_flagged
    clock[0] = 60.0
    for remaining in (67, 3, 1):
        assert not moderator.check_rate_limit('probe').is_flagged
        assert len(moderator._recent_attempts) == remaining


def test_concurrent_checks_admit_only_the_limit(clock):
    moderator = moderation_service.ContentModerator()
    with ThreadPoolExecutor(max_workers=8) as workers:
        blocked = list(workers.map(lambda _: moderator.check_rate_limit('actor').is_flagged, range(100)))
    assert blocked.count(False) == 10
    assert len(moderator._recent_attempts['actor']) == 10


@pytest.mark.asyncio
async def test_rate_denials_still_short_circuit_content_rules_and_provider(clock, monkeypatch):
    moderator = moderation_service.ContentModerator(max_messages=1)
    provider = AsyncMock(return_value=moderation_service.ModerationResult(False))
    monkeypatch.setattr(moderator.ai_moderation, 'moderate', provider)
    assert not (await moderator.moderate('Hello there', 'actor', use_ai=True)).is_flagged
    result = await moderator.moderate('Another message ' * 20, 'actor', use_ai=True)
    assert (result.reason, result.action) == ('rate_limit', 'block')
    provider.assert_not_awaited()

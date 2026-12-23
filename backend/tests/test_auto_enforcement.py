from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from models.admin_log import AdminActionType
from services import ban_service, moderation_enforcement
from services.chat_moderation import has_profanity
from services.moderation_service import ContentModerator, ModerationResult


pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _collection(account, matched=1):
    return SimpleNamespace(
        find_one=AsyncMock(return_value=account),
        update_one=AsyncMock(return_value=SimpleNamespace(matched_count=matched)),
    )


# --- Confirmed-violation classification -------------------------------------

@pytest.mark.parametrize('text', ['you are a bitch', 'what the fuck'])
def test_profanity_is_a_violation(text):
    assert has_profanity(text)


@pytest.mark.parametrize('text', ['buy now', 'click here for prizes', 'I am 23 years old'])
def test_spam_and_ordinary_text_are_not_profanity(text):
    assert not has_profanity(text)


@pytest.mark.parametrize('text,violation', [
    ("I'll kill you", 'threat'),
    ('send me nudes', 'sexual_harassment'),
    ('nude pics please', 'sexual_content'),
    ('you are a bitch', 'profanity'),
])
async def test_confirmed_categories_carry_a_violation(text, violation):
    result = await ContentModerator().moderate(text, 'actor', use_ai=False)
    assert result.violation == violation


@pytest.mark.parametrize('text', [
    'visit https://example.org',
    'NICE GAME EVERYONE',
    'my score is 100',
])
async def test_spam_and_caps_are_warnings_not_violations(text):
    result = await ContentModerator().moderate(text, 'actor', use_ai=False)
    assert result.violation is None


async def test_ai_block_is_a_violation_but_ai_warn_is_not():
    text = 'synthetic message that needs review ' * 4

    blocking = ContentModerator()
    blocking.ai_moderation.enabled = True
    blocking.ai_moderation.moderate = AsyncMock(
        return_value=ModerationResult(True, 'threat', 0.95, action='block', violation='threat')
    )
    blocked = await blocking.moderate(text, 'actor-a', use_ai=True)
    assert blocked.violation == 'threat'

    warning = ContentModerator()
    warning.ai_moderation.enabled = True
    warning.ai_moderation.moderate = AsyncMock(
        return_value=ModerationResult(True, 'harassment', 0.6, action='warn')
    )
    warned = await warning.moderate(text, 'actor-b', use_ai=True)
    assert warned.action == 'warn'
    assert warned.violation is None


# --- Suspension helper --------------------------------------------------------

async def test_violation_suspends_for_ten_minutes(monkeypatch):
    apply = AsyncMock(return_value='2999-01-01T00:10:00+00:00')
    log = AsyncMock()
    push = AsyncMock()
    monkeypatch.setattr(ban_service.ban_service, 'apply_suspension', apply)
    monkeypatch.setattr(moderation_enforcement.AdminLogService, 'log_action', log)
    monkeypatch.setattr(moderation_enforcement.push_service, 'send_push', push)

    expiry = await moderation_enforcement.suspend_for_violation('user-1', False, 'threat')

    assert expiry == '2999-01-01T00:10:00+00:00'
    args, kwargs = apply.await_args
    assert args[:2] == ('user-1', 10)
    assert kwargs == {'is_guest': False}
    assert log.await_args.kwargs['details']['trigger'] == 'confirmed_violation'
    assert push.await_args.args[0] == 'user-1'


async def test_no_push_is_sent_when_the_ban_service_applies_nothing(monkeypatch):
    monkeypatch.setattr(ban_service.ban_service, 'apply_suspension', AsyncMock(return_value=None))
    monkeypatch.setattr(moderation_enforcement.AdminLogService, 'log_action', AsyncMock())
    push = AsyncMock()
    monkeypatch.setattr(moderation_enforcement.push_service, 'send_push', push)

    expiry = await moderation_enforcement.suspend_for_violation('user-1', False, 'threat')

    assert expiry is None
    push.assert_not_awaited()


def _warning_count(count):
    return SimpleNamespace(count_documents=AsyncMock(return_value=count))


async def test_first_two_text_violations_are_warnings(monkeypatch):
    for prior in (0, 1):
        log = AsyncMock()
        apply = AsyncMock()
        push = AsyncMock()
        monkeypatch.setattr(moderation_enforcement.AdminLogService, 'get_collection', lambda p=prior: _warning_count(p))
        monkeypatch.setattr(moderation_enforcement.AdminLogService, 'log_action', log)
        monkeypatch.setattr(ban_service.ban_service, 'apply_suspension', apply)
        monkeypatch.setattr(moderation_enforcement.push_service, 'send_push', push)

        action, expiry, issued = await moderation_enforcement.handle_text_violation('user-1', False, 'threat')

        assert (action, expiry, issued) == (moderation_enforcement.ACTION_WARNING, None, prior + 1)
        apply.assert_not_awaited()
        assert log.await_args.kwargs['action_type'] == AdminActionType.AUTO_WARNING
        assert log.await_args.kwargs['details']['trigger'] == 'text_violation'
        push.assert_awaited_once()
        assert push.await_args.args[0] == 'user-1'


async def test_third_text_violation_suspends_for_ten_minutes(monkeypatch):
    apply = AsyncMock(return_value='2999-01-01T00:10:00+00:00')
    log = AsyncMock()
    monkeypatch.setattr(moderation_enforcement.AdminLogService, 'get_collection', lambda: _warning_count(2))
    monkeypatch.setattr(moderation_enforcement.AdminLogService, 'log_action', log)
    monkeypatch.setattr(ban_service.ban_service, 'apply_suspension', apply)

    action, expiry, issued = await moderation_enforcement.handle_text_violation('user-1', True, 'sexual_content')

    assert (action, expiry, issued) == (moderation_enforcement.ACTION_SUSPENDED, '2999-01-01T00:10:00+00:00', 3)
    assert apply.await_args.args[:2] == ('user-1', 10)
    assert apply.await_args.kwargs == {'is_guest': True}
    assert log.await_args.kwargs['details']['trigger'] == 'confirmed_violation'


async def test_suspension_never_shortens_a_longer_ban(monkeypatch):
    now = datetime.now(timezone.utc)
    longer = (now + timedelta(days=3)).isoformat()
    collection = _collection({'is_banned': True, 'ban_expires_at': longer})
    monkeypatch.setattr(ban_service, 'get_users_collection', lambda: collection)

    expiry = await ban_service.BanService.apply_suspension('user-1', 10, 'violation')

    assert expiry == longer
    collection.update_one.assert_not_awaited()


async def test_suspension_keeps_permanent_ban(monkeypatch):
    collection = _collection({'is_banned': True, 'ban_expires_at': None})
    monkeypatch.setattr(ban_service, 'get_users_collection', lambda: collection)
    assert await ban_service.BanService.apply_suspension('user-1', 10, 'violation') is None
    collection.update_one.assert_not_awaited()


async def test_suspension_sets_expiry_with_compare_and_set(monkeypatch):
    collection = _collection({'is_banned': False})
    monkeypatch.setattr(ban_service, 'get_users_collection', lambda: collection)

    before = datetime.now(timezone.utc)
    expiry = await ban_service.BanService.apply_suspension('user-1', 10, 'violation')

    filt, update = collection.update_one.await_args.args
    assert filt == {'user_id': 'user-1', 'is_banned': {'$ne': True}, 'ban_expires_at': None}
    assert update['$set']['is_banned'] is True
    elapsed = datetime.fromisoformat(expiry) - before
    assert timedelta(minutes=9, seconds=59) < elapsed < timedelta(minutes=10, seconds=5)


async def test_suspension_retries_when_state_changed_concurrently(monkeypatch):
    collection = SimpleNamespace(
        find_one=AsyncMock(return_value={'is_banned': False}),
        update_one=AsyncMock(side_effect=[SimpleNamespace(matched_count=0),
                                          SimpleNamespace(matched_count=1)]),
    )
    monkeypatch.setattr(ban_service, 'get_users_collection', lambda: collection)
    assert await ban_service.BanService.apply_suspension('user-1', 10, 'violation') is not None
    assert collection.update_one.await_count == 2


# --- Report threshold (Rule B) ------------------------------------------------

@pytest.mark.parametrize('count,applied', [(9, False), (10, True), (11, False)])
async def test_report_threshold_fires_only_on_exactly_ten(monkeypatch, count, applied):
    monkeypatch.setattr(moderation_enforcement, 'count_recent_reports', AsyncMock(return_value=count))
    apply = AsyncMock(return_value='2999-01-01T00:30:00+00:00')
    push = AsyncMock()
    monkeypatch.setattr(ban_service.ban_service, 'apply_suspension', apply)
    monkeypatch.setattr(moderation_enforcement.AdminLogService, 'log_action', AsyncMock())
    monkeypatch.setattr(moderation_enforcement, 'notify_active_user', AsyncMock())
    monkeypatch.setattr(moderation_enforcement.push_service, 'send_push', push)

    await moderation_enforcement.apply_report_threshold('target', False)

    assert apply.await_count == (1 if applied else 0)
    if applied:
        assert apply.await_args.args[1] == 30
    assert push.await_count == (1 if applied else 0)


async def test_report_window_query_and_thirty_minute_suspension(monkeypatch):
    count_docs = AsyncMock(return_value=10)
    monkeypatch.setattr(moderation_enforcement, 'get_reports_collection',
                        lambda: SimpleNamespace(count_documents=count_docs))
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)

    assert await moderation_enforcement.count_recent_reports('target', now) == 10
    query = count_docs.await_args.args[0]
    assert query['reported_id'] == 'target'
    assert query['created_at'] == {'$gte': (now - timedelta(hours=2)).isoformat()}

    apply = AsyncMock(return_value='2999-01-01T00:30:00+00:00')
    monkeypatch.setattr(ban_service.ban_service, 'apply_suspension', apply)
    monkeypatch.setattr(moderation_enforcement.AdminLogService, 'log_action', AsyncMock())
    await moderation_enforcement.suspend_for_report_threshold('target', True, 10)
    assert apply.await_args.args[1] == 30
    assert apply.await_args.kwargs == {'is_guest': True}


async def test_report_threshold_warns_and_disconnects_connected_user(monkeypatch):
    apply = AsyncMock(return_value='2999-01-01T00:30:00+00:00')
    notify = AsyncMock()
    monkeypatch.setattr(ban_service.ban_service, 'apply_suspension', apply)
    monkeypatch.setattr(moderation_enforcement.AdminLogService, 'log_action', AsyncMock())
    monkeypatch.setattr(moderation_enforcement, 'notify_active_user', notify)

    await moderation_enforcement.suspend_for_report_threshold('target', False, 10)

    args, kwargs = notify.await_args
    assert args[:2] == ('target', 'user_banned')
    assert args[2]['expires_at'] == '2999-01-01T00:30:00+00:00'
    assert args[2]['reason'].startswith('Warning:')
    assert kwargs == {'disconnect': True}


async def test_report_threshold_does_not_notify_when_nothing_applied(monkeypatch):
    notify = AsyncMock()
    monkeypatch.setattr(ban_service.ban_service, 'apply_suspension', AsyncMock(return_value=None))
    monkeypatch.setattr(moderation_enforcement.AdminLogService, 'log_action', AsyncMock())
    monkeypatch.setattr(moderation_enforcement, 'notify_active_user', notify)

    await moderation_enforcement.suspend_for_report_threshold('target', False, 10)

    notify.assert_not_awaited()


async def test_notifier_is_a_no_op_until_socket_layer_registers(monkeypatch):
    from services import user_notifier

    monkeypatch.setattr(user_notifier, '_notifier', None)
    await user_notifier.notify_active_user('user-1', 'user_banned', {}, disconnect=True)

    sender = AsyncMock()
    monkeypatch.setattr(user_notifier, '_notifier', sender)
    await user_notifier.notify_active_user('user-1', 'user_banned', {'a': 1}, disconnect=True)
    sender.assert_awaited_once_with('user-1', 'user_banned', {'a': 1}, True)

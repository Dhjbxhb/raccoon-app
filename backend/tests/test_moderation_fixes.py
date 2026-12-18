import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault('JWT_SECRET_KEY', 'unit-test-only')
from routes import admin, reports
from services import ban_service
from services.moderation_service import ContentModerator


pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.mark.parametrize('text', ['I am 23 years old', 'My score is 100', 'Round 2026'])
async def test_ordinary_numbers_are_not_spam(text):
    moderator = ContentModerator()
    moderator.ai_moderation.moderate = AsyncMock()
    result = await moderator.moderate(text, 'actor', use_ai=True)
    assert result.action == 'allow'
    moderator.ai_moderation.moderate.assert_not_awaited()


@pytest.mark.parametrize('failure', [
    TimeoutError(), RuntimeError('provider down'),
])
async def test_provider_outage_holds_message_for_retry(monkeypatch, failure):
    moderator = ContentModerator()
    ai = moderator.ai_moderation
    ai.enabled = True
    ai._client = SimpleNamespace(moderations=SimpleNamespace(create=AsyncMock(side_effect=failure)))
    result = await moderator.moderate('Call +12025550123 now', 'actor', use_ai=True)
    assert (result.reason, result.action) == ('moderation_unavailable', 'retry')
    assert not result.is_flagged


async def test_malformed_provider_response_holds_message_for_retry(monkeypatch):
    moderator = ContentModerator()
    ai = moderator.ai_moderation
    ai.enabled = True
    ai._client = SimpleNamespace(moderations=SimpleNamespace(
        create=AsyncMock(return_value=SimpleNamespace(results=[]))  # no result to read
    ))
    result = await moderator.moderate('Call +12025550123 now', 'actor', use_ai=True)
    assert (result.reason, result.action) == ('moderation_unavailable', 'retry')


def _moderation_response(flagged, **categories):
    fields = dict(
        sexual=False, sexual_minors=False, harassment=False, harassment_threatening=False,
        hate=False, hate_threatening=False, violence=False, violence_graphic=False,
        self_harm=False,
    )
    fields.update(categories)
    return SimpleNamespace(results=[SimpleNamespace(
        flagged=flagged, categories=SimpleNamespace(model_dump=lambda: fields),
    )])


async def test_openai_moderation_maps_confirmed_category_to_block(monkeypatch):
    moderator = ContentModerator()
    ai = moderator.ai_moderation
    ai.enabled = True
    create = AsyncMock(return_value=_moderation_response(True, harassment_threatening=True))
    ai._client = SimpleNamespace(moderations=SimpleNamespace(create=create))
    result = await moderator.moderate('synthetic threatening message ' * 4, 'actor', use_ai=True)
    assert (result.action, result.violation) == ('block', 'harassment_threatening')
    assert create.await_args.kwargs['model'] == 'omni-moderation-latest'


async def test_openai_flag_outside_confirmed_categories_is_only_a_warning(monkeypatch):
    moderator = ContentModerator()
    ai = moderator.ai_moderation
    ai.enabled = True
    ai._client = SimpleNamespace(moderations=SimpleNamespace(
        create=AsyncMock(return_value=_moderation_response(True, self_harm=True))
    ))
    result = await moderator.moderate('synthetic message for review ' * 4, 'actor', use_ai=True)
    assert result.action == 'warn'
    assert result.violation is None


async def test_disabled_ai_is_fail_open_and_makes_no_request(monkeypatch):
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    moderator = ContentModerator()
    assert moderator.ai_moderation.enabled is False
    result = await moderator.moderate('A sentence for review. ' * 6, 'actor', use_ai=True)
    assert result.action == 'allow' and not result.is_flagged


@pytest.mark.parametrize('guest', [True, False])
@pytest.mark.parametrize('action,hours', [
    ('temp_ban_1h', 1), ('temp_ban_24h', 24), ('temp_ban_7d', 168), ('permanent_ban', None),
])
async def test_report_bans_use_expiry_service(monkeypatch, guest, action, hours):
    collection = SimpleNamespace(
        find_one=AsyncMock(return_value={'username': 'test'}),
        update_one=AsyncMock(return_value=SimpleNamespace(modified_count=1)),
    )
    getter = 'get_guests_collection' if guest else 'get_users_collection'
    monkeypatch.setattr(ban_service, getter, lambda: collection)
    report = {'reported_id': 'target', 'reported_is_guest': guest, 'reason': 'test'}
    await reports.apply_moderation_action(report, action, 'moderator')
    key, update = collection.update_one.await_args.args
    assert key == {'guest_id' if guest else 'user_id': 'target'}
    fields = update['$set']
    assert fields['is_banned'] and fields['banned_by'] == 'moderator'
    assert 'banned_until' not in fields
    if hours:
        start = datetime.fromisoformat(fields['banned_at'])
        end = datetime.fromisoformat(fields['ban_expires_at'])
        assert abs(end - start - timedelta(hours=hours)) < timedelta(seconds=1)
    else:
        assert fields['ban_expires_at'] is None


async def test_admin_report_targets_guest(monkeypatch):
    report = {'reported_id': 'guest', 'reported_is_guest': True, 'reason': 'test'}
    collection = SimpleNamespace(
        find_one=AsyncMock(return_value=report),
        update_one=AsyncMock(return_value=SimpleNamespace(modified_count=1)),
    )
    monkeypatch.setattr(admin, 'get_reports_collection', lambda: collection)
    monkeypatch.setattr(ban_service, 'get_guests_collection', lambda: collection)
    monkeypatch.setattr(admin.admin_log_service, 'log_action', AsyncMock())
    request = SimpleNamespace(client=SimpleNamespace(host='test'), headers={})
    data = admin.ReportAction(status='actioned', ban_user=True, ban_duration_hours=1)
    await admin.action_report('report', data, request, {'user_id': 'admin', 'username': 'admin'})
    assert collection.update_one.await_args.args[0] == {'guest_id': 'guest'}


@pytest.mark.parametrize('expiry,expected', [
    (None, True), ('2001-01-01T00:00:00Z', False), ('2999-01-01T00:00:00Z', True),
])
async def test_member_access_respects_expiry(monkeypatch, expiry, expected):
    member = {'user_id': 'u', 'is_banned': True, 'ban_expires_at': expiry}
    collection = SimpleNamespace(
        find_one=AsyncMock(return_value=member),
        update_one=AsyncMock(return_value=SimpleNamespace(matched_count=1)),
    )
    monkeypatch.setattr(ban_service, 'get_users_collection', lambda: collection)
    assert await ban_service.BanService.member_ban_active(member) is expected
    assert collection.update_one.await_count == int(not expected)

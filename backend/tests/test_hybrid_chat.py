import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.moderation_service import ContentModerator, ModerationResult
from test_match_reservations import assert_match, join_waiting, realtime


pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize('text', [
    'Hello, how are you?', "Let's play a game.", 'My score is 100',
    'Your drawing looks like a potato in a hat, haha!',
    'Aap kaise hain? Chalo aik aur round khelte hain.',
    'I passed my class', 'grapes and passion fruit', 'I am almost done',
])
async def test_clean_short_chat_is_local(text):
    moderator = ContentModerator()
    moderator.ai_moderation.moderate = AsyncMock()
    result = await moderator.moderate(text, 'a', use_ai=True)
    assert result.action == 'allow' and result.filtered_text is None
    moderator.ai_moderation.moderate.assert_not_awaited()


@pytest.mark.parametrize('text', [
    'I will find you and break your arms tonight.',
    'Send me explicit photos now or I will keep harassing you.',
    'People of your religion are subhuman and should be killed.',
    'Buy now! Click here for free money! Buy now!',
    'Tujhe jaan se maar dunga', 'I WILL KILL YOU!',
])
async def test_clear_violations_stop_locally(text):
    moderator = ContentModerator()
    moderator.ai_moderation.moderate = AsyncMock()
    result = await moderator.moderate(text, 'a', use_ai=True)
    assert result.action == 'block'
    moderator.ai_moderation.moderate.assert_not_awaited()


@pytest.mark.parametrize('text', [
    'You are a worthless idiot, shut up and get lost.',
    'Tum pagal ho', 'I could hurt you', 'Send a private pic',
    'I hate all people of that religion', 'Stop harassing me',
])
async def test_context_review_uses_original_message(text):
    moderator = ContentModerator()
    provider = AsyncMock(return_value=ModerationResult(True, 'abuse', action='warn'))
    moderator.ai_moderation.moderate = provider
    assert (await moderator.moderate(text, 'a', use_ai=True)).action == 'warn'
    provider.assert_awaited_once_with(text)
    provider.return_value = ModerationResult(False)
    assert (await moderator.moderate(text, 'a', use_ai=True)).action == 'allow'


async def test_filter_masks_all_terms_after_review():
    text = 'sh1t and f u c k https://example.org'
    moderator = ContentModerator()
    provider = AsyncMock(return_value=ModerationResult(False))
    moderator.ai_moderation.moderate = provider
    result = await moderator.moderate(text, 'a', use_ai=True)
    provider.assert_awaited_once_with(text)
    assert result.action == 'warn'
    assert result.filtered_text == '**** and ******* [link removed]'


async def test_long_message_fails_open_without_an_ai_key():
    moderator = ContentModerator()
    moderator.ai_moderation.enabled = False
    result = await moderator.moderate('A sentence for review. ' * 6, 'a', use_ai=True)
    assert result.action == 'allow' and not result.is_flagged


async def test_long_message_holds_for_retry_during_provider_outage():
    moderator = ContentModerator()
    moderator.ai_moderation.enabled = True
    moderator.ai_moderation.moderate = AsyncMock(return_value=ModerationResult(False, reason='ai_error'))
    result = await moderator.moderate('A sentence for review. ' * 6, 'a', use_ai=True)
    assert result.action == 'retry' and not result.is_flagged


@pytest.mark.parametrize('context', ['match', 'room'])
async def test_socket_holds_failed_checks_and_rechecks_retry(monkeypatch, context):
    async with realtime(monkeypatch) as ctx:
        sender, partner = ctx.clients
        if context == 'match':
            await join_waiting(sender)
            await partner.call('join_queue', {})
            session_id = await assert_match(ctx)
        else:
            rooms = ctx.handlers.room_service
            # The shared queue fixture stubs out room lookups.
            monkeypatch.setattr(rooms, 'get_player_room', lambda user: rooms.get_room(rooms.get_player_room_code(user)))
            monkeypatch.setattr(rooms, 'active_rooms', {})
            monkeypatch.setattr(rooms, 'player_rooms', {})
            monkeypatch.setattr(ctx.handlers.premium_service, 'check_premium_status',
                                AsyncMock(return_value=(True, None, None)))
            await sender.call('create_room')
            room = await sender.receive('room_created')
            await partner.call('join_room', {'code': room['code']})
            await partner.receive('room_updated')
            session_id = room['room_id']

        for actor in (sender, partner):
            for event in ('message_failed', 'message_confirmed', 'receive_message', 'message_warning', 'user_banned'):
                actor.events[event] = asyncio.Queue()
                actor.client.on(event, actor.events[event].put_nowait)
        store = SimpleNamespace(insert_one=AsyncMock())
        monkeypatch.setattr(ctx.handlers, 'get_messages_collection', lambda: store)
        moderator = ContentModerator()
        # Simulate a provider outage (key present, request failing), which must hold the message.
        moderator.ai_moderation.enabled = True
        moderator.ai_moderation.moderate = AsyncMock(return_value=ModerationResult(False, reason='ai_error'))
        monkeypatch.setattr(ctx.handlers, 'content_moderator', moderator)
        msg = dict(content='Did that hurt?', temp_id='test', session_id=session_id, context_type=context)
        await sender.call('send_message', {**msg, 'session_id': 'old-session'})
        assert not (await sender.receive('message_failed'))['retryable']
        await sender.call('send_message', {**msg, 'content': 'a' * 1001})
        assert not (await sender.receive('message_failed'))['retryable']
        await sender.call('send_message', msg)
        failure = await sender.receive('message_failed')
        assert failure['retryable'] and failure['reason'] == 'moderation_unavailable'
        assert failure['temp_id'] == msg['temp_id']
        assert sender.events['message_warning'].empty()
        store.insert_one.assert_not_awaited()

        provider = AsyncMock(return_value=ModerationResult(True, 'threat', action='block'))
        moderator.ai_moderation.moderate = provider
        await sender.call('send_message', {**msg, 'temp_id': 'blocked'})
        assert not (await sender.receive('message_failed'))['retryable']
        store.insert_one.assert_not_awaited()
        assert partner.events['receive_message'].empty()

        provider.return_value = ModerationResult(False)
        await sender.call('send_message', msg)
        assert (await sender.receive('message_confirmed'))['content'] == msg['content']
        assert (await partner.receive('receive_message'))['content'] == msg['content']
        assert provider.await_count == 2
        store.insert_one.assert_awaited_once()

        # Profanity is a confirmed violation: not delivered. Owner rule: the first two
        # violations are warnings, the third suspends for 10 minutes.
        violation = AsyncMock(return_value=('warning', None, 1))
        monkeypatch.setattr(ctx.handlers, 'handle_text_violation', violation)
        await sender.call('send_message', {**msg, 'temp_id': 'masked', 'content': 'What the sh1t'})
        warned = await sender.receive('message_failed')
        assert warned['temp_id'] == 'masked' and warned['retryable'] is False
        assert warned['reason'] == 'violation_warning'
        assert partner.events['receive_message'].empty()
        assert violation.await_args.args[2] == 'profanity'

        violation.return_value = ('suspended', '2999-01-01T00:10:00+00:00', 3)
        # The server disconnects this socket after the notice, so no acknowledgement arrives.
        await sender.client.emit('send_message', {**msg, 'temp_id': 'masked2', 'content': 'What the sh1t'})
        notice = await sender.receive('user_banned')
        assert notice['expires_at'] == '2999-01-01T00:10:00+00:00'
        assert partner.events['receive_message'].empty()
        assert store.insert_one.await_count == 1

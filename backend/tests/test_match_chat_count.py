import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pymongo.errors import AutoReconnect

from services.matching_service import MatchingQueue
from services.moderation_service import ContentModerator
from test_admin_force_disconnect import connect_pair, start_match
from test_match_reservations import MONGO_URL
from test_socket_token_revocation import MEMBER, revocation_server


mongo_only = pytest.mark.skipif(
    os.getenv('RACCOON_RESERVATION_TEST_MONGO') != MONGO_URL,
    reason='Requires isolated real MongoDB and loopback Socket.IO',
)


def make_match(queue):
    for user_id, gender in (('member', 'male'), ('guest', 'female')):
        match = queue.add_to_queue(user_id, {'socket_id': f'{user_id}-socket', 'gender': gender})
    assert queue.commit_reservation(match['session_id'])
    return match['session_id']


@pytest.mark.unit
def test_session_counter_is_exact_under_concurrent_updates_and_cleanup():
    queue = MatchingQueue()
    session_id = make_match(queue)
    actors = ['member', 'guest'] * 500
    with ThreadPoolExecutor(max_workers=8) as workers:
        assert all(workers.map(lambda actor: queue.record_message(actor, expected_session_id=session_id), actors))
    assert 'messages' not in queue.get_session('member')
    assert queue.end_session('member', expected_session_id=session_id)['message_count'] == 1000
    assert queue.get_session('member') is None
    assert not queue.record_message('member', expected_session_id=session_id)

    replacement_id = make_match(queue)
    assert replacement_id != session_id
    assert not queue.record_message('member', expected_session_id=session_id)
    assert queue.end_session('member', expected_session_id=replacement_id)['message_count'] == 0


@asynccontextmanager
async def chat_fixture(monkeypatch):
    async with revocation_server(monkeypatch) as ctx:
        messages = ctx.sessions.database[f'messages_{uuid4().hex}']
        store = SimpleNamespace(insert_one=messages.insert_one, find=messages.find)
        moderator = ContentModerator()
        monkeypatch.setattr(ctx.handlers, 'get_messages_collection', lambda: store)
        monkeypatch.setattr(ctx.handlers, 'content_moderator', moderator)
        member, guest = await connect_pair(ctx)
        for actor in (member, guest):
            for event in ('message_confirmed', 'receive_message', 'message_failed', 'chat_history'):
                actor.events[event] = asyncio.Queue()
                actor.client.on(event, actor.events[event].put_nowait)
        yield ctx, member, guest, messages, store


async def send_text(actor, temp_id, text):
    await actor.call('send_message', {'temp_id': temp_id, 'content': text, 'context_type': 'match'})


@pytest.mark.asyncio
@mongo_only
async def test_concurrent_sends_and_retry_count_only_acknowledged_writes(monkeypatch):
    async with chat_fixture(monkeypatch) as (ctx, member, guest, messages, store):
        session_id = await start_match(ctx, member, guest)
        insert = store.insert_one

        async def fail_first(document):
            store.insert_one = insert
            raise AutoReconnect('synthetic failure before insert')

        store.insert_one = fail_first
        await send_text(member, 'member-send', 'Hello from member')
        assert (await member.receive('message_failed'))['temp_id'] == 'member-send'
        assert await messages.count_documents({'session_id': session_id}) == 0
        assert ctx.handlers.matching_queue.active_sessions[session_id].message_count == 0

        await asyncio.gather(
            send_text(member, 'member-send', 'Hello from member'),
            send_text(guest, 'guest-send', 'Hello from guest'),
        )
        for actor in (member, guest):
            assert (await actor.receive('message_confirmed'))['session_id'] == session_id
            assert (await actor.receive('receive_message'))['session_id'] == session_id

        await member.call('fetch_chat_history', {'context_type': 'match'})
        history = (await member.receive('chat_history'))['messages']
        assert {message['content'] for message in history} == {'Hello from member', 'Hello from guest'}

        replacement = await ctx.connect()
        await replacement.authenticate(ctx.auth.create_token(MEMBER))
        # Rejoin uses actual persisted history after ownership transfers.
        await replacement.call('rejoin_session', {'context_type': 'match'})
        restored = await replacement.receive('session_restored')
        assert restored['session_id'] == session_id
        assert {message['content'] for message in restored['messages']} == {
            'Hello from member', 'Hello from guest',
        }
        await replacement.call('skip_match')
        assert (await ctx.sessions.find_one({'session_id': session_id}))['message_count'] == 2
        assert session_id not in ctx.handlers.matching_queue.active_sessions


@pytest.mark.asyncio
@mongo_only
async def test_late_insert_cannot_change_replacement_match_count(monkeypatch):
    async with chat_fixture(monkeypatch) as (ctx, member, guest, messages, store):
        old_id = await start_match(ctx, member, guest)
        entered, release = asyncio.Event(), asyncio.Event()
        insert = store.insert_one

        async def delay(document):
            entered.set()
            await asyncio.wait_for(release.wait(), 3)
            return await insert(document)

        store.insert_one = delay
        pending = asyncio.create_task(send_text(member, 'late', 'A delayed message'))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await guest.call('skip_match')
            await member.receive('session_ended')
            await guest.receive('session_ended')
            new_id = await start_match(ctx, member, guest)
        finally:
            release.set()
            await pending

        assert new_id != old_id and await messages.count_documents({'session_id': old_id}) == 1
        assert ctx.handlers.matching_queue.active_sessions[new_id].message_count == 0
        assert member.events['message_confirmed'].empty() and guest.events['receive_message'].empty()
        assert (await ctx.sessions.find_one({'session_id': old_id}))['message_count'] == 0

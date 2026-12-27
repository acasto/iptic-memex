"""Thresholds, call boundaries and failure safety for automatic context management."""

import pytest

from app.agent import run_agent
from app.automatic_compaction import automatic_policy
from app.chat import configure_chat, run_chat_turn, submit_chat_turn
from app.session_host import SessionHost
from base_classes import Completed
from core.runtime import RunOutcome
from core.runtime.execution import input_tokens
from tests.runtime.test_manual_read_compaction import batch, recent
from tests.runtime.test_tool_tasks import native, session_with_tools


def enable(builder, budget=1000, **options):
    builder.config_manager.base_config['CONTEXT'] = {
        'automatic': 'true', 'input_budget': str(budget),
        **{k: str(v) for k, v in options.items()},
    }


def history(session, text='old result ' * 320):
    chat = session.get_context('chat') or session.add_context('chat')
    chat.add('Draft only.')
    chat.add(text, 'assistant')
    recent(chat)
    return chat


def events(result):
    return [e.data for e in result.events if e.data.get('code') == 'context_compaction']


def test_budget_and_config(builder):
    session = builder.build(mode='agent', context_size=2000, max_tokens=500)
    assert automatic_policy(session, 1200) == (1200, None)
    enable(builder, 1800)
    limit, policy = automatic_policy(session)
    assert (limit, policy.trigger, policy.target) == (1500, 1200, 825)
    assert automatic_policy(session, 1200)[0] == 1200
    session.set_option('context_sent', 'last_5')
    assert automatic_policy(session) == (None, None)


def test_pending_message_crosses_limit_and_summary_remains_frozen(builder):
    enable(builder, 800)
    session = builder.build(mode='agent', stream=False)
    configure_chat(session)
    chat = history(session)
    calls = []
    session.child_call_boundary = lambda child, index: calls.append(child)
    pending = 'new task ' * 100
    assert input_tokens(session, chat) < 800 < input_tokens(session, chat, [], pending)
    result = run_chat_turn(session, pending)
    assert result.status == 'completed', (result.error, events(result))
    event, = events(result)
    assert event['provider_call'] == 0 and event['after'] <= event['target']
    assert event['summaries'] == 1 and len(calls) == 1
    assert calls[0] is not session and calls[0].get_effective_tool_mode() == 'none'
    previous = chat.get()[:-1]
    assert previous[1]['meta']['kind'] == 'summary'
    assert previous[2]['message'].startswith('Correction')
    assert chat.get('all')[1]['message'].startswith('old result')
    assert not events(run_chat_turn(session, 'Continue.'))
    assert chat.get()[:len(previous)] == previous
    assert len(calls) == 1


def test_oldest_batch_first_and_stop_at_target(builder):
    enable(builder, 1500)
    session = builder.build(mode='agent', stream=False)
    configure_chat(session)
    chat = session.get_context('chat') or session.add_context('chat')
    for name in ('one', 'two'):
        chat.add('Read ' + name)
        batch(chat, name, body='a b ' * 330)
    recent(chat)
    session.run_internal_completion = lambda **kw: pytest.fail('unexpected summary')
    result = run_chat_turn(session, 'Next')
    item, = events(result)
    assert item['folded'] == 1 and item['summaries'] == 0
    assert 'Archived' in chat.get()[2]['message']
    assert chat.get()[6]['message'] == chat.get('all')[6]['message']


def test_tool_followup_compacts_without_replaying_tool(builder):
    enable(builder, 950)
    session, seen = session_with_tools(builder, [
        {'tools': [native()]}, {'text': 'Done'},
    ], lambda *args: Completed({'ok': True, 'result': 'evidence ' * 350}))
    configure_chat(session)
    chat = history(session)
    result = run_chat_turn(session, 'Investigate')
    assert result.status == 'completed', (result.error, events(result))
    event, = events(result)
    assert event['provider_call'] == 2 and event['before'] > event['budget']
    assert event['after'] <= event['budget']
    assert len(seen) == 1 and session.provider.calls == 2
    assert chat.get()[-2]['tool_call_id'] == 'call-1'
    assert chat.get()[-2] == chat.get('all')[-2]


def test_agent_hard_limit_before_submission(builder):
    enable(builder, 2000)
    builder.config_manager.base_config['AGENT']['large_input_limit'] = '800'
    session = builder.build(mode='agent', stream=False)
    history(session, 'prior ' * 520)
    result = run_agent(session=session, message='question ' * 310, steps=1)
    assert result.status == 'completed', (result.error, events(result))
    event, = events(result)
    assert event['budget'] == 800 and event['summaries'] == 1


def test_no_room_protect_current_request(builder):
    enable(builder, 100)
    session = builder.build(mode='agent', stream=False)
    configure_chat(session)
    result = run_chat_turn(session, 'unabridged ' * 130)
    assert result.stop_reason == 'large_input_limit_exceeded'
    assert not session.provider.calls and session.get_context('chat').get('all') == []
    assert 'protected' in events(result)[0]['message']


@pytest.mark.parametrize('allowance', [0, 1])
def test_no_duplicate_helper_attempts_and_unchanged_when_failed(builder, allowance):
    enable(builder, 800, max_summaries=allowance)
    session = builder.build(mode='agent', stream=False)
    configure_chat(session)
    chat = history(session)
    calls = []

    def failure(**kwargs):
        calls.append(kwargs)
        return RunOutcome(run_id='failed', status='failed')

    session.run_internal_completion = failure
    result = run_chat_turn(session, 'next')
    assert result.status == 'completed' and len(calls) == allowance
    assert len(events(result)) == 1 and chat.get() == chat.get('all')


def test_host_context_added_before_call(builder):
    enable(builder, 800)
    session = builder.build(mode='agent', stream=False)
    configure_chat(session)
    history(session, 'old ' * 450)
    host = SessionHost(session)
    host.enqueue('evidence ' * 400)
    try:
        handle = submit_chat_turn(host, 'Next', stream=False, on_event=None, interactions=None)
        result = handle.result(timeout=5)
        assert result.status == 'completed'
        event, = events(result)
        assert event['provider_call'] == 1
    finally:
        host.close()


def test_oversized_protected_input_skips_unhelpful_summary(builder):
    enable(builder, 800)
    session = builder.build(mode='agent', stream=False)
    configure_chat(session)
    chat = history(session)
    original = list(chat.get('all'))
    session.run_internal_completion = lambda **kw: pytest.fail('unnecessary summary')
    result = run_chat_turn(session, 'oversized ' * 1000)
    assert result.stop_reason == 'large_input_limit_exceeded'
    assert 'Protected input alone' in events(result)[0]['message']
    assert chat.get('all') == original


def test_cancel_during_helper_never_submits_pending_input(builder):
    enable(builder, 800)
    session = builder.build(mode='agent', stream=False)
    configure_chat(session)
    chat = history(session)
    raw = list(chat.get('all'))

    def cancel(**kwargs):
        session.get_cancellation_token().cancel('cancelled by user')
        return RunOutcome(run_id='helper', status='cancelled')

    session.run_internal_completion = cancel
    result = run_chat_turn(session, 'new task ' * 100)
    assert result.status == 'cancelled'
    assert session.provider.calls == 0
    assert chat.get() == raw


def test_bad_thresholds_warn_and_keep_existing_limit(builder):
    enable(builder, 100, trigger_percent=50, target_percent=80)
    session = builder.build(mode='agent', stream=False)
    configure_chat(session)
    result = run_chat_turn(session, 'a long user message ' * 70)
    assert result.status == 'completed'
    assert any('Automatic compaction disabled' in e.data.get('message', '') for e in result.events)

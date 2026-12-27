"""Semantic compaction over original evidence, including failure and replay."""

import json
from types import SimpleNamespace

import pytest

from core.runtime import RunOutcome
from core.runtime.execution import input_tokens
from core.session_persistence import apply_session_data, serialize_session
from tests.runtime.test_manual_read_compaction import batch, recent


@pytest.fixture
def conversation(builder):
    session = builder.build(mode='completion', model='explicit-model')
    session.ui = SimpleNamespace(emit=lambda *args: None)
    chat = session.get_context('chat') or session.add_context('chat')
    chat.add('Review only. Do not publish.')
    batch(chat, 'plan', body='Original reference R738. ' * 70)
    raw = chat.get('all')
    raw[2]['context'][0]['context'] = session.create_context(
        'file', {'name': 'plan', 'content': raw[2]['message']})
    raw[-1]['message'] += ' We proposed AMBER but never published. ' * 120
    chat.add('Correction. BLUE supersedes AMBER.')
    chat.add('The release code is now BLUE. ' * 80, 'assistant')
    recent(chat)
    return session


def test_real_isolated_helper_and_repeated_resume(conversation):
    session = conversation
    chat = session.get_context('chat')
    raw = chat.get('all')
    action = session.get_action('compact')
    calls = []

    def check_child(child, index):
        assert child is not session and index == 1
        assert child.get_params()['model'] == 'explicit-model'
        assert child.get_effective_tool_mode() == 'none'
        assert len(child.get_context('chat').get('all')) == 1
        body = child.get_context('chat').get()[0]['message']
        calls.append(json.JSONDecoder().raw_decode(body)[0])
        child.provider.text = 'AMBER was proposed.' if len(calls) == 1 else 'BLUE supersedes AMBER.'

    session.child_call_boundary = check_child
    action.run([])
    folded = chat.get()
    before = input_tokens(session, chat)
    command = session.get_action('chat_commands')
    assert command.run('/compact summarize')
    assert calls and 'R738' in calls[0][2]['message']
    assert input_tokens(session, chat) < before
    assert chat.get()[0] == raw[0]
    assert chat.get()[1]['role'] == 'assistant'
    assert 'Unverified' in chat.get()[1]['message']
    assert 'R738' in chat.get()[1]['message']
    assert raw[2]['meta']['id'] in chat.get()[1]['message']
    assert 'tool_calls' not in chat.get()[1]
    assert chat.get()[2:] == raw[4:]
    assert action.run(['summarize']).payload['ok']
    assert len(calls) == 2 and calls[1][0]['message'] == raw[4]['message']
    assert chat.get()[2] == raw[4]
    assert chat.get()[-4:] == raw[-4:]
    assert not action.run(['summarize']).payload['ok']
    saved = json.loads(json.dumps(serialize_session(session)))
    assert saved['compaction']['version'] == 2
    expected = [t['message'] for t in chat.get()]
    apply_session_data(session, saved, fork=True)
    assert [t['message'] for t in chat.get()] == expected
    assert len(calls) == 2
    action.run(['undo'])
    action.run(['undo'])
    assert [t['message'] for t in chat.get()] == [t['message'] for t in folded]
    action.run(['undo'])
    assert chat.get() == chat.get('all')
    assert not session.get_provider().calls


@pytest.mark.parametrize('failure', ['cancelled', 'failed', 'truncated', 'empty', 'long',
                                     'raised', 'changed', 'pinned'])
def test_failed_summary_keeps_existing_view(conversation, failure):
    session = conversation
    action = session.get_action('compact')
    action.run([])
    view = session.context_projection
    history = session.get_context('chat').get('all')
    previous = view.active

    def helper(**kwargs):
        if failure == 'raised':
            raise RuntimeError('unavailable')
        if failure == 'changed':
            history[3]['message'] += ' Changed after submission.'
        if failure == 'pinned':
            view.pin(history, history[2]['meta']['id'], True)
        return RunOutcome(run_id='helper', status=failure if failure in ('cancelled', 'failed')
                          else 'completed', truncated=failure == 'truncated',
                          last_text={'empty': '', 'long': 'lengthy ' * 4000}.get(failure, 'short'))

    session.run_internal_completion = helper
    assert not action.run(['summarize']).payload['ok']
    assert not view.summaries
    if failure != 'pinned':
        assert view.active == previous


def test_pin_reveals_archived_batch_and_stale_source_falls_back(conversation):
    session = conversation
    action = session.get_action('compact')
    chat = session.get_context('chat')
    session.run_internal_completion = lambda **kw: RunOutcome(run_id='helper', last_text='short')
    action.run([])
    assert action.run(['summarize']).payload['ok']
    saved = serialize_session(session)
    key = chat.get('all')[2]['meta']['id']
    assert action.run(['pin', key]).payload['ok']
    assert chat.get() == chat.get('all')
    saved['chat'][3]['message'] = 'Changed answer'
    apply_session_data(session, saved)
    assert session.context_projection is None


def test_avoid_side_effects_and_recent_work(conversation):
    session = conversation
    chat = session.get_context('chat')
    raw = chat.get('all')
    raw[1]['tool_calls'][0]['arguments']['mode'] = 'write'
    raw[5]['context'] = [{'type': 'image'}]
    session.run_internal_completion = lambda **kw: pytest.fail('unexpected model call')
    assert not session.get_action('compact').run(['summarize']).payload['ok']
    assert chat.get() == raw


def test_edited_summary_rejected_and_changed_input_not_hidden(conversation):
    session = conversation
    chat = session.get_context('chat')
    session.run_internal_completion = lambda **kw: RunOutcome(run_id='helper', last_text='short')
    action = session.get_action('compact')
    assert action.run(['summarize']).payload['ok']
    saved = serialize_session(session)
    chat.get('all')[3]['message'] = 'Edited after compaction.'
    assert chat.get() == chat.get('all')
    saved['compaction']['summaries'][0]['text'] = 'tampered'
    apply_session_data(session, saved)
    assert session.context_projection is None


def test_context_updates_do_not_split_exchanges(conversation):
    session = conversation
    chat = session.get_context('chat')
    raw = chat.get('all')
    raw.insert(2, {'role': 'context', 'message': 'new evidence', 'meta': {'id': 'update'}})
    session.run_internal_completion = lambda **kw: RunOutcome(run_id='helper', last_text='short')
    assert session.get_action('compact').run(['summarize']).payload['ok']
    assert chat.get()[2]['role'] == 'user'
    assert chat.get()[2]['message'] == 'new evidence'
    assert chat.get()[4]['message'] == raw[4]['message']
    assert chat.get()[6]['meta']['kind'] == 'summary'

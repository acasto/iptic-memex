"""Command output, mixed native tool batches and terminal feedback."""

import asyncio
import json

import pytest

from app.chat import configure_chat, run_chat_turn
from core.runtime import RunOutcome
from core.runtime.execution import input_tokens
from core.session_persistence import apply_session_data, serialize_session
from providers.openairesponses_provider import OpenAIResponsesProvider
from tests.runtime.test_manual_read_compaction import recent
from tests.tui.test_workbench import screen_text
from tui.app import MemexTUIApp
from workspace.context_view import ReadCompaction


def seed(session, other='file', *, status='command_output', suffix=''):
    chat = session.get_context('chat') or session.add_context('chat')
    chat.add('Review only.')
    calls = [
        {'id': 'a', 'name': 'cmd', 'arguments': {'command': 'cat example.txt'}},
        {'id': 'b', 'name': other, 'arguments': {'mode': 'read', 'file': 'notes'}},
    ]
    chat.add('', 'assistant', extra={'tool_calls': calls})
    output = 'old command output\n' * 130 + suffix
    for key, kind, name, text in [
            ('a', 'assistant', status, output),
            ('b', 'file', 'notes', 'notes\n' * 200)]:
        obj = session.create_context(kind, {'name': name, 'content': text})
        chat.add('{"ok": true}\n\n' + text, 'tool', [{'type': kind, 'context': obj}],
                 extra={'tool_call_id': key, 'is_error': False})
    chat.add('Old answer. ' * 180, 'assistant')
    recent(chat)
    return chat


def test_mixed_read_and_command_roundtrip(builder):
    session = builder.build(mode='tui')
    chat = seed(session)
    command = session.get_action('chat_commands')
    provider = OpenAIResponsesProvider(session)
    original = provider._assemble_input()
    before = input_tokens(session, chat)
    key = chat.get('all')[2]['meta']['id']
    assert command.run('/compact fold')
    assert 'Archived command output' in chat.get()[2]['message']
    assert 'Archived file read' in chat.get()[3]['message']
    assert input_tokens(session, chat) < before
    assert command.run('/compact undo')
    assert provider._assemble_input() == original
    assert command.run('/compact')
    action = session.get_action('compact')
    assert action.run(['read', key]).payload['message'] == chat.get('all')[2]['message']
    assert 'cmd  cat example.txt' in action.run(['inspect']).payload['message']

    def helper(**options):
        assert 'old command output' in options['message']
        return RunOutcome(run_id='helper', last_text='Old answer.')

    session.run_internal_completion = helper
    assert action.run(['summarize']).payload['ok']
    data = json.loads(json.dumps(serialize_session(session)))
    apply_session_data(session, data)
    seen = provider._assemble_input()
    assert [r.get('call_id') for r in seen] == [r.get('call_id') for r in original]
    assert 'Unverified summary' in chat.get()[4]['message']
    assert chat.get()[1]['tool_calls'] == chat.get('all')[1]['tool_calls']
    assert chat.get()[2]['context'] == []
    assert action.run(['pin', key]).payload['ok']
    assert provider._assemble_input() == original
    assert not action.run(['summarize']).payload['ok']
    with pytest.raises(ValueError):
        ReadCompaction().compact(chat.get('all'), 'notes', 'workspace is file only')


@pytest.mark.parametrize('change', ['error', 'nonzero', 'image', 'failed'])
def test_noncompactable_sibling_stays_verbatim(builder, change):
    session = builder.build(mode='tui')
    chat = seed(session, status='command_error' if change == 'error' else 'command_output',
                suffix=('Warning: command exited with a non-zero status but produced stdout.'
                        if change == 'nonzero' else ''))
    row = chat.get('all')[2]
    if change == 'image':
        row['context'].append({'type': 'image'})
    if change == 'failed':
        row['is_error'] = True
    session.run_internal_completion = lambda **kw: pytest.fail('unsafe summary')
    action = session.get_action('compact')
    assert action.run([]).payload['ok']
    assert chat.get()[2] is row
    assert 'Archived file' in chat.get()[3]['message']
    assert not action.run(['summarize']).payload['ok']


def test_automatic_command_fold_keeps_other_tool_and_ids(builder):
    builder.config_manager.base_config['CONTEXT'] = {
        'automatic': 'true', 'input_budget': '1100', 'max_summaries': '0'}
    session = builder.build(mode='agent', stream=False)
    configure_chat(session)
    chat = seed(session, other='unrelated')
    raw = chat.get('all')
    result = run_chat_turn(session, 'Continue.')
    assert result.status == 'completed', result.error
    assert 'Archived command output' in chat.get()[2]['message']
    assert chat.get()[3] is raw[3]
    assert chat.get()[2]['tool_call_id'] == 'a'


def test_tui_compaction_feedback_visible_after_later_messages(builder):
    async def exercise():
        session = builder.build(mode='tui')
        chat = seed(session)
        app = MemexTUIApp(session)
        async with app.run_test(size=(105, 25)) as pilot:
            await app._dispatch_slash_command('/compact fold')
            await pilot.pause()
            assert 'Folded 2 tool results' in screen_text(app)
            old = app.chat_view.entries[-1]
            assert old.text.count('Folded 2') == 1
            app.chat_view.add_message('assistant', 'later answer\n' * 35)
            await app._dispatch_slash_command('/compact read')
            await pilot.pause()
            assert 'Use /compact read ID' in screen_text(app)
            assert 'Use /compact read ID' not in old.text
            assert app.chat_view.entries[-1].text.count('Use /compact read ID') == 1
            chat.clear()
            chat.add('Short conversation.')
            await app._dispatch_slash_command('/compact summarize')
            await pilot.pause()
            assert 'No eligible older exchange' in screen_text(app)
            assert '/compact summarize completed' not in screen_text(app)
        session.close()

    asyncio.run(exercise())


@pytest.mark.parametrize('change', ['missing', 'wrong_id', 'duplicate', 'reordered'])
def test_incomplete_or_invalid_batch_is_never_compacted(builder, change):
    session = builder.build(mode='tui')
    chat = seed(session)
    raw = chat.get('all')
    if change == 'missing':
        del raw[3]
    elif change == 'wrong_id':
        raw[3]['tool_call_id'] = 'unexpected'
    elif change == 'duplicate':
        raw[1]['tool_calls'][1]['id'] = raw[3]['tool_call_id'] = 'a'
    else:
        raw[2], raw[3] = raw[3], raw[2]
    session.get_action('compact').run([])
    assert chat.get() == raw
    assert not session.context_projection.active

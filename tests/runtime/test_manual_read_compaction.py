"""Manual read compaction in a retained session, without inference."""

from types import SimpleNamespace

import pytest

from core.context_management.reads import PAGE_CHARS
from core.runtime.execution import input_tokens
from providers.openairesponses_provider import OpenAIResponsesProvider


@pytest.fixture
def session(builder):
    session = builder.build(mode='completion')
    session.ui = SimpleNamespace(emit=lambda *args: None)
    chat = session.get_context('chat') or session.add_context('chat')
    chat.add('Review the deployment plan.')
    return session


def batch(chat, *paths, body='historical evidence\n' * 300):
    calls = [{'name': 'file', 'id': f'call-{len(chat.get("all"))}-{i}',
              'arguments': {'mode': 'read', 'file': path}} for i, path in enumerate(paths)]
    chat.add('', 'assistant', extra={'tool_calls': calls})
    ids = []
    for call in calls:
        chat.add(body, 'tool', [{'type': 'file'}], extra={'tool_call_id': call['id']})
        ids.append(chat.get('all')[-1]['meta']['id'])
    chat.add('The original plan used amber.', 'assistant')
    return ids


def recent(chat):
    chat.add('Correction: the current release is blue.')
    chat.add('Use blue.', 'assistant')
    chat.add('What is pending?')
    chat.add('Publish the blue release notes.', 'assistant')


def test_commands_retrieval_and_responses_replay(session, tmp_path):
    chat = session.get_context('chat')
    path = tmp_path / 'plan'
    evidence = 'original release details\n' * 250
    path.write_text(evidence)
    key, = batch(chat, str(path), body=path.read_text())
    recent(chat)
    path.write_text('changed')
    raw = chat.get('all')
    provider = OpenAIResponsesProvider(session)
    full = provider._assemble_input()
    provider._chain_prefix = full
    provider._last_response_id = raw[-1]['responses_response_id'] = 'response-1'
    provider._last_stored = True
    params = dict(session.get_params(), store=True, use_previous_response=True)
    provider._response_model = params.get('model_name', params.get('model'))
    assert provider._chain_input(full, params, [])[1]
    before = input_tokens(session, chat)
    command = session.get_action('chat_commands')
    assert command.run('/compact')
    assert input_tokens(session, chat) < before
    assert chat.get('all')[2]['message'] == evidence
    assert key in chat.get()[2]['message']
    assert chat.get()[3:] == raw[3:]
    projected = provider._assemble_input()
    assert provider._chain_input(projected, params, []) == (projected, False)
    assert projected[1]['call_id'] == projected[2]['call_id']
    assert evidence not in str(projected)
    action = session.get_action('compact')
    assert key in action.run(['inspect']).payload['message']
    page = action.run(['read', key]).payload['message']
    assert page.startswith(evidence[:PAGE_CHARS]) and len(page) < len(evidence)
    assert action.run(['read', key, str(PAGE_CHARS)]).payload['message'] == evidence[PAGE_CHARS:]
    for args in (['read', str(path)], ['read', key, '-1'], ['read', key, 'x']):
        assert not action.run(args).payload['ok']
    assert command.run('/compact undo')
    assert provider._assemble_input() == full


def test_pin_and_undo_whole_groups(session):
    chat = session.get_context('chat')
    first, second = batch(chat, 'one', 'two')
    chat.add('Next')
    third, = batch(chat, 'three')
    chat.add('Latest')
    batch(chat, 'four')
    action = session.get_action('compact')
    action.run(['pin', second])
    action.run([])
    assert chat.get() == chat.get('all')
    action.run(['unpin', second])
    action.run([])
    assert first in chat.get()[2]['message'] and second in chat.get()[3]['message']
    assert third not in chat.get()[7]['message']
    recent(chat)
    action.run([])
    assert third in chat.get()[7]['message']
    action.run(['undo'])
    assert first in chat.get()[2]['message'] and third not in chat.get()[7]['message']
    action.run(['pin', first])
    assert chat.get() == chat.get('all')


def test_only_completed_older_large_reads(session):
    chat = session.get_context('chat')
    batch(chat, 'tiny', body='tiny')
    chat.add('Look again')
    batch(chat, 'failure')
    chat.get('all')[-2]['is_error'] = True
    recent(chat)
    chat.add('Still working')
    batch(chat, 'active')
    chat.remove_last_message()
    action = session.get_action('compact')
    action.run([])
    assert chat.get() == chat.get('all')
    session.set_option('context_sent', 'last_4')
    assert not action.run([]).payload['ok']
    chat.clear()
    assert not action.run(['read', 'missing']).payload['ok']


def test_interrupted_exchange_stays_visible_after_later_work(session):
    chat = session.get_context('chat')
    batch(chat, 'interrupted')
    chat.remove_last_message()
    chat.add('Another question')
    key, = batch(chat, 'finished')
    recent(chat)
    session.get_action('compact').run([])
    assert chat.get()[2] == chat.get('all')[2]
    assert key in chat.get()[5]['message']
    assert chat.get()[0]['message'] == 'Review the deployment plan.'

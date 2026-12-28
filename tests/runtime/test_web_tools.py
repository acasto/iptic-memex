"""Exercise the web tools through the registry without network or inference."""

import json
from types import SimpleNamespace

import pytest

from core.context_management.reads import ManualReads
from core.runtime import RunOutcome
from core.runtime.interaction import InteractionService
from core.runtime.tools import ToolCall, record_result, run_call
from core.session_persistence import apply_session_data, serialize_session
from tests.runtime.test_manual_read_compaction import recent
from utils import perplexity


URL = 'https://example.com/page'


@pytest.fixture
def web(builder, monkeypatch):
    builder.config_manager.base_config['Perplexity'] = {'active': 'true', 'api_key': 'test-key'}
    session = builder.build(mode='tui', active_tools='websearch,webfetch')
    session.ui = SimpleNamespace(emit=lambda *args: None)
    requests = []

    class Response:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def iter_content(self, size):
            yield json.dumps(self.data).encode()

    response = Response()

    def post(url, **options):
        assert options['headers']['Authorization'] == 'Bearer test-key'
        assert not options['allow_redirects'] and options['timeout']
        requests.append((url, options['json']))
        return response

    monkeypatch.setattr(perplexity.requests, 'post', post)
    yield session, response, requests
    session.close()


def call(session, name, **args):
    registry = session.get_action('assistant_commands')
    assert name in registry.commands
    tool = ToolCall(name + '-id', name, args)
    payload, ctx = run_call(session, tool, registry, InteractionService(), lambda *a: None)
    return tool, payload, ctx


def test_results_and_default_selection(web):
    session, response, requests = web
    assert session.get_action('chat_commands').run('/set search results')
    response.data = {'results': [{'url': URL, 'title': 'News', 'date': '2026-01-02',
                                  'snippet': 'snippet ' * 500}]}
    _, result, contexts = call(session, 'websearch', query='news', recency='week',
                               domains='example.com, example.org')
    assert result == {'ok': True, 'mode': 'results'}
    url, body = requests.pop()
    assert url.endswith('/search') and body['search_type'] == 'fast'
    assert body['search_domain_filter'] == ['example.com', 'example.org']
    assert body['search_recency_filter'] == 'week'
    text = contexts[0]['context'].get()['content']
    assert 'News 2026-01-02' in text and URL in text and len(text) < 800
    assert not call(session, 'websearch', query='news', mode='unknown')[1]['ok']
    assert not requests


@pytest.mark.parametrize('mode,effort', [('basic', 'fast'), ('advanced', 'low'),
                                         ('sonar-reasoning-pro', 'low')])
def test_research_sources_filters_and_budget(web, mode, effort):
    session, response, requests = web
    used = []
    session.before_provider_call = lambda active, index: used.append(index)
    response.data = {'output': [
        {'type': 'search_results', 'results': [{'id': 9, 'url': URL}]},
        {'type': 'message', 'content': [{'type': 'output_text', 'text': 'Answer [web:9]'}]},
    ]}
    _, result, contexts = call(session, 'websearch', query='test', mode=mode, domains='example.com')
    assert result['ok'] and used == [1]
    url, body = requests.pop()
    assert url.endswith('/v1/agent') and body['effort'] == effort
    assert body['tools'][0]['filters']['search_domain_filter'] == ['example.com']
    text = contexts[0]['context'].get()['content']
    assert 'Answer [web:9]' in text and '[9]' in text and URL in text
    session.execution_scope = SimpleNamespace(allowed_models={'chat-model'}, tools={'websearch'})
    assert not call(session, 'websearch', query='test', mode=mode)[1]['ok']
    assert not requests and used == [1]


def test_fetch_paging_and_errors(web):
    session, response, requests = web
    response.data = {'results': [{'status': {'type': 'ok'}, 'markdown': '0123456789'}]}
    _, result, ctx = call(session, 'webfetch', url=URL, offset=2, max_chars=4)
    assert result['ok']
    assert requests.pop() == ('https://api.perplexity.ai/v1/context', {'urls': [URL]})
    body = ctx[0]['context'].get()['content']
    assert body.endswith('2345') and 'offset=6' in body
    for args in [{'url': 'file:///secret'}, {'url': 'https://u:p@example.com'},
                 {'url': 'http://127.0.0.1/'}, {'url': 'https://[::1]/'},
                 {'url': 'http://printer.local/'}, {'url': URL, 'offset': 'oops'},
                 {'url': URL, 'offset': -1}, {'url': URL, 'max_chars': 16001}]:
        assert not call(session, 'webfetch', **args)[1]['ok']
    assert not requests
    response.data = {'results': [{'status': {'type': 'failed'}}]}
    assert not call(session, 'webfetch', url=URL)[1]['ok']
    response.status_code = 429
    _, error, ctx = call(session, 'webfetch', url=URL)
    assert not error['ok'] and '429' in error['error'] and not ctx


def test_mixed_web_results_round_trip_and_summary(web):
    session, response, requests = web
    chat = session.get_context('chat') or session.add_context('chat')
    chat.add('Check sources.')
    response.data = {'results': [{'title': 'Example', 'url': URL, 'snippet': 'snippet ' * 80}]}
    search = call(session, 'websearch', mode='results', query='example')
    response.data = {'results': [{'status': {'type': 'ok'}, 'markdown': 'Evidence. ' * 400}]}
    fetch = call(session, 'webfetch', url=URL)
    batch = (search, fetch)
    chat.add('', 'assistant', extra={'tool_calls': [
        {'id': c.id, 'name': c.name, 'arguments': c.args} for c, _, _ in batch]})
    for entry in batch:
        record_result(chat, *entry)
    chat.add('Review complete. ' * 150, 'assistant')
    recent(chat)
    raw = [row['message'] for row in chat.get()]
    view = session.context_projection = ManualReads()
    assert view.fold(chat.get('all')) == 2
    assert 'Archived webfetch' in chat.get()[3]['message']
    assert 'Archived websearch' in chat.get()[2]['message']
    key = chat.get()[3]['meta']['id']
    apply_session_data(session, json.loads(json.dumps(serialize_session(session))))
    action = session.get_action('compact')
    assert 'Evidence.' in action.run(['read', key]).payload['message']
    session.run_internal_completion = lambda **kw: RunOutcome(run_id='test', last_text='Summary.')
    assert action.run(['summarize']).payload['ok']
    assert [row.get('tool_call_id') for row in chat.get()[2:4]] == ['websearch-id', 'webfetch-id']
    assert action.run(['pin', key]).payload['ok']
    assert [row['message'] for row in chat.get()] == raw
    assert len(requests) == 2
    chat.get('all')[3]['is_error'] = True
    snapshot = ManualReads().snapshot(chat.get('all'))
    assert [r.tool for r in snapshot.batches[0].reads] == ['websearch']
    assert snapshot.batches[0].other_calls


def test_web_tools_reject_disabled_provider_and_incomplete_research(web):
    session, response, requests = web
    response.data = {'status': 'incomplete', 'output_text': 'Partial'}
    assert not call(session, 'websearch', query='question')[1]['ok']
    requests.clear()
    session.config.base_config.set('Perplexity', 'active', 'false')
    assert not call(session, 'websearch', query='question', mode='results')[1]['ok']
    assert not call(session, 'webfetch', url=URL)[1]['ok']
    assert not requests


def test_legacy_search_default_and_independent_mode_override(web):
    session, response, requests = web
    session.set_option('search_model', 'sonar')
    session.set_option('sonar_citations', False)
    response.data = {'output_text': 'Success', 'output': [
        {'type': 'search_results', 'results': [{'url': URL}]}]}
    for mode in ('advanced', ''):
        _, result, ctx = call(session, 'websearch', query='example', mode=mode)
        assert result['ok'] and ctx[0]['context'].get()['content'] == 'Success'
    assert [payload['effort'] for _, payload in requests] == ['low', 'fast']


def test_research_budget_denied_before_network(web):
    from workspace.budget import CallAllowance
    session, _, requests = web
    session.child_call_boundary = CallAllowance(0).before_call
    _, error, _ = call(session, 'websearch', query='help')
    assert not error['ok'] and 'allowance' in error['error']
    assert not requests

"""Projection lifecycle independent of inference, storage and workspace policy."""

from copy import deepcopy
from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import pytest

from contexts.chat_context import ChatContext
from core.context_management.projection import Fold, Projection
from core.runtime.execution import input_tokens


class FoldFirst:
    def propose(self, snapshot):
        return (Fold(snapshot.batches[0], ('old a', 'old b')),)


class Original:
    def propose(self, snapshot):
        return ()


@pytest.fixture
def history():
    session = SimpleNamespace(
        context_projection=Projection(), get_params=lambda: {'context_sent': 'all'},
        get_context=lambda name: None,
        get_action=lambda name: SimpleNamespace(count_tiktoken=len),
    )
    chat = ChatContext(session)
    chat.add('goal')
    calls = [{'name': 'file', 'id': key, 'arguments': {'mode': 'read', 'file': key}}
             for key in ('a', 'b')]
    chat.add('', 'assistant', extra={'tool_calls': calls})
    for call in calls:
        chat.add(call['id'] * 500, 'tool', [{'type': 'file'}],
                 extra={'tool_call_id': call['id']})
    chat.add('correction')
    return chat


def test_switch_strategy_and_estimate_pending_input(history):
    session = history.session
    view = session.context_projection
    raw = history.get('all')
    original = deepcopy(raw)
    view.apply(raw, FoldFirst())
    visible = history.get()
    assert [row['message'] for row in visible] == ['goal', '', 'old a', 'old b', 'correction']
    assert [row['tool_call_id'] for row in visible[2:4]] == ['a', 'b']
    assert all(row['context'] == [] for row in visible[2:4])
    expected = sum(len(row['message']) for row in visible)
    assert input_tokens(session, history, [], 'next') == expected + 4
    history.add('next')
    assert input_tokens(session, history) == expected + 4
    assert history.get('all')[:-1] == original
    view.apply(raw, Original())
    assert history.get() == raw
    assert history.get()[:-1] == original


def test_window_uses_original_positions(history):
    session = history.session
    session.context_projection.apply(history.get('all'), FoldFirst())
    session.get_params = lambda: {'context_sent': 'last_4'}
    assert [t['message'] for t in history.get()] == ['', 'old a', 'old b', 'correction']
    assert input_tokens(session, history) == len('old aold bcorrection')


def test_invalid_proposal_preserves_installed_view(history):
    view = history.session.context_projection
    raw = history.get('all')
    view.apply(raw, FoldFirst())
    previous = view.active

    class Partial:
        def propose(self, snapshot):
            assert snapshot.target_tokens == 100
            assert snapshot.active == previous
            with pytest.raises(FrozenInstanceError):
                snapshot.batches[0].reads[0].text = 'edited'
            return (Fold(snapshot.batches[0], ('only one',)),)

    with pytest.raises(ValueError, match='replacement'):
        view.apply(raw, Partial(), target_tokens=100)
    for turn in raw[1:4]:
        with pytest.raises(ValueError, match='protected'):
            view.apply(raw, FoldFirst(), protected={turn['meta']['id']})
    assert view.active == previous
    assert history.get()[2]['message'] == 'old a'


@pytest.mark.parametrize('change', ['edit', 'duplicate', 'truncate', 'error'])
def test_changed_history_never_applies_a_partial_or_stale_fold(history, change):
    raw = history.get('all')
    view = history.session.context_projection
    view.apply(raw, FoldFirst())
    stale = view.active
    if change == 'edit':
        raw[3]['message'] = 'newer'
    elif change == 'duplicate':
        raw.append(deepcopy(raw[3]))
    elif change == 'truncate':
        del raw[3:]
    else:
        raw[3]['is_error'] = True
    assert history.get() == raw
    view.restore()
    with pytest.raises(ValueError, match='Stale'):
        view.apply(raw, SimpleNamespace(propose=lambda snapshot: stale))
    assert not view.active


def test_compact_again_after_edit(history):
    view = history.session.context_projection
    raw = history.get('all')
    view.apply(raw, FoldFirst())
    raw[2]['message'] = 'updated evidence'

    class Revised:
        def propose(self, snapshot):
            assert snapshot.active == ()
            assert snapshot.batches[0].reads[0].text == 'updated evidence'
            return (Fold(snapshot.batches[0], ('new a', 'new b')),)

    view.apply(raw, Revised())
    assert history.get()[2]['message'] == 'new a'
    assert view.restore() == 2
    assert history.get()[2]['message'] == 'updated evidence'

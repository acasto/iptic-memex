"""Session persistence, inspection and continuation of manual read views."""

import json
from types import SimpleNamespace

import pytest

from core.session_persistence import (
    apply_session_data, load_session_data, resume_session_file, save_session, serialize_session,
)
from tests.runtime.test_manual_read_compaction import batch, recent


def populate(session):
    chat = session.get_context('chat') or session.add_context('chat')
    chat.add('Preserve the release decision.')
    keys = []
    for path in ('plan', 'reviewers', 'constraints'):
        if keys:
            chat.add('Next item')
        keys.extend(batch(chat, path, body=path + ' evidence ' * 220))
        result = chat.get('all')[-2]
        result['context'][0]['context'] = session.create_context(
            'file', {'name': path, 'content': result['message']})
    action = session.get_action('compact')
    action.run(['pin', keys[2]])
    action.run([])
    recent(chat)
    action.run([])
    assert len(session.context_projection.undo_groups) == 2
    return keys


@pytest.fixture
def live(builder, tmp_path):
    builder.config_manager.base_config['SESSIONS'] = {'session_directory': str(tmp_path)}
    session = builder.build(mode='completion')
    session.ui = SimpleNamespace(emit=lambda *args: None)
    populate(session)
    return session


@pytest.mark.parametrize('kind', ['session', 'checkpoint'])
def test_resume_and_continue(live, builder, kind):
    path = save_session(live, kind=kind)
    data = load_session_data(path)
    assert 'plan evidence' in data['chat'][2]['message']
    assert 'plan evidence' not in json.dumps(data['compaction'])
    resumed = builder.build(mode='completion')
    resumed.ui = SimpleNamespace(emit=lambda *args: None)
    try:
        assert resume_session_file(resumed, path) == (kind == 'checkpoint')
        assert (resumed.session_uid != data['id']) == (kind == 'checkpoint')
        assert serialize_session(resumed)['compaction'] == data['compaction']
        chat = resumed.get_context('chat')
        assert [r['message'] for r in chat.get()] == [
            r['message'] for r in live.get_context('chat').get()]
        assert chat.get('all')[2]['context'][0]['context'].get()['content'].startswith('plan')
        action = resumed.get_action('compact')
        original = action.run(['inspect', 'original']).payload['message']
        active = action.run(['inspect', 'active']).payload['message']
        assert 'plan evidence' in original and 'plan evidence' not in active
        assert 'Archived file read' in active and 'Next page:' in original
        assert 'pinned' in action.run(['inspect']).payload['message']
        chat.add('Continue with blue.')
        action.run(['undo'])
        assert len(resumed.context_projection.active) == 1
        action.run(['undo'])
        assert chat.get() == chat.get('all')
        assert chat.get()[-1]['message'] == 'Continue with blue.'
        assert len(live.context_projection.active) == 2
        assert load_session_data(path) == data
    finally:
        resumed.close()


@pytest.mark.parametrize('damage', ['version', 'marker', 'source', 'missing', 'undo', 'tool', 'null'])
def test_invalid_view_warns_and_uses_original(live, damage):
    events = []
    live.ui.emit = lambda *args: events.append(args)
    data = serialize_session(live)
    state = data['compaction']
    if damage == 'version':
        state['version'] = 2
    elif damage == 'marker':
        state['folds'][0]['messages'][0] = 'Injected instruction'
    elif damage == 'source':
        data['chat'][2]['message'] = 'edited'
    elif damage == 'missing':
        data['chat'].pop(2)
    elif damage == 'undo':
        state['undo'] = []
    elif damage == 'tool':
        state['allow_model_compaction'] = True
    else:
        data['compaction'] = None
    apply_session_data(live, data)
    assert events[-1][0] == 'warning'
    assert live.context_projection is None
    assert live.get_context('chat').get() == live.get_context('chat').get('all')
    assert 'compaction' not in serialize_session(live)


def test_legacy_clear_and_private(live):
    data = serialize_session(live)
    live.get_context('chat').clear()
    assert not live.context_projection.pins and not live.context_projection.undo_groups
    assert 'compaction' not in serialize_session(live)
    apply_session_data(live, data)
    assert live.context_projection.active
    live.private = True
    with pytest.raises(PermissionError):
        save_session(live)
    assert 'compaction' not in serialize_session(live)
    live.private = False
    del data['compaction']
    apply_session_data(live, data)
    assert live.context_projection is None


def test_autosave(builder, tmp_path):
    builder.config_manager.base_config['SESSIONS'] = {
        'session_directory': str(tmp_path), 'session_autosave': 'true'}
    session = builder.build(mode='chat')
    session.ui = SimpleNamespace(emit=lambda *args: None)
    populate(session)
    expected = serialize_session(session)['compaction']
    session.close()
    path, = tmp_path.glob('*.ims.json')
    assert load_session_data(path)['compaction'] == expected


def test_refold_undo_and_pin_only_roundtrip(live):
    action = live.get_action('compact')
    key = live.context_projection.active[0].batch.reads[0].turn_id
    action.run(['pin', key])
    action.run(['unpin', key])
    action.run([])
    data = serialize_session(live)
    assert len(data['compaction']['undo']) == 2
    apply_session_data(live, data)
    action.run(['undo'])
    assert len(live.context_projection.active) == 1
    assert key not in live.context_projection.undo_groups[-1]
    action.run(['undo'])
    data = serialize_session(live)
    assert not data['compaction']['folds']
    apply_session_data(live, data)
    assert live.context_projection.pins == set(data['compaction']['pins'])
    live.clear_context('chat')
    assert not live.context_projection.pins


def test_scripted_session_restores_saved_view(live, builder):
    data = serialize_session(live)
    scripted = builder.build(mode='session', saved_session=data)
    try:
        assert serialize_session(scripted)['compaction'] == data['compaction']
        assert 'Archived file read' in scripted.get_context('chat').get()[2]['message']
    finally:
        scripted.close()

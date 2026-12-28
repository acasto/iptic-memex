"""Versioned manual read views. Saved data never selects code or tool permissions."""

import hashlib
import json

from .projection import Fold
from .summaries import Summary
from .reads import MIN_READ_CHARS, RECENT_EXCHANGES, ManualReads, read_markers


def _source(batch):
    """Detect changes to result text, tool identity, order or archive positions."""
    parts = [(r.index, r.turn_id, r.call_id, r.path, r.text) for r in batch.reads]
    source = [batch.assistant_id, parts]
    if batch.other_calls or any(r.tool != 'file' for r in batch.reads):
        source.extend([batch.other_calls, [r.tool for r in batch.reads]])
    data = json.dumps(source, ensure_ascii=False).encode()
    return hashlib.sha256(data).hexdigest()


def _ids(batch):
    return frozenset(r.turn_id for r in batch.reads)


def dump_view(view, turns):
    """Retain valid folds and pins only, without duplicating archived file bodies."""
    if not isinstance(view, ManualReads):
        return None
    snapshot = view.snapshot(turns)
    pins = view.pins.intersection(r.turn_id for b in snapshot.batches for r in b.reads)
    summaries = [item for _, item in view.visible_summaries(turns)]
    if not pins and not snapshot.active and not summaries:
        return None

    # A pin followed by unpin and re-fold can put an ID in multiple undo groups.
    # Only the latest group still owns that result.
    remaining = {r.turn_id for f in snapshot.active for r in f.batch.reads}
    remaining.update(item.ids[1] for item in summaries)
    groups = []
    for group in reversed(view.undo_groups):
        if current := remaining.intersection(group):
            groups.append(sorted(current))
            remaining.difference_update(current)
    state = {
        'version': 2 if summaries else 1,
        'strategy': 'hybrid' if summaries else 'manual_reads',
        'settings': {'min_read_chars': MIN_READ_CHARS, 'recent_exchanges': RECENT_EXCHANGES},
        'pins': sorted(pins),
        'undo': groups[::-1],
        'folds': [
            {'ids': [r.turn_id for r in f.batch.reads], 'source': _source(f.batch),
             'messages': list(f.messages)}
            for f in snapshot.active
        ],
    }
    if summaries:
        state['summaries'] = [
            {'ids': list(item.ids), 'source': item.source, 'text': item.text,
             'before': item.before, 'after': item.after,
             'text_sha256': hashlib.sha256(item.text.encode()).hexdigest()}
            for item in summaries
        ]
    return state


def load_view(data, turns):
    """Rebuild from verified original batches, rejecting a partial or stale view."""
    if (not isinstance(data, dict) or type(data.get('version')) is not int
            or data['version'] not in (1, 2)):
        raise ValueError('Unsupported compaction format')
    view = ManualReads()
    batches = {tuple(r.turn_id for r in b.reads): b for b in view.snapshot(turns).batches}
    view.pins = set(data['pins'])
    view.undo_groups = [frozenset(group) for group in data['undo']]
    owners = {key: i for i, group in enumerate(view.undo_groups) for key in group}
    folds = []
    for entry in data['folds']:
        batch = batches[tuple(entry['ids'])]
        ids = _ids(batch)
        if ids & view.pins or len({owners[key] for key in ids}) != 1:
            raise ValueError('Inconsistent read group')
        folds.append(Fold(batch, read_markers(batch)))
    view.install(turns, folds, protected=view.pins)
    for entry in data.get('summaries', []):
        ids = tuple(entry['ids'])
        if (len(ids) < 2 or view.undo_groups[owners[ids[1]]] != frozenset({ids[1]})
                or not isinstance(entry['text'], str) or not entry['text'].strip()
                or type(entry['before']) is not int or type(entry['after']) is not int
                or not 0 < entry['after'] < entry['before']):
            raise ValueError('Invalid summary')
        view.summaries[ids[1]] = Summary(ids, entry['source'], entry['text'],
                                         entry['before'], entry['after'])
    # Compare the complete canonical form, including fingerprints, settings,
    # generated read markers and ownership. Summaries remain unverified assistant text.
    if dump_view(view, turns) != data:
        raise ValueError('Invalid saved compaction state')
    return view

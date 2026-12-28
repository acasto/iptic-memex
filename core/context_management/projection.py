"""Plan changes explicitly. Rendering a view never invokes a strategy or a model."""

from collections import Counter
from dataclasses import dataclass
import json
from typing import Protocol


@dataclass(frozen=True)
class Read:
    """Immutable source of one native text result at its original archive index."""

    index: int
    turn_id: str
    call_id: str
    path: str
    text: str
    tool: str = 'file'

    def marker(self) -> str:
        """Keep the original command call and successful result status visible."""
        if self.tool in ('websearch', 'webfetch'):
            return (f'[Archived {self.tool} result {self.turn_id}. '
                    'Original result available from the user by ID.]')
        if self.tool == 'cmd':
            return (f'[Archived command output {self.turn_id}. Tool reported success. '
                    'Original result available from the user by ID.]')
        return (f'[Archived file read {self.turn_id}: {self.path}. '
                'Original result available from the user by ID.]')


@dataclass(frozen=True)
class ReadBatch:
    """A complete tool exchange whose results may only be folded together."""

    assistant_id: str
    reads: tuple[Read, ...]
    other_calls: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Fold:
    """Replacement messages in the same order as the original results."""

    batch: ReadBatch
    messages: tuple[str, ...]


@dataclass(frozen=True)
class Snapshot:
    """Strategy inputs. No live context objects or mutable chat records escape."""

    batches: tuple[ReadBatch, ...]
    active: tuple[Fold, ...]
    protected: frozenset[str]
    target_tokens: int | None


class Strategy(Protocol):
    """Return the complete desired view, including any folds to retain."""

    def propose(self, snapshot: Snapshot) -> tuple[Fold, ...]: ...


def _id(turn):
    meta = turn.get('meta')
    key = meta.get('id') if isinstance(meta, dict) else None
    return key if isinstance(key, str) else ''


def _text_output(row, name):
    # Only fold a successful receipt paired with its exact, single text context.
    contexts = row.get('context') or []
    if not isinstance(contexts, (tuple, list)) or len(contexts) != 1:
        return False
    entry = contexts[0]
    if not isinstance(entry, dict) or entry.get('type') != 'assistant':
        return False
    context = entry.get('context')
    if isinstance(context, dict):
        data = context
    elif callable(getattr(context, 'get', None)):
        data = context.get()
    else:
        return False
    if not isinstance(data, dict) or data.get('name') != name:
        return False
    receipt, _, body = row['message'].partition('\n\n')
    try:
        status = json.loads(receipt)
    except ValueError:
        return False
    return (isinstance(status, dict) and status.get('ok') is True
            and status.get('exit_code', 0) == 0 and status.get('returncode', 0) == 0
            and bool(body) and body == data.get('content')
            and (name != 'command_output' or
                 'Warning: command exited with a non-zero status' not in body))


def _output_label(call, row, mixed):
    args = call.get('arguments')
    if (not isinstance(args, dict) or row.get('is_error')
            or not isinstance(row.get('message'), str)):
        return None
    if call.get('name') == 'file' and args.get('mode') == 'read':
        if (isinstance(args.get('file'), str) and row.get('context')
                and all(isinstance(c, dict) and c.get('type') == 'file'
                        for c in row['context'])):
            return args['file']
    if mixed:
        for tool, field, context in (
            ('cmd', 'command', 'command_output'),
            ('websearch', 'query', 'Search Results'),
            ('webfetch', 'url', 'webfetch_output'),
        ):
            if call.get('name') == tool and _text_output(row, context):
                label = args.get(field)
                if isinstance(label, str) and label.strip():
                    return label
    return None


def _read_batches(turns, *, mixed=False):
    ids = Counter(_id(turn) for turn in turns)
    for index, turn in enumerate(turns):
        calls = turn.get('tool_calls')
        if (turn.get('role') != 'assistant' or not isinstance(calls, (list, tuple))
                or not calls or index + len(calls) >= len(turns)):
            continue
        reads, other = [], []
        seen = set()
        for pos, call in enumerate(calls, index + 1):
            if not isinstance(call, dict):
                break
            row = turns[pos]
            call_id = call.get('id') or call.get('call_id')
            key = _id(row)
            if (not isinstance(call_id, str) or not call_id or call_id in seen
                    or row.get('role') != 'tool' or row.get('tool_call_id') != call_id
                    or not key or ids[key] != 1):
                break
            seen.add(call_id)
            label = _output_label(call, row, mixed)
            if label is None:
                if not mixed:
                    break
                other.append((key, call_id))
                continue
            reads.append(Read(pos, key, call_id, label, row['message'], call['name']))
        else:
            if reads:
                yield ReadBatch(_id(turn), tuple(reads), tuple(other))


class Projection:
    """Session-local view over the original transcript. Empty means pass-through."""

    mixed = False

    def __init__(self):
        self._active: tuple[Fold, ...] = ()

    @property
    def active(self) -> tuple[Fold, ...]:
        """Return the installed, immutable edits for inspection."""
        return self._active

    def snapshot(self, turns, *, protected=(), target_tokens=None) -> Snapshot:
        """Inspect eligible batches and still-valid replacements without changing them."""
        batches = tuple(_read_batches(turns, mixed=self.mixed))
        valid = set(batches)
        active = tuple(fold for fold in self.active if fold.batch in valid)
        return Snapshot(batches, active, frozenset(protected), target_tokens)

    def apply(self, turns, strategy: Strategy, *, protected=(), target_tokens=None):
        """Validate the entire proposal before replacing the previous view."""
        snapshot = self.snapshot(turns, protected=protected, target_tokens=target_tokens)
        self.install(turns, strategy.propose(snapshot), protected=snapshot.protected)

    def install(self, turns, folds, *, protected=()):
        """Validate proposed or restored replacements as one revision."""
        proposed = tuple(folds)
        available = set(_read_batches(turns, mixed=self.mixed))
        for fold in proposed:
            batch = fold.batch
            if batch not in available:
                raise ValueError('Stale, duplicate or incomplete read batch')
            available.remove(batch)
            if (batch.assistant_id in protected
                    or any(r.turn_id in protected for r in batch.reads)):
                raise ValueError('Cannot fold a protected exchange')
            if (not isinstance(fold.messages, tuple)
                    or len(fold.messages) != len(batch.reads)
                    or any(not isinstance(m, str) or not m.strip() for m in fold.messages)):
                raise ValueError('Each read needs a replacement message')
        self._active = proposed

    def project(self, turns):
        """Render only still-valid batches. A changed source invalidates its whole fold."""
        if not self.active:
            return turns
        replacements = {fold.batch: fold.messages for fold in self.active}
        view = list(turns)
        for batch in _read_batches(turns, mixed=self.mixed):
            if batch in replacements:
                for read, message in zip(batch.reads, replacements[batch]):
                    view[read.index] = dict(turns[read.index], message=message, context=[])
        return view

    def restore(self):
        """Discard all replacements and return the number of restored results."""
        count = sum(len(fold.messages) for fold in self.active)
        self._active = ()
        return count

"""Plan changes explicitly. Rendering a view never invokes a strategy or a model."""

from collections import Counter
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Read:
    """Immutable source of one native file result at its original archive index."""

    index: int
    turn_id: str
    call_id: str
    path: str
    text: str


@dataclass(frozen=True)
class ReadBatch:
    """A complete tool exchange whose results may only be folded together."""

    assistant_id: str
    reads: tuple[Read, ...]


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


def _read_batches(turns):
    ids = Counter(_id(turn) for turn in turns)
    for index, turn in enumerate(turns):
        calls = turn.get('tool_calls')
        if (turn.get('role') != 'assistant' or not isinstance(calls, (list, tuple))
                or not calls or index + len(calls) >= len(turns)):
            continue
        reads = []
        for pos, call in enumerate(calls, index + 1):
            if not isinstance(call, dict):
                break
            row = turns[pos]
            args = call.get('arguments')
            call_id = call.get('id') or call.get('call_id')
            key = _id(row)
            if (call.get('name') != 'file' or not isinstance(args, dict)
                    or args.get('mode') != 'read' or not isinstance(args.get('file'), str)
                    or not isinstance(call_id, str) or not call_id or row.get('role') != 'tool'
                    or row.get('tool_call_id') != call_id or row.get('is_error')
                    or not key or ids[key] != 1 or not isinstance(row.get('message'), str)
                    or not row.get('context')
                    or any(not isinstance(c, dict) or c.get('type') != 'file'
                           for c in row['context'])):
                break
            reads.append(Read(pos, key, call_id, args['file'], row['message']))
        else:
            if len({read.call_id for read in reads}) == len(calls):
                yield ReadBatch(_id(turn), tuple(reads))


class Projection:
    """Session-local view over the original transcript. Empty means pass-through."""

    def __init__(self):
        self._active: tuple[Fold, ...] = ()

    @property
    def active(self) -> tuple[Fold, ...]:
        """Return the installed, immutable edits for inspection."""
        return self._active

    def snapshot(self, turns, *, protected=(), target_tokens=None) -> Snapshot:
        """Inspect eligible batches and still-valid replacements without changing them."""
        batches = tuple(_read_batches(turns))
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
        available = set(_read_batches(turns))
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
        for batch in _read_batches(turns):
            if batch in replacements:
                for read, message in zip(batch.reads, replacements[batch]):
                    view[read.index] = dict(turns[read.index], message=message, context=[])
        return view

    def restore(self):
        """Discard all replacements and return the number of restored results."""
        count = sum(len(fold.messages) for fold in self.active)
        self._active = ()
        return count

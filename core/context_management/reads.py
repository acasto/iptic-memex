"""Manual tool-output folds and semantic summaries in the current conversation."""

from dataclasses import dataclass
from typing import Callable

from .projection import Fold, Projection, ReadBatch, Snapshot
from .summaries import Summary, exchanges

MIN_READ_CHARS = 1024
RECENT_EXCHANGES = 2
PAGE_CHARS = 4096


def _older_spans(turns):
    """Preserve unfinished work and the two latest completed user exchanges."""
    starts = [i for i, turn in enumerate(turns) if turn.get('role') == 'user']
    completed = []
    for start, end in zip(starts, starts[1:] + [len(turns)]):
        last = turns[end - 1]
        if (last.get('role') == 'assistant' and not last.get('tool_calls')
                and (last.get('meta') or {}).get('kind') != 'tool_result'):
            completed.append((start, end))
    return completed[:-RECENT_EXCHANGES]


def _protected_reads(turns):
    eligible = {i for start, end in _older_spans(turns) for i in range(start, end)}
    return {turn['meta']['id'] for i, turn in enumerate(turns)
            if i not in eligible and turn.get('role') == 'tool'
            and (turn.get('meta') or {}).get('id')}


def read_markers(batch: ReadBatch) -> tuple[str, ...]:
    """Canonical replacement text, also checked when loading a saved view."""
    return tuple(r.marker() for r in batch.reads)


def _status(batch: ReadBatch, snapshot: Snapshot):
    if any(r.turn_id in snapshot.protected for r in batch.reads):
        return 'protected'
    if any(fold.batch == batch for fold in snapshot.active):
        return 'folded'
    if max(len(r.text) for r in batch.reads) < MIN_READ_CHARS:
        return 'small'
    return 'eligible'


@dataclass(frozen=True)
class _Edit:
    """Fold eligible batches, or selectively restore batches by their result IDs."""

    restore_ids: frozenset[str] | None = None
    summarized: frozenset[str] = frozenset()
    token_count: Callable[[str], int] | None = None

    def propose(self, snapshot: Snapshot) -> tuple[Fold, ...]:
        restore = snapshot.protected | (self.restore_ids or frozenset())
        folds = [fold for fold in snapshot.active
                 if not any(r.turn_id in restore for r in fold.batch.reads)]
        if self.restore_ids is None:
            remaining = snapshot.target_tokens
            for batch in snapshot.batches:
                if any(r.turn_id in self.summarized for r in batch.reads):
                    continue
                if _status(batch, snapshot) != 'eligible':
                    continue
                markers = read_markers(batch)
                count = self.token_count or len
                savings = sum(count(r.text) for r in batch.reads) - sum(map(count, markers))
                if savings <= 0:
                    continue
                folds.append(Fold(batch, markers))
                if remaining is not None:
                    remaining -= savings
                    if remaining <= 0:
                        break
        return tuple(folds)


class ManualReads(Projection):
    """Session-local pins and undo groups. All lookups use the current raw chat."""

    mixed = True

    def __init__(self):
        super().__init__()
        self.pins: set[str] = set()
        self.summaries: dict[str, Summary] = {}
        self.undo_groups: list[frozenset[str]] = []

    def restore(self):
        """Reset the manual view, including its pin and undo state."""
        self.summaries.clear()
        self.pins.clear()
        self.undo_groups.clear()
        return super().restore()

    def candidates(self, turns):
        """Yield eligible original exchanges, never a summary of an earlier summary."""
        return exchanges(turns, _older_spans(turns), self.pins)

    def visible_summaries(self, turns):
        """Ignore replacements whose source has been changed, removed or pinned."""
        if self.summaries:
            for span in exchanges(turns, _older_spans(turns), self.pins, selected=self.summaries):
                item = self.summaries.get(span.ids[1])
                if item and item.ids == span.ids and item.source == span.source:
                    yield span, item

    def project(self, turns):
        """Preserve every user message and replace only complete response spans."""
        view = super().project(turns)
        if not self.summaries:
            return view
        result = []
        pos = 0
        for span, item in self.visible_summaries(turns):
            result.extend(view[pos:span.start + 1])
            result.extend(span.trace(turns))
            result.append(item.turn())
            pos = span.end
        result.extend(view[pos:])
        return result

    def _protected(self, turns):
        return self.pins | _protected_reads(turns)

    def inspect(self, turns):
        """List read IDs and states without exposing their contents."""
        snapshot = self.snapshot(turns, protected=self._protected(turns))
        summarized = set()
        for span, item in self.visible_summaries(turns):
            summarized.update(span.ids)
            yield f'{span.ids[1]}  summary  {item.before} → {item.after} estimated tokens'
        for batch in snapshot.batches:
            state = 'summarized' if batch.assistant_id in summarized else _status(batch, snapshot)
            for read in batch.reads:
                label = 'pinned' if read.turn_id in self.pins else state
                name = ' '.join(read.path.split())[:96]
                yield f'{read.turn_id}  {label}  {len(read.text)} chars  {read.tool}  {name}'

    def lookup(self, turns, key):
        """Resolve only a validated native result from this conversation."""
        for batch in self.snapshot(turns).batches:
            for read in batch.reads:
                if read.turn_id == key:
                    return read
        raise ValueError('Unknown result ID. Use /compact inspect.')

    def fold(self, turns, *, tokens_to_save=None, token_count=None):
        """Fold qualifying outputs together in a single undoable operation."""
        before = {r.turn_id for f in self.active for r in f.batch.reads}
        hidden = frozenset(key for span, _ in self.visible_summaries(turns) for key in span.ids)
        self.apply(turns, _Edit(summarized=hidden, token_count=token_count),
                   protected=self._protected(turns), target_tokens=tokens_to_save)
        added = frozenset(r.turn_id for f in self.active for r in f.batch.reads) - before
        if added:
            self.undo_groups.append(added)
        return len(added)

    def pin(self, turns, key, enabled):
        """Pinning a folded result restores the entire native batch immediately."""
        self.lookup(turns, key)
        if enabled:
            self.apply(turns, _Edit(frozenset({key})))
            self.summaries = {k: s for k, s in self.summaries.items() if key not in s.ids}
            self.pins.add(key)
        else:
            self.pins.discard(key)

    def undo(self, turns):
        """Restore the most recent group still visible as folded."""
        current = self.snapshot(turns).active
        ids = {r.turn_id for f in current for r in f.batch.reads}
        summaries = {span.ids[1] for span, _ in self.visible_summaries(turns)}
        while self.undo_groups:
            group = self.undo_groups[-1]
            if group & summaries:
                del self.summaries[next(iter(group & summaries))]
                self.undo_groups.pop()
                return 1
            if group & ids:
                self.apply(turns, _Edit(group))
                self.undo_groups.pop()
                return len(group & ids)
            self.undo_groups.pop()
        return 0

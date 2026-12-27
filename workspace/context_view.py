"""Non-destructive provider views of completed native file reads in one task agent."""


from dataclasses import dataclass

from core.context_management.projection import Fold, Projection, Snapshot


@dataclass(frozen=True)
class _ArchiveRead:
    path: str
    note: str

    def propose(self, snapshot: Snapshot) -> tuple[Fold, ...]:
        """Archive the latest matching batch, preserving earlier folds."""
        for batch in reversed(snapshot.batches):
            if not any(read.path == self.path for read in batch.reads):
                continue
            if any(fold.batch == batch for fold in snapshot.active):
                raise ValueError('Latest matching batch is already compacted')
            messages = [
                f'Archived file read {read.path}. Retrieve with agents history_read '
                f'start={read.index} limit=1.'
                for read in batch.reads
            ]
            messages[0] += ' Agent note (unverified): ' + self.note
            fold = Fold(batch, tuple(messages))
            if _savings(fold) <= 0:
                raise ValueError('The note and references exceed the original read size')
            return (*snapshot.active, fold)
        raise ValueError('No completed text-only file-read batch matches that path')


def _savings(fold):
    return sum(len(r.text) for r in fold.batch.reads) - sum(map(len, fold.messages))


class ReadCompaction(Projection):
    """Expose the workspace archive and retrieval convention to one task agent."""

    def compact(self, turns, path, note):
        """Fold a completed batch and report its original archive positions."""
        if (not isinstance(path, str) or not path or not isinstance(note, str)
                or not 1 <= len(note.strip()) <= 2000):
            raise ValueError('Supply the read file path and a 1–2000 character summary')
        self.apply(turns, _ArchiveRead(path, note.strip()))
        fold = self.active[-1]
        sources = [{'file': r.path, 'history_index': r.index} for r in fold.batch.reads]
        return {'sources': sources, 'result_characters_removed': _savings(fold)}


def largest_tool_results(turns):
    """Rank visible textual results by character count, without logging their content."""
    names = {}
    sizes = []
    for turn in turns:
        for call in turn.get('tool_calls') or ():
            label = call.get('name', '?')
            args = call.get('arguments') or {}
            if label == 'file' and isinstance(args, dict):
                label = f"file {str(args.get('file', ''))[:160]}"
            names[call.get('id') or call.get('call_id')] = label
        meta = turn.get('meta') or {}
        if turn.get('role') == 'tool':
            label = names.get(turn.get('tool_call_id'), '?')
            size = len(turn.get('message') or '')
        elif meta.get('kind') == 'tool_result':
            label = meta.get('tool_name', '?')
            size = len(turn.get('message') or '')
            for entry in turn.get('context') or ():
                body = entry['context'].get().get('content')
                if isinstance(body, str):
                    size += len(body)
        else:
            continue
        sizes.append({'tool': label, 'chars': size})
    return sorted(sizes, key=lambda item: item['chars'], reverse=True)[:3]


def call_metrics(session, event):
    """Optional diagnostics for a task agent; omit unavailable provider measurements."""
    try:
        if event.type == 'provider_started':
            return {'context_size': session.get_params().get('context_size'),
                    'largest_results': largest_tool_results(session.get_context('chat').get())}
        if event.type == 'provider_finished' and event.data.get('status') in ('completed', 'incomplete'):
            usage = session.get_provider().get_usage() or {}
            return {key: usage[key] for key in ('turn_in', 'turn_cached')
                    if type(usage.get(key)) is int}
    except Exception:
        # A backend can omit usage or expose opaque context. Observing must not stop execution.
        pass
    return {}

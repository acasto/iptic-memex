"""Immutable summaries of complete, non-overlapping historical exchanges."""

from collections import Counter
from dataclasses import dataclass
import hashlib
import json

from .projection import ReadBatch, _id, _read_batches


@dataclass(frozen=True)
class Exchange:
    """A user message and its closed text response, including native tool results."""

    start: int
    end: int
    ids: tuple[str, ...]
    transcript: str
    excerpts: str
    traced_batches: tuple[ReadBatch, ...]

    def trace(self, turns):
        """Keep command and web invocations and paired results even after summarization."""
        for batch in self.traced_batches:
            yield turns[batch.reads[0].index - 1]
            for result in batch.reads:
                yield dict(turns[result.index], message=result.marker(), context=[])

    @property
    def source(self):
        return hashlib.sha256(self.transcript.encode()).hexdigest()


def summary_message(text):
    """Mark helper text as an unverified assistant handoff."""
    return '[Unverified summary of earlier assistant work]\n' + text


@dataclass(frozen=True)
class Summary:
    """Frozen assistant context. The first ID is the preserved user turn."""

    ids: tuple[str, ...]
    source: str
    text: str
    before: int
    after: int

    def turn(self):
        """Create a fresh assistant message without provider continuation metadata."""
        return {
            'role': 'assistant',
            'message': summary_message(self.text),
            'meta': {'id': self.ids[-1], 'kind': 'summary', 'source_ids': list(self.ids)},
        }


def exchanges(turns, spans, pins, *, selected=None):
    """Only replace complete text responses and validated read-only or command batches."""
    counts = Counter(_id(row) for row in turns)
    batches = {batch.reads[0].index - 1: batch
               for batch in _read_batches(turns, mixed=True) if not batch.other_calls}
    for start, end in spans:
        if selected is not None and _id(turns[start + 1]) not in selected:
            continue
        rows = turns[start:end]
        ids = tuple(map(_id, rows))
        if any(not key or counts[key] != 1 or key in pins for key in ids):
            continue
        if any(not isinstance(row.get('message'), str) for row in rows):
            continue
        if any(row.get('context') and row.get('role') != 'tool' for row in rows[1:]):
            continue
        # Accept zero or more contiguous tool batches followed by a plain answer.
        pos = start + 1
        traced_batches = []
        while pos in batches:
            batch = batches[pos]
            if any(r.tool != 'file' for r in batch.reads):
                traced_batches.append(batch)
            pos += 1 + len(batch.reads)
        if pos != end - 1 or not rows[-1]['message'].strip():
            continue
        records = []
        excerpts = []
        for key, row in zip(ids, rows):
            record = {'id': key, 'role': row['role'], 'message': row['message']}
            if row.get('tool_calls'):
                record['tool_calls'] = row['tool_calls']
            if row.get('tool_call_id'):
                record['tool_call_id'] = row['tool_call_id']
                # Native results often start with a JSON receipt before the file body.
                content = row['message']
                receipt, sep, body = content.partition('\n\n')
                if sep and receipt.startswith('{') and body.strip():
                    content = body
                quote = content.strip()[:160].split('\n', 1)[0]
                if quote:
                    excerpts.append(f'{key}: {json.dumps(quote, ensure_ascii=False)}')
            records.append(record)
        evidence = '\n'.join(excerpts)
        yield Exchange(start, end, ids, json.dumps(records, sort_keys=True, ensure_ascii=False),
                       evidence, tuple(traced_batches))

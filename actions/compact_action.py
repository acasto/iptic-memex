"""Interactive commands for non-destructive read compaction."""

from app.compaction import summarize
from core.context_management.reads import ManualReads, PAGE_CHARS
from base_classes import Completed, StepwiseAction


class CompactAction(StepwiseAction):
    """Manage the active view. Only explicit summarization calls a model."""

    def __init__(self, session):
        self.session = session

    def start(self, args=None, content=None):
        """Run one explicit user operation."""
        try:
            message = self._execute(list(args or ['fold']))
        except ValueError as exc:
            self.session.ui.emit('warning', {'message': str(exc)})
            return Completed({'ok': False, 'error': str(exc)})
        self.session.ui.emit('status', {'message': message})
        return Completed({'ok': True, 'message': message})

    def _execute(self, args):
        op, *rest = args
        chat = self.session.get_context('chat')
        if not chat:
            raise ValueError('No conversation to compact.')
        turns = chat.get('all')
        view = getattr(self.session, 'context_projection', None)
        if view is None:
            view = ManualReads()
        elif not isinstance(view, ManualReads):
            raise ValueError('This session already has a different context strategy.')
        if op == 'inspect':
            if not rest:
                return ('\n'.join(view.inspect(turns))
                        or 'No eligible file, command, search or fetch results to inspect.')
            if len(rest) > 2 or rest[0] not in ('original', 'active'):
                raise ValueError('Use /compact inspect [original|active] [offset].')
            rows = turns if rest[0] == 'original' else chat.get()
            text = '\n'.join(_turn_text(row) for row in rows)
            return _page(text, rest, 'inspect') if text else 'Empty conversation.'
        if op == 'read':
            if len(rest) not in (1, 2):
                raise ValueError('Use /compact read ID [offset]. Find IDs with /compact inspect.')
            read = view.lookup(turns, rest[0])
            return _page(read.text, rest, 'read')
        if op in ('fold', 'summarize') and not rest:
            if self.session.get_params().get('context_sent', 'all') != 'all':
                raise ValueError('Manual compaction requires context_sent = all.')
        if op == 'summarize' and not rest:
            item = summarize(self.session, chat, view)
            message = (f'Summarized {item.ids[1]} from {item.before} to {item.after} '
                       'estimated tokens. Use /compact inspect active or /compact undo.')
        elif op == 'fold' and not rest:
            count = view.fold(turns)
            noun = 'result' if count == 1 else 'results'
            if count:
                message = f'Folded {count} tool {noun}. Use /compact inspect or /compact undo.'
            else:
                message = ('No eligible tool outputs to fold. The last two completed exchanges '
                           'and current work are protected. Use /compact inspect for details.')
        elif op == 'undo' and not rest:
            message = f'Restored {view.undo(turns)} compacted items.'
        elif op in ('pin', 'unpin') and len(rest) == 1:
            view.pin(turns, rest[0], op == 'pin')
            message = ('Pinned ' if op == 'pin' else 'Unpinned ') + rest[0]
        else:
            raise ValueError('Use /compact, fold, summarize, inspect, read ID [offset], pin ID, unpin ID or undo.')
        self.session.context_projection = view
        return message


def _turn_text(row):
    """Show transcript messages and native tool links without serializing attachments."""
    key = (row.get('meta') or {}).get('id', '?')
    calls = ', '.join(f"{c.get('name')}({c.get('id') or c.get('call_id')})"
                      for c in row.get('tool_calls') or [] if isinstance(c, dict))
    link = calls or row.get('tool_call_id') or ''
    return f"[{key} {row.get('role')} {link}] {row.get('message') or ''}"


def _page(text, args, operation):
    offset = int(args[1]) if len(args) == 2 else 0
    if offset < 0 or offset >= len(text):
        raise ValueError('Offset outside the requested text.')
    end = min(offset + PAGE_CHARS, len(text))
    page = text[offset:end]
    if end < len(text):
        page += f'\nNext page: /compact {operation} {args[0]} {end}'
    return page

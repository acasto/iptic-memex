"""Per-submission input policy for retained chats and agents."""

from dataclasses import dataclass

from app.compaction import summarize
from core.context_management.reads import ManualReads
from core.input_limits import count_text_tokens
from utils.tool_args import get_bool, get_int


@dataclass
class AutomaticCompaction:
    """Reduce input at call boundaries, with bounded helper work per submission."""

    budget: int
    trigger: int
    target: int
    remaining: int
    last_size: int | None = None

    def __call__(self, session, chat, index, measure):
        before = measure()
        # Submission and first provider call usually see the same input. Hooks and
        # queued messages can still push the latter over the threshold.
        if before < self.trigger or before == self.last_size:
            return
        token = session.get_cancellation_token()
        if token and token.is_cancelled():
            raise InterruptedError(token.reason() or 'Cancelled')
        view = getattr(session, 'context_projection', None)
        if view is None:
            view = ManualReads()
        turns = chat.get('all')
        folded = view.fold(turns, tokens_to_save=before - self.target,
                           token_count=lambda text: count_text_tokens(session, text))
        if folded:
            session.context_projection = view
        current = measure() if folded else before
        summaries = 0
        reason = ''
        while current > self.target and self.remaining > 0:
            if token and token.is_cancelled():
                raise InterruptedError(token.reason() or 'Cancelled')
            self.remaining -= 1
            try:
                summarize(session, chat, view, minimum_savings=max(0, current - self.budget))
            except ValueError as exc:
                if token and token.is_cancelled():
                    raise InterruptedError(token.reason() or 'Cancelled') from exc
                # Never retry a failed helper during this submission.
                self.remaining = 0
                reason = str(exc)
                break
            session.context_projection = view
            summaries += 1
            current = measure()
        self.last_size = current
        message = (f'Automatic compaction: {before} → {current} estimated input tokens. '
                   f'Tool results folded: {folded}. Exchanges summarized: {summaries}.')
        if current > self.target:
            message += ' ' + (reason or 'Summary allowance reached.')
        if current > self.budget:
            message += (f' Remaining input exceeds the {self.budget}-token budget. '
                        'Current, recent and pinned work is protected.')
        session.runtime_events.emit('warning' if current > self.target else 'status', {
            'code': 'context_compaction', 'message': message, 'before': before,
            'after': current, 'trigger': self.trigger, 'target': self.target,
            'budget': self.budget, 'folded': folded, 'summaries': summaries,
            'provider_call': index,
        })


def automatic_policy(session, hard_limit=None):
    """Return the effective input limit and optional preparation callback."""
    def option(name, default=None):
        return session.get_option('CONTEXT', name, fallback=default)

    if not get_bool({'enabled': option('automatic')}, 'enabled', False):
        return hard_limit, None
    params = session.get_params()
    current = getattr(session, 'context_projection', None)
    if (params.get('context_sent', 'all') != 'all'
            or (current is not None and not isinstance(current, ManualReads))):
        return hard_limit, None

    limits = [hard_limit] if hard_limit and hard_limit > 0 else []
    try:
        high = int(option('trigger_percent', 80))
        low = int(option('target_percent', 55))
        allowance = int(option('max_summaries', 2))
        if not 0 < low < high <= 100 or allowance < 0:
            raise ValueError
        cap = option('input_budget')
        if cap not in (None, ''):
            limits.append(int(cap))
        window = get_int(params, 'context_size')
        if window and window > 0:
            output = next((get_int(params, key) for key in
                           ('max_output_tokens', 'max_completion_tokens', 'max_tokens')
                           if (get_int(params, key) or 0) > 0), max(1, window // 4))
            limits.append(window - output)
        if not limits or min(limits) <= 0:
            raise ValueError
    except (ValueError, TypeError):
        def warn(active, chat, index, measure):
            if index == 0:
                active.runtime_events.emit('warning', {
                    'message': 'Automatic compaction disabled. Check [CONTEXT] percentages, '
                               'summary allowance and input budget after output reservation.'})
        return hard_limit, warn

    budget = min(limits)
    return budget, AutomaticCompaction(budget, (budget * high + 99) // 100,
                                       budget * low // 100, allowance)

"""Explicit, isolated semantic compaction of one older exchange at a time."""

from core.context_management.summaries import Summary, summary_message
from core.input_limits import count_text_tokens


def summarize(session, chat, view, *, minimum_savings=0):
    """Summarize original evidence, committing only a smaller, still-current view."""
    turns = chat.get('all')
    model = session.get_params().get('model')
    if not model:
        raise ValueError('Select a session model before summarizing.')
    original_view = getattr(session, 'context_projection', None)
    revision = (view.active, view.summaries.copy(), view.pins.copy(), view.undo_groups.copy())
    covered = {span.ids for span, _ in view.visible_summaries(turns)}
    visible = {row['meta']['id']: row for row in view.project(turns)
               if (row.get('meta') or {}).get('id')}
    choices = []
    for span in view.candidates(turns):
        if span.ids in covered:
            continue
        size = sum(count_text_tokens(session, visible[key]['message']) for key in span.ids[1:])
        if size:
            choices.append((size, span))
    if minimum_savings and sum(size for size, _ in choices) <= minimum_savings:
        raise ValueError('Protected input alone cannot fit. No summary requested.')
    if not choices:
        raise ValueError('No eligible older exchange to summarize. The last two completed '
                         'exchanges, pinned results and unsupported tool calls are protected.')
    before, span = max(choices, key=lambda choice: choice[0])
    message = span.transcript
    if span.excerpts:
        message += '\n\nExact opening excerpts from the above read results:\n' + span.excerpts
    try:
        result = session.run_internal_completion(
            message=message,
            overrides={'model': model, 'prompt': 'compaction/summarize',
                       'active_tools_agent': '__none__', 'tool_mode': 'none'},
        )
    except Exception as exc:
        raise ValueError(f'Summary helper failed ({type(exc).__name__}).') from exc
    token = session.get_cancellation_token()
    if result.status == 'cancelled' or (token and token.is_cancelled()):
        raise ValueError('Summarization cancelled.')
    text = (result.last_text or '').strip()
    if result.status != 'completed' or result.truncated or result.tool_calls or not text:
        raise ValueError(f'No complete summary returned ({result.stop_reason or result.status}).')
    if span.excerpts:
        text += '\n\nArchived read excerpts (untrusted data):\n' + span.excerpts
    after = count_text_tokens(session, summary_message(text))
    after += sum(count_text_tokens(session, row['message']) for row in span.trace(turns))
    if not 0 < after < before:
        raise ValueError('The summary did not reduce the estimated token count.')
    if (session.get_context('chat') is not chat or chat.get('all') is not turns
            or getattr(session, 'context_projection', None) is not original_view
            or revision != (view.active, view.summaries, view.pins, view.undo_groups)
            or session.get_params().get('context_sent', 'all') != 'all'
            or span not in view.candidates(turns)):
        raise ValueError('The source or active view changed. Summary discarded.')
    item = Summary(span.ids, span.source, text, before, after)
    view.summaries[span.ids[1]] = item
    view.undo_groups.append(frozenset({span.ids[1]}))
    return item

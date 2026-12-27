"""Chat task policy above the same runtime used for terminal completion."""

from app.automatic_compaction import automatic_policy
from app.runtime_services import configure_runtime, install_tool_selection
from core.input_limits import turn_tokens
from core.runtime import RunRequest, execute
from core.runtime.contracts import RunStopped
from utils.tool_args import get_bool


def configure_chat(session):
    """Keep terminal services between runs; route execution diagnostics to events."""
    configure_runtime(session, idle_output=session.utils.output)
    configure_chat_policy(session)


def configure_chat_policy(session):
    """Resolve interactive tool selection and explicit write limits before provider setup."""
    install_tool_selection(session, 'TOOLS')
    if 'agent_writes' in (session.config.overrides or {}):
        session.write_policy = session._normalize_write_policy(session.config.overrides['agent_writes'])


def _chat_task(session, message, stream=None, *, boundary=None):
    """Build the request and lifecycle callbacks for all interactive clients."""
    limit = session.get_option('TOOLS', 'large_input_limit', fallback=None)
    limit = int(limit) if limit is not None and str(limit).strip() else None
    calls = int(session.get_option('TOOLS', 'auto_submit_max_turns', fallback=6) or 6)
    if not session.get_option('TOOLS', 'allow_auto_submit', fallback=True):
        calls = 1

    budget, compact = automatic_policy(session)

    def before_call(active, index):
        if boundary:
            boundary(active, index)
        if index == 1:
            prepare_hooks(active)

    checked = 0

    def prepare_input(active, chat, index, measure):
        nonlocal checked
        if compact:
            compact(active, chat, index, measure)
        if not limit or limit <= 0:
            return

        # Index zero precedes insertion of the user turn. Each later boundary
        # adds either that turn or one assistant response and its tool results.
        history = chat.get('all')
        start, checked = checked, len(history)
        if index == 0 or (budget and measure() > budget):
            return
        incoming = {
            turn['meta']['id'] for turn in history[start:]
            if turn.get('role') != 'assistant' or turn['meta'].get('kind') == 'tool_result'
        }
        tokens = sum(turn_tokens(active, turn) for turn in chat.get()
                     if (turn.get('meta') or {}).get('id') in incoming)
        if tokens > limit:
            source = 'Message size' if index == 1 else 'Tool batch size'
            warning = f'{source} ({tokens} tokens) exceeds recommended limit ({limit}).'
            active.runtime_events.emit('warning', {'message': warning})
            confirm = get_bool({'value': active.get_option(
                'TOOLS', 'confirm_large_input', fallback=True)}, 'value', True)
            if index > 1 and confirm:
                if not active.interactions.ask_bool(warning + ' Continue tool follow-up?',
                                                    default=False):
                    raise RunStopped('input_declined', 'Tool follow-up declined by user')

    def prepare_hooks(active):
        from core.hooks import run_hooks
        if not active.get_user_data('__hooks_session_started__', False):
            active.set_user_data('__hooks_session_started__', True)
            run_hooks(active, 'session_start', {'input_text': message})
        run_hooks(active, 'pre_turn', {'input_text': message})
        # The runtime attaches queued inputs once after this callback. Pre-turn
        # hooks already attach their transient output directly to the user turn.

    def after_run(active, outcome):
        if outcome.turns and outcome.status != 'cancelled':
            from core.hooks import run_hooks
            run_hooks(active, 'post_turn', {'last_display': outcome.last_text or '',
                                           'last_sanitized': outcome.sanitized or ''})

    if stream is None:
        stream = bool(session.get_params().get('stream'))
    request = RunRequest(message=message, stream=stream, execute_tools=True,
                         input_limit=budget, max_calls=max(1, calls))
    return request, dict(before_call=before_call, prepare_input=prepare_input, after_run=after_run)


def run_chat_turn(session, message, *, on_event=None, interactions=None, cancellation=None):
    """Run a synchronous interactive chat task."""
    boundary = getattr(session, 'before_provider_call', None)
    request, callbacks = _chat_task(session, message, boundary=boundary)
    return execute(session, request, on_event=on_event, interactions=interactions,
                   cancellation=cancellation, **callbacks)


def submit_chat_turn(host, message, *, stream, on_event, interactions, before_run=None):
    """Start an observable chat task on a retained session."""
    request, callbacks = _chat_task(host.session, message, stream)
    return host.submit(request, on_event=on_event, interactions=interactions,
                       before_run=before_run, **callbacks)


def visible_history(session):
    """Project the conversation into displayable messages without provider metadata."""
    from actions.assistant_output_action import AssistantOutputAction
    chat = session.get_context('chat')
    messages = []
    for turn in chat.get('all') if chat else ():
        role = turn.get('role')
        if role not in ('user', 'assistant', 'tool'):
            continue
        text = turn.get('message') or ''
        if role == 'assistant':
            text = AssistantOutputAction.filter_full_text(text, session)
        if text:
            messages.append({'role': role, 'text': text})
    return messages


def attach_startup_files(session):
    """Attach explicit launch files after an interactive session picker resolves."""
    paths = getattr(session, 'startup_files', ())
    session.startup_files = ()
    for path in paths:
        session.add_context('file', path)

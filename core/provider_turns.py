"""Provider transcript views for tool media, without altering stored history."""


def provider_turns(turns):
    """Deliver tool-created images through existing user-image encoders.

    Tool results remain tool results in domain history. Providers needing images
    in user content get a media-only input after the entire native tool batch,
    preserving the contiguous tool-result messages required by their protocols.
    """
    pending = []

    def media():
        return {'role': 'user', 'message': '', 'context': list(pending),
                'meta': {'kind': 'tool_media'}}

    for turn in turns:
        role = turn.get('role')
        pseudo = (turn.get('meta') or {}).get('kind') == 'tool_result'
        if pending and role != 'tool':
            yield media()
            pending.clear()
        if role == 'tool' or pseudo:
            images = [context for context in turn.get('context') or [] if context.get('type') == 'image']
            pending.extend(images)
            if pseudo and images:
                turn = dict(turn, context=[c for c in turn.get('context') or [] if c.get('type') != 'image'])
        yield turn
    if pending:
        yield media()


def select_turn_window(turns, context_sent='all'):
    """Apply the configured history window to actual or prospective turns."""
    if context_sent in ('none', 'last_1'):
        return turns[-1:]
    if context_sent == 'all':
        return turns
    parts = context_sent.split('_')
    if len(parts) == 2 and parts[1].isdigit():
        count = int(parts[1])
        if parts[0] == 'first':
            return turns[:count]
        if parts[0] == 'last':
            return turns[-count:]
    return turns


def session_turn_window(session, turns):
    """Use the same transcript projection for provider assembly and input estimates."""
    # Archive positions refer to the full transcript, even with a legacy last_N window.
    view = getattr(session, 'context_projection', None)
    if view is not None:
        turns = view.project(turns)
    window = select_turn_window(turns, session.get_params().get('context_sent', 'all'))
    projection = getattr(session, 'project_provider_turns', None)
    return projection(window) if projection else window

"""Select a session default without changing provider or user settings."""

from actions.assistant_websearch_tool_action import MODES, search_mode
from base_classes import Completed, StepwiseAction


class SetSearchAction(StepwiseAction):
    def __init__(self, session):
        self.session = session

    @staticmethod
    def choices(session, prefix=''):
        return [mode for mode in MODES if mode.startswith(prefix)]

    def start(self, args=None, content=None):
        choice = args[0] if args else self.session.ui.ask_choice(
            'Default web search mode', list(MODES), default='basic')
        return self._select(choice)

    def resume(self, state_token, response):
        if isinstance(response, dict):
            response = response.get('response')
        return self._select(response)

    def _select(self, choice):
        if not choice:
            return Completed({'ok': True, 'cancelled': True})
        try:
            mode = search_mode(choice)
        except ValueError as exc:
            self.session.ui.emit('error', {'message': str(exc)})
            return Completed({'ok': False, 'error': str(exc)})
        self.session.set_option('search_model', mode)
        self.session.ui.emit('status', {'message': f'Default web search mode is {mode}.'})
        return Completed({'ok': True, 'mode': mode})

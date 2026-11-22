import time


class GameCommentary:
    """One optional observation, superseded by a newer turn or viewer input."""
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.pending = None

    @staticmethod
    def valid(event, current):
        # Scope is chosen alongside the line. A new round always invalidates it.
        before = event.get('progress', {})
        return before.get('round') == current.get('round') and (
            event.get('scope') == 'round' or before.get('moment') == current.get('moment'))

    def offer(self, text, *, evidence=None, progress=None, scope='moment'):
        if isinstance(text, str) and text.strip():
            self.pending = (self.clock(), {'text': text.strip()[:700],
                            'kind': 'commentary', 'evidence': evidence,
                            'scope': scope if scope == 'round' else 'moment',
                            'progress': dict(progress or {})})

    def take(self, *, viewer_waiting=False):
        pending, self.pending = self.pending, None
        if pending and not viewer_waiting and self.clock() - pending[0] < 15:
            return pending[1]

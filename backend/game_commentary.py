import time


class GameCommentary:
    """One optional observation, superseded by a newer turn or viewer input."""
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.pending = None

    def offer(self, text, *, evidence=None):
        if isinstance(text, str) and text.strip():
            self.pending = (self.clock(), {'text': text.strip()[:700],
                            'kind': 'commentary', 'evidence': evidence})

    def take(self, *, viewer_waiting=False):
        pending, self.pending = self.pending, None
        if pending and not viewer_waiting and self.clock() - pending[0] < 15:
            return pending[1]

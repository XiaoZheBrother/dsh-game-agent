"""Read-only, run-scoped lookup over an ordered activity log."""
import json
from pathlib import Path


class ReceiptArchive:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.run = json.loads(self.path.read_text('utf-8-sig'))
        self.boards = {b['decision']:b for b in self.run.get('boardByDecision',[])}
        self.catalog = []
        self._entries = {}
        counts = {}
        for step, event in enumerate(self.run['decisions'], 1):
            attempt = event['attemptId']
            if event['runId'] != self.run['runId']:
                raise ValueError('Event belongs to a different run')
            counts[attempt] = counts.get(attempt, 0) + 1
            ref = f"{self.run['runId']}/{attempt}/{step}"
            stored = event.get('actionId')
            if stored is not None and stored != f"{attempt}/{step}":
                raise ValueError('Action ID does not match its source')
            entry = dict(ref=ref, level=event.get('level'), step=step,
                         attemptStep=counts[attempt], action=event.get('action'),
                         selectedTarget=event.get('target'))
            self.catalog.append(entry)
            self._entries[ref] = (entry, event)

    def read(self, ref):
        entry, event = self._entries[ref]
        fields = ('actionId','actionReceipt','target','aimPoint','keypressSent','hookStarted',
                  'dispatchReason','timeChecks','receipt','observation','planningInput')
        record = {k:event[k] for k in fields if k in event}
        board=self.boards.get(entry['step'])
        selection=None
        if board and all(board.get(k)==event.get(k) for k in ('runId','attemptId','level')):
            selection=next((item for item in board['state']['items'] if item['id']==event.get('target')),None)
        return dict(**entry,selectedObjectAtDecision=selection,source=f"{self.path}#/decisions/{entry['step']-1}",
                    original=record,statedReason=event.get('reason'))

    def by_step(self, step):
        if type(step) is not int or not 1 <= step <= len(self.catalog):
            raise ValueError('Invalid global step number')
        return self.read(self.catalog[step-1]['ref'])

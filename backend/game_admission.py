"""Match-local admission for roles sharing a model. No provider setting or game policy."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from math import isfinite
from time import time

from game_world import repeated_notice


@dataclass(frozen=True)
class Pace:
    starts: int
    windowSec: float
    reserve: int = 0
    burst: int = 1

    def __post_init__(self):
        if (
            any(type(n) is not int for n in (self.starts, self.reserve, self.burst))
            or self.reserve < 0
            or not 1 <= self.burst <= self.starts - self.reserve
            or type(self.windowSec) not in (int, float)
            or not isfinite(self.windowSec)
            or self.windowSec <= 0
        ):
            raise ValueError("Invalid game request pacing")

    @property
    def spacing(self):
        return self.windowSec / (self.starts - self.reserve)


def parse_pacing(config):
    if not isinstance(config, dict) or not all(
        isinstance(model, str) and model.strip() and isinstance(rule, dict)
        for model, rule in config.items()
    ):
        raise ValueError("Expected requestPacing by model")
    return {model: Pace(**rule) for model, rule in config.items()}


class Window:
    """Bound rolling starts. Idle credit permits a small burst, not a catch-up stampede.
    Discrete changes can take reserved slots without waiting for normal credit.
    """

    def __init__(self, pace):
        self.pace = pace
        self.starts = deque()
        self.regular = deque()
        self.next_regular = 0.0

    def delay(self, now, urgent):
        rule = self.pace
        for history in (self.starts, self.regular):
            while history and now >= history[0] + rule.windowSec:
                history.popleft()
        limit = rule.starts - rule.reserve
        # A series of subtitles is also a burst. Allow only the reserved
        # advance, so a burst cannot spend the entire next minute at once.
        credit = rule.burst - 1 + (rule.reserve if urgent else 0)
        due = self.next_regular - credit * rule.spacing
        if len(self.starts) >= rule.starts:
            due = max(due, self.starts[-rule.starts] + rule.windowSec)
        if not urgent and len(self.regular) >= limit:
            due = max(due, self.regular[-limit] + rule.windowSec)
        return max(0.0, due - now)

    def charge(self, now, urgent=False):
        self.starts.append(now)
        if not urgent:
            self.regular.append(now)
        # Unmetered retries can be reported together. Never carry emergency
        # debt into an otherwise idle window.
        self.next_regular = min(
            max(now, self.next_regular) + self.pace.spacing,
            now + min(self.pace.windowSec, (self.pace.burst + self.pace.reserve) * self.pace.spacing),
        )


@dataclass
class Ticket:
    name: str
    queued: float
    cursor: int
    controls: bool
    urgent: str | None = None
    last_notice: dict | None = None
    owner_urgent: bool = False


class Admission:
    """One lightweight ticket per participant. Acquire *before* taking the snapshot.
    Waiting does not hold the observation or action writer lock.
    """

    def __init__(self, rt, model, pace, priority_signals, *, primary=None, fast_signals=(), urgent_for=None):
        self.rt, self.model = rt, model
        self.window = Window(pace) if pace else None
        self.primary = primary
        self.fast_signals = frozenset(fast_signals)
        self.urgent_for = urgent_for
        self.priority_signals = set(priority_signals) | {"viewer-command"}
        self.waiters = {}
        self.retrying = set()

    def retry(self, role):
        # Codex owns reattempts. Do not open more turns behind an active 429.
        with self.rt.cv:
            self.retrying.add(role)
            self.rt.cv.notify_all()

    def done(self, role):
        with self.rt.cv:
            if role in self.retrying:
                self.retrying.remove(role)
                if self.window:
                    # A server-side retry also consumed a request. Resume gradually.
                    self.window.charge(self.rt.clock(), urgent=True)
                self.rt.cv.notify_all()

    def _head(self):
        spacing = self.window.pace.spacing if self.window else 0
        for ticket in self.waiters.values():
            if ticket.controls:
                for event in self.rt.events[ticket.cursor :]:
                    if event["kind"] == "hud":
                        same = repeated_notice(ticket.last_notice, event)
                        ticket.last_notice = event
                        if same:
                            continue
                    routed = self.urgent_for and self.urgent_for(ticket.name, event)
                    if routed:
                        ticket.owner_urgent = True
                    if event["kind"] in self.priority_signals or (
                        ticket.name == self.primary and event["kind"] in self.fast_signals
                    ) or routed:
                        ticket.urgent = event["kind"]
                ticket.cursor = len(self.rt.events)

        # Bounded priority: even a flood of new events must not starve an observer.
        def rank(t):
            return t.queued - (spacing or 0.5) * (int(t.controls) + 2 * bool(t.urgent))

        # Preserve the primary's slot. On adapters that route emergencies to
        # specific controllers, another owner may also use a reserved slot.
        # Observers and a role's own retries cannot start a second request.
        if self.retrying:
            return min((t for t in self.waiters.values() if t.name not in self.retrying
                        and (t.name == self.primary or (t.controls and t.owner_urgent))),
                       key=rank, default=None)
        head = min(self.waiters.values(), key=rank)
        if self.window and not head.urgent:
            now = self.rt.clock()
            if self.window.delay(now, False) and not self.window.delay(now, True):
                # Only bypass a mature ticket while a reserved slot is free.
                if len(self.window.starts) - len(self.window.regular) < self.window.pace.reserve:
                    return min((t for t in self.waiters.values() if t.urgent), key=rank, default=head)
        return head

    def admit(self, role, cursor, *, closed=None, ready=None):
        rt = self.rt
        with rt.cv:
            ticket = Ticket(role.name, rt.clock(), cursor, role.controls)
            if role.name in self.waiters:
                raise RuntimeError("Overlapping request in one role")
            self.waiters[role.name] = ticket
            try:
                while not rt.end.is_set() and not (closed and closed()):
                    if self._head() is not ticket or (ready and not ready()):
                        rt.cv.wait()
                        continue
                    now = rt.clock()
                    delay = self.window.delay(now, bool(ticket.urgent)) if self.window else 0
                    if delay > 0:
                        rt.cv.wait(delay)
                        continue
                    if self.window:
                        self.window.charge(now, bool(ticket.urgent))
                    return dict(
                        at=time(),
                        model=self.model,
                        queuedMs=round(1000 * (now - ticket.queued), 2),
                        priority=ticket.urgent,
                        concurrentRetries=sorted(self.retrying),
                    )
            finally:
                self.waiters.pop(role.name, None)
                rt.cv.notify_all()

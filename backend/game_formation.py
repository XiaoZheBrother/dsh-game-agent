"""Optional, match-local formation policies. No model, map, unit class or native writer.

Scopes are compiled by an adapter which supplies identities, points and a metric.
The coordinator only binds *new* members on an independent observation. It never
chooses an order or invokes a game tool. Callers hold the existing writer lock.
"""

from copy import deepcopy
from dataclasses import dataclass, field


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _names(values):
    return (isinstance(values, list) and all(isinstance(i, str) and i.strip() for i in values)
            and len(set(values)) == len(values))


def check_minimum(scope):
    if "minMembers" in scope and (
        scope.get("mode", "group") != "group"
        or not _integer(scope["minMembers"], 1, len(scope["units"]))
    ):
        raise ValueError("minMembers requires group and a quorum within the original roster")


def flexible(scope):
    """A quorum tolerates permanent losses, never a convenient visible subset."""
    return scope.get("mode") == "available" or "minMembers" in scope or "_intake" in scope


def viable(scope, size):
    if intake := scope.get("_intake"):
        return bool(size or (not intake.continuing and intake.remaining))
    return size >= scope.get("minMembers", 1)


def retain(binding, keep):
    """A journey continues only for the same still-bound members of its actual order."""
    scope, bound = binding
    if keep == bound:
        return binding
    if "minMembers" in scope and (trip := scope.get("_journey")) and trip.traveling:
        key, tick, original, index = trip.traveling
        survivors = tuple(uid for uid in original if uid in keep)
        if viable(scope, len(survivors)):
            trip = deepcopy(trip)
            trip.traveling = key, tick, survivors, index
            scope = dict(scope, _journey=trip)
    return dict(scope, units=list(keep)), keep


@dataclass
class Escort:
    """References are read-only. Distances never grant control or choose a response."""
    peers: dict
    limit: int
    resume: int
    allowed: tuple | None
    rally: bool
    state: str = "unknown"
    gap: int | None = None
    positions: dict = field(default_factory=dict)
    generation: int = 0
    separated: bool = False
    checked_at: int = -1
    apart_at: int = -1
    joined_at: int = -1
    uncertain: bool = False

    @classmethod
    def compile(cls, scope, bind):
        spec = scope["escort"]
        if not isinstance(spec, dict) or spec.keys() - {"peers", "maxGap", "resumeGap", "apartActions", "rally"}:
            raise ValueError("invalid escort parameters")
        ids = spec.get("peers")
        if not _names(ids) or not 1 <= len(ids) <= 64 or set(ids).intersection(scope["units"]):
            raise ValueError("escort.peers must be distinct, separate known members")
        limit = spec.get("maxGap")
        resume = spec.get("resumeGap", limit)
        if not _integer(limit, 0, 65535) or not _integer(resume, 0, limit):
            raise ValueError("require 0 <= resumeGap <= maxGap")
        allowed = None
        if "apartActions" in spec:
            values = spec["apartActions"]
            if not _names(values) or not set(values).issubset(scope["actions"]):
                raise ValueError("apartActions must be a subset of the original actions")
            allowed = tuple(values)
        rally = spec.get("rally", False)
        if type(rally) is not bool:
            raise ValueError("escort.rally must be boolean")
        return cls(bind(ids), limit, resume, allowed, rally)

    def measure(self, units, points, valid, distance):
        peers = {k: v for k, v in self.peers.items() if valid(k, v)}
        positions = {k: points[k] for k in peers if k in points}
        gap = None
        if not peers:
            state = "lost"
        elif not units or positions.keys() != peers.keys() or any(k not in points for k in units):
            state = "unknown"
        else:
            gap = max(min(distance(points[k], pos) for pos in positions.values()) for k in units)
            state = self._distance_state(gap)
        return state, gap, positions, peers

    def _distance_state(self, gap):
        if self.uncertain and self.resume < gap <= self.limit:
            return "unknown"
        return "apart" if gap > (self.resume if self.separated else self.limit) else "together"

    def update(self, measured, tick):
        """Two observation streams share a roster. Older evidence can only restrict it."""
        state, gap, positions, peers = measured
        lost = self.peers.keys() != peers.keys()
        late = tick < self.checked_at
        # A later regroup cannot rehabilitate a ballot which crossed an
        # interruption. Report the edge even if the final state is identical.
        crossed = late and (gap is None or (gap > self.limit and tick > self.apart_at)
                            or (gap <= self.resume and self.separated and tick > self.joined_at))
        if gap is not None:
            if gap > self.limit:
                self.apart_at = max(self.apart_at, tick)
            elif not late and gap <= self.resume:
                self.joined_at = tick
            if not late and (gap <= self.resume or gap > self.limit):
                self.uncertain = False
        if late:
            if lost:
                # The nearest peer on the newer read might be one of the
                # departed. Do not reuse its distance or rally destination.
                state, gap, positions = ("unknown" if peers else "lost"), None, {}
                self.joined_at = -1
                # The surviving peers might have been out of range. A
                # distance in the hysteresis band cannot establish either branch.
                self.uncertain = True
            else:
                state, gap, positions = self.state, self.gap, self.positions
        self.checked_at = max(self.checked_at, tick)
        self.separated = self.apart_at >= 0 and self.apart_at >= self.joined_at
        if gap is not None:
            state = self._distance_state(gap)
        changed = self.state != state or lost or crossed
        self.state, self.gap, self.positions, self.peers = state, gap, positions, peers
        if changed:
            self.generation += 1
        return changed

    def public(self):
        return dict(state=self.state, gap=self.gap, peers=list(self.peers),
                    positions=deepcopy(self.positions), generation=self.generation)

    def actions(self, original, state):
        if self.allowed is None or state == "together":
            return original
        return list(self.allowed) if state == "apart" else []


@dataclass
class Intake:
    """One admission per first sighting, never proof of a particular production order."""
    types: frozenset
    limit: int
    center: object
    radius: int
    locate: bool
    admitted: dict = field(default_factory=dict)
    reserved: str | None = None
    continuing: bool = False
    excluded_at_birth: set = field(default_factory=set)

    @classmethod
    def compile(cls, spec, decode):
        if not isinstance(spec, dict) or spec.keys() - {"types", "limit", "center", "radius", "locate"}:
            raise ValueError("invalid reinforcements selector")
        types = spec.get("types")
        if not _names(types) or not 1 <= len(types) <= 64 or not _integer(spec.get("limit"), 1, 64):
            raise ValueError("reinforcements require explicit types and a finite member limit")
        if (not _integer(spec.get("radius"), 0, 65535) or "center" not in spec
                or type(spec.get("locate", False)) is not bool):
            raise ValueError("reinforcements need center, radius and optional boolean locate")
        return cls(frozenset(types), spec["limit"], decode(spec["center"]), spec["radius"],
                   spec.get("locate", False))

    @property
    def remaining(self):
        return self.limit - len(self.admitted)

    def matches(self, subject, distance):
        return (subject and subject.kind in self.types and subject.point is not None
                and distance(subject.point, self.center) <= self.radius)

    def public(self, pending, visible):
        return dict(admitted=len(self.admitted), remaining=self.remaining,
                    **({"continuing": True} if self.continuing else {}),
                    awaitingView=[uid for uid in pending if uid in self.admitted and uid not in visible],
                    firstSeen={uid: self.admitted[uid].tick for uid in pending if uid in self.admitted})

    def conflicts(self, pending, since, tick, ids, describe, distance):
        """A late native check may predate a public birth that already opened a vote."""
        for uid in pending:
            if uid not in self.admitted:
                continue  # An original, explicitly named member.
            first = self.admitted[uid]
            if tick > first.tick or uid not in ids:
                continue
            prior = describe(uid)
            if (uid in self.excluded_at_birth or tick <= since or not self.matches(prior, distance)
                    or prior.identity != first.identity or (tick == first.tick and prior.point != first.point)):
                yield uid


@dataclass(frozen=True)
class Newcomer:
    identity: dict
    kind: str
    point: object
    tick: int


class Registry:
    """All public IDs seen since binding. Native-only reads can exclude, not enroll."""
    def __init__(self):
        self.known = set()
        self.unconfirmed = {}
        self.watermark = -1

    def record(self, tick, ids, describe, *, writer=False):
        self.watermark = max(tick, self.watermark)
        ids = set(ids)
        # The independent sampler can trail a native review. Never let a
        # later, convenient sighting erase evidence of a conflicting birth.
        for uid in ids.intersection(self.unconfirmed):
            reserved = self.unconfirmed[uid]
            if tick <= reserved.tick:
                current = describe(uid)
                if (not current or current.identity != reserved.identity
                        or (tick == reserved.tick and current.point != reserved.point)):
                    del self.unconfirmed[uid]
                elif tick < reserved.tick:
                    self.unconfirmed[uid] = current
        for uid in sorted(ids - self.known):
            if entry := describe(uid):
                self.unconfirmed[uid] = entry
        self.known.update(ids)
        if writer:
            return {}
        fresh = {uid: entry for uid, entry in self.unconfirmed.items() if entry.tick <= tick}
        for uid in fresh:
            del self.unconfirmed[uid]
        return fresh

    @staticmethod
    def match(fresh, describe, distance, permits, unavailable, interrupted):
        """Never choose winners on overlapping selectors or tied, over-capacity births."""
        offers, conflicts = {}, {}
        for uid, first in fresh.items():
            current = describe(uid)
            if (not current or current.identity != first.identity
                    or uid in interrupted or uid in unavailable):
                continue
            eligible = [
                name for name, (intake, tick) in permits.items()
                if uid not in intake.excluded_at_birth and first.tick > tick
                and intake.remaining and intake.matches(first, distance)
                and intake.matches(current, distance)
            ]
            if len(eligible) > 1:
                for name in eligible:
                    conflicts.setdefault(name, []).append(uid)
            elif eligible:
                offers.setdefault(eligible[0], {})[uid] = first
        for name, group in list(offers.items()):
            if len(group) > permits[name][0].remaining:
                conflicts.setdefault(name, []).extend(group)
                del offers[name]
        return offers, conflicts

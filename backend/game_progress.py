"""Feedback for actor-defined actions on a continuously changing game clock.

The adapter supplies observable predicates. No choice of destination, unit,
tolerance or next action is inferred from a goal or from a timeout.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Travel:
    members: tuple
    destination: dict
    tolerance: int


@dataclass
class Track:
    work: object
    movement: Travel
    since: float
    cells: tuple = ()
    unchanged: float | None = None
    remaining: int | None = None


class Progress:
    """Called with the Runtime condition held. Only tracks real submissions."""

    def __init__(self, driver):
        self.driver = driver
        self.tracks = {}
        self.first = None
        self.last_arrival = None
        self.last_order = None
        self.latest_by_member = {}

    def submitted(self, work, sample):
        if work.receipt.get("status") not in ("submitted", "confirmed", "partial"):
            return
        describe = getattr(self.driver, "travel", None)
        if not describe:
            return
        members, movement = describe(work.request)
        if not members:
            return
        # Keep replacement evidence even after an arrival removed the track.
        # An observation can run while the replacement order is in preflight.
        for uid in members:
            self.latest_by_member[uid] = work.key
        work.movement_members = tuple(members)
        partial = work.receipt["status"] == "partial"
        if not partial:
            self.last_order = sample.clock
        for key, track in list(self.tracks.items()):
            if members.intersection(track.movement.members):
                self.remove(key, "superseded by " + work.key)
        if movement and not partial:
            work.movement = movement
            self.tracks[work.key] = Track(work, movement, sample.clock)

    def replaced(self, work):
        return any(self.latest_by_member.get(uid) != work.key for uid in work.movement_members)

    def _tracked(self, work, sample, positions):
        check = getattr(self.driver, "tracked_positions", None)
        return check(work, sample, positions) if check else positions

    def still_there(self, work, sample):
        move = work.movement
        if not move or self.replaced(work):
            return False
        positions = self._tracked(work, sample, self.driver.positions(sample))
        return set(move.members).issubset(positions) and self.driver.distance_to(
            move, tuple(positions[uid] for uid in move.members)
        ) <= move.tolerance

    def remove(self, key, reason):
        track = self.tracks.pop(key)
        track.work.progress_end = reason

    def observe(self, sample, emit):
        if self.first is None:
            self.first = sample.clock
        if not self.tracks or sample.world.get("terminal"):
            return
        positions = self.driver.positions(sample)
        for key, track in list(self.tracks.items()):
            work = track.work
            if sample.tick <= work.last_known_tick:
                continue
            move = track.movement
            known = self._tracked(work, sample, positions)
            if not set(move.members).issubset(known):
                self.remove(key, "member position no longer verifiable")
                emit("progress-changed", key=key, tick=sample.tick, reason=work.progress_end)
                continue
            cells = tuple(known[uid] for uid in move.members)
            if track.cells != cells:
                track.unchanged = sample.clock
                track.cells = cells
            track.remaining = self.driver.distance_to(move, cells)
            if track.remaining <= move.tolerance:
                self.remove(key, "arrived")
                self.last_arrival = dict(key=key, tick=sample.tick, clock=sample.clock)
                emit(
                    "arrived",
                    key=key,
                    tick=sample.tick,
                    ids=list(move.members),
                    destination=move.destination,
                    radius=move.tolerance,
                    elapsedMs=round(1000 * (sample.clock - track.since)),
                )

    def snapshot(self, sample):
        def age(when):
            return round(max(0, sample.clock - when), 2)

        result = {}
        if self.first is not None:
            result["observedSec"] = age(self.first)
        if self.last_order is not None:
            result["sinceUnitOrderSec"] = age(self.last_order)
        if self.last_arrival and self.last_arrival["tick"] <= sample.tick:
            result["lastArrival"] = dict(id=self.last_arrival["key"], ageSec=age(self.last_arrival["clock"]))
        if self.tracks:
            result["movingOrders"] = [
                dict(
                    id=key,
                    target=t.movement.destination,
                    radius=t.movement.tolerance,
                    elapsedSec=age(t.since),
                    maxDistance=t.remaining,
                    sameCellsSec=age(t.unchanged) if t.unchanged is not None else None,
                )
                for key, t in self.tracks.items()
            ]
        return result

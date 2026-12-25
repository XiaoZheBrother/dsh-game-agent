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


@dataclass(frozen=True)
class Trip:
    """A receipted step and its validity window. The adapter defines the travel contract."""

    movement: Travel
    issued: int
    submitted_at: float
    replaced_at: float
    replaced_frame: float


def observed_arrivals(trips, events, samples, *, session, locate, distance_to):
    """Corroborate the progress monitor's arrival with the recorded world, outside the play loop.

    Evaluate the whole formation on one tick. Never stitch together visits on different ticks,
    treat a disappearance as failure, or attribute another order's arrival to an earlier one.
    The input stream may contain several gzip members from one interrupted game.
    """
    markers, invalid = {}, set()
    for event in events:
        key = event.get("key")
        trip = trips.get(key)
        if not trip or event.get("kind") not in ("arrived", "progress-changed"):
            continue
        move = trip.movement
        tick, at, ids = event.get("tick"), event.get("at"), event.get("ids")
        if (
            event["kind"] != "arrived"
            or key in markers
            or any(event.get(field, session) != session for field in ("sessionId", "session"))
            or type(tick) is not int
            # A route can issue the next leg on the very tick it arrived, but only afterwards.
            or not trip.issued < tick <= trip.replaced_frame
            or type(at) not in (float, int)
            or not trip.submitted_at <= at < trip.replaced_at
            or not isinstance(ids, list)
            or sorted(map(str, ids)) != sorted(move.members)
            or event.get("destination") != move.destination
            or type(event.get("radius")) is not int
            or event["radius"] != move.tolerance
        ):
            invalid.add(key)
            continue
        markers[key] = (tick, at)
    pending = {key: trips[key] for key in markers.keys() - invalid}
    was_outside, verified = set(), {}
    if not pending:
        return verified
    for meta, world in samples:
        tick, at = meta["frame"], meta["at"]
        for key, trip in list(pending.items()):
            if at < trip.submitted_at:
                continue
            end, when = markers[key]
            if (tick < trip.issued or tick > end or at > when
                    or world.get("sessionId") != session or world.get("frame") != tick
                    or world.get("terminal")):
                del pending[key]
                continue
            move = trip.movement
            positions = locate(world, move.members)
            if not positions:
                del pending[key]
                continue
            distance = distance_to(move, tuple(positions[uid] for uid in move.members))
            if tick < end:
                if distance > move.tolerance:
                    was_outside.add(key)
                continue
            del pending[key]
            # Emission happens after sampling. The common tick, not float equality, binds them.
            if key in was_outside and distance <= move.tolerance:
                verified[key] = dict(
                    observed="at-destination" if distance == 0 else "within-arrival-radius",
                    ids=sorted(move.members), cell=move.destination, frame=tick,
                    radius=move.tolerance, maxDistance=distance,
                    positions={uid: dict(x=x, y=y) for uid, (x, y) in positions.items()},
                )
        if not pending:
            break
    return verified


@dataclass
class Track:
    work: object
    movement: Travel
    since: float
    cells: tuple = ()
    unchanged: float | None = None
    remaining: int | None = None
    unchanged_tick: int | None = None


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
                track.unchanged_tick = sample.tick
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

"""Cross-game map recall from two public signals: where we moved and what we saw.

No command channel. A sector visit is not a search result. Historical observations
are labelled separately and stripped of target IDs before leaving the index.
"""
from collections import defaultdict
from copy import deepcopy
from math import isfinite
from threading import RLock

from game_campaign_evidence import xy


def _tile(point, size):
    return point[0] // size, point[1] // size


class ContactLog:
    """First and last actual sighting per object/type/relation, no hidden state."""
    def __init__(self):
        self.objects = {}

    def see(self, tick, contacts):
        for uid, name, kind, relation, pos in contacts:
            key = (uid, name, kind, relation)
            here = [*pos, tick]
            self.objects.setdefault(key, [here, here])[1] = here

    def rows(self):
        return [[name, kind, rel, start, end]
                for (_, name, kind, rel), (start, end) in self.objects.items()]


class Coverage:
    """Small, monotonic current-session sector ledger. Never add a visit from an order."""
    def __init__(self, span):
        self.span = span
        self.lock = RLock()
        self.session = None
        self.tick = -1
        self.passed = {}
        self.screen = {}
        self.contacts = {}
        self.recent = {}
        self.current = {}
        self.entered_from = {}
        self.returns = 0
        self.moves = self.repeats = 0
        self.last_new = None

    def update(self, session, tick, positions, on_screen, contacts):
        with self.lock:
            if self.session not in (None, session) or tick < self.tick:
                raise ValueError("Late or foreign coverage sample")
            self.tick, self.session = tick, session
            new, origins = {}, {}
            for uid, point in positions:
                zone = _tile(point, self.span)
                new[uid] = zone
                if uid in self.current and zone != self.current[uid]:
                    self.moves += 1
                    self.repeats += zone in self.passed
                    self.returns += zone == self.entered_from.get(uid)
                    origins[uid] = self.current[uid]
                elif uid in self.entered_from:
                    origins[uid] = self.entered_from[uid]
                if uid in on_screen:
                    self.screen[zone] = tick
            # Every member entering one sector in this sample saw the same
            # prior coverage, regardless of its position in the roster.
            for zone in new.values():
                if zone not in self.passed:
                    self.last_new = tick
                self.passed[zone] = tick
            self.current, self.entered_from = new, origins
            for _, name, kind, relation, point in contacts:
                z = _tile(point, self.span)
                self.contacts[z, name] = tick
                self.recent[name] = [*point, tick, relation, kind]

    def read(self, session, tick, anchors):
        with self.lock:
            # An advisory turn can be working off an earlier frame.
            if self.session != session or self.tick > tick:
                return {}
            return {
                "asOf": self.tick, "sectorSize": self.span,
                "passedSectors": len(self.passed), "newSectorFrame": self.last_new,
                "crossings": self.moves, "toKnownSector": self.repeats,
                "returnCrossings": self.returns, "contactPairs": len(self.contacts),
                "visits": {
                    z: (self.passed.get(z), self.screen.get(z),
                        {k: self.contacts[z, k] for k in names if (z, k) in self.contacts})
                    for z, names in anchors.items()
                },
                "recent": {kind: list(row) for kind, row in self.recent.items()},
            }


class Survey:
    """Compact contact clusters. No inference of occupancy, allegiance or reachability."""
    def __init__(self, attempts, coverage, session):
        self.session = session
        self.coverage = coverage
        self.by_sector = defaultdict(list)
        self.last = {}
        self.shown = defaultdict(dict)
        self.supplement = {}
        self.ground = {}
        self.lock = RLock()
        for ref, item in attempts.items():
            for name, kind, side, start, end in item.get("contacts", ()):
                for point in (start, end) if start != end else (start,):
                    sector = _tile(point, coverage.span)
                    self.by_sector[sector].append((ref, name, kind, side, *point))
        self.sectors = {}
        for z, rows in self.by_sector.items():
            names = sorted({row[1] for row in rows})
            self.sectors[z] = names
        self.ordered = sorted(self.sectors, key=self.rank, reverse=True)

    def rank(self, zone):
        rows = self.by_sector[zone]
        return (len({r[0] for r in rows}), len(self.sectors[zone]), max(r[-1] for r in rows))

    def archive(self, center=None, kind=None, limit=10):
        keys = self.ordered
        if center is not None:
            sector = _tile(center, self.coverage.span)
            keys = sorted(keys, key=lambda z: (z[0]-sector[0])**2 + (z[1]-sector[1])**2)
        cells = []
        for z in keys:
            rows = [row for row in self.by_sector[z] if kind is None or row[1] == kind]
            if not rows:
                continue
            # One real point and frame per attempt. Never create a centroid in unobserved space.
            by_run = defaultdict(list)
            for ref, *detail in rows:
                by_run[ref].append(detail)
            cells.append({
                "sector": list(z),
                "then": [[ref, sorted({row[0] for row in group}),
                          sorted({row[2] for row in group}), max(group, key=lambda x: x[-1])]
                         for ref, group in by_run.items()],
            })
            if len(cells) >= limit:
                break
        return cells

    def _window(self, role, ranked, snap, previous):
        """Keep four prominent locations; cover the long tail as exploration advances."""
        if len(ranked) <= 6:
            return ranked
        prominent = ranked[:4]
        shown = self.shown[role]
        keep = self.supplement.get(role, ())
        if snap["passedSectors"] != previous.get("passedSectors"):
            keep = ()
        other = [z for z in keep if z not in prominent]
        if len(other) < 2:
            pool = (z for z in ranked[4:] if z not in other)
            other.extend(sorted(pool, key=lambda z: shown.get(z, -1))[:2 - len(other)])
        self.supplement[role] = other
        result = prominent + other
        for z in result:
            shown[z] = snap["asOf"]
        return result

    def _ground(self, role, clock, counts, changed):
        """Measure over real observed time, across plan changes and task renewals."""
        if type(clock) not in (float, int) or not isfinite(clock):
            self.ground.pop(role, None)
            return None
        prior = self.ground.get(role)
        if changed or not prior or clock < prior[2]:
            self.ground[role] = clock, counts, clock
            return None
        start, baseline, _ = prior
        self.ground[role] = start, baseline, clock
        return [round(clock - start, 2), *(a - b for a, b in zip(counts, baseline))]

    def update(self, role, tick, *, clock=None):
        if role not in ("front", "intel", "strategy"):
            return {}
        with self.lock:
            snap = self.coverage.read(self.session, tick, self.sectors)
            if not snap:
                return {}
            visits, recent = snap.pop("visits"), snap.pop("recent")
            previous = self.last.get(role, {})
            if previous.get("asOf", -1) >= snap["asOf"]:
                return {}
            counts = snap["toKnownSector"], snap.pop("returnCrossings"), snap.pop("contactPairs")
            ground = self._ground(role, clock, counts,
                                  snap["passedSectors"] != previous.get("passedSectors"))
            self.last[role] = deepcopy(snap)
            if ground and snap["passedSectors"]:
                snap["sameGround"] = ground
            snap["sinceLast"] = [snap[n] - previous.get(n, 0)
                                 for n in ("passedSectors", "crossings", "toKnownSector")]
            if recent:
                snap["observedByType"] = sorted(([k, *v] for k, v in recent.items()),
                                                key=lambda x: -x[3])[:12]
            if visits:
                # Distinguish a transit offscreen from a visit in the camera.
                # Repeatedly traversed sectors are still shown, never marked clear.
                def priority(z):
                    _, screen, seen = visits[z]
                    missing = len(self.sectors[z]) - len(seen)
                    return (bool(missing), self.rank(z)[0], missing,
                            -(screen if screen is not None else -1))
                zones = sorted(self.ordered, key=priority, reverse=True)
                snap["pastAreas"] = [
                    [*z, list(self.sectors[z]), *visits[z]]
                    for z in self._window(role, zones, snap, previous)
                ]
            return snap


def visible_contacts(objs, own_ids):
    """Adapter for visible entity records. Unknown remains unknown, including old clients."""
    for obj in objs:
        pos = xy(obj)
        uid = str(obj.get("id", ""))
        rel = obj.get("relation", "unknown")
        if (uid and uid not in own_ids and pos and obj.get("type") and obj.get("kind")
                and rel in ("enemy", "unknown")):
            yield uid, obj["type"], obj["kind"], rel, pos

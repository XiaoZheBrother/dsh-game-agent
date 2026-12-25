"""Cross-game map recall from two public signals: where we moved and what we saw.

No command channel. A sector visit is not a search result. Historical observations
are labelled separately and stripped of target IDs before leaving the index.
"""
from collections import defaultdict
from copy import deepcopy
from math import isfinite
from threading import RLock

from game_campaign_evidence import xy
from game_mission_course import MissionCourse
from game_sites import SiteHistory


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


class SearchJournal:
    """Observe durable dispatch evidence, never issue a command or assume a kill.

    Object IDs are only a join key inside this match. A missed attempt is worth
    distinguishing from both a camera order and an actual visit to a cell.
    """

    def __init__(self, writer, coverage, transient=None):
        self.writer = writer
        self.coverage = coverage
        self.transient = transient
        coverage.search = self
        self.open = {}
        self.last = {}
        self.identities = {}
        self.submitted = {}
        self.pending = {}
        self.visible = set()
        self.course = MissionCourse()
        self.sites = SiteHistory()

    @property
    def later(self):
        return self.writer.later

    def __call__(self, stream, row):
        self.writer(stream, row)  # Do not hide a write failure, even on a non-action.
        if stream == "dispatch":
            self.consume(row)

    def replay(self, rows):
        """Replay closed receipts as of each sample. Never write, retry or restore authority."""
        it = iter(rows)
        item = next(it, None)

        def through(at, *, before_frame=None):
            nonlocal item
            while item is not None and item.get("at", 0) <= at:
                # A fast command can share its timestamp with its first sighting.
                # Keep the remaining journal in order until that observation exists.
                if (before_frame is not None and item.get("at") == at
                        and item.get("status") == "queued" and item.get("origin") == before_frame):
                    break
                self.consume(item)
                item = next(it, None)
        return through

    def consume(self, row):
        with self.coverage.lock:
            self.course.dispatch(row)
            self.sites.dispatch(row)
            key = row["key"]
            if row["status"] == "queued":
                request = row.get("request") or {}
                params = request.get("params")
                if not isinstance(params, dict):
                    return
                if request.get("method") == "look":
                    self.open[key] = (None, xy(params) or xy({"cell": params}))
                elif type(params.get("target")) in (str, int):
                    uid = str(params["target"])
                    if uid in self.last:
                        self.open[key] = (uid, str(params.get("action") or request.get("method")))
                return
            if row["status"] != "closed" or key not in self.open:
                return
            uid, what = self.open.pop(key)
            status = row["receipt"]["status"]
            sent = status in ("submitted", "confirmed")
            if uid is None:
                if sent and what is not None:
                    for item in self.pending.values():
                        if tuple(item["sighting"][2:4]) == what:
                            item["cameraOrders"] += 1
                return
            ref = (uid, what)
            if uid not in self.last:
                return
            if sent:
                self.pending.pop(ref, None)
                self.submitted[ref] = key
            elif status in ("not-sent", "rejected"):
                self.pending.pop(ref, None)
                self.pending[ref] = dict(order=key, status=status, sighting=self.last[uid],
                                         previousSubmission=self.submitted.get(ref),
                                         closest=None, cameraOrders=0)
                if len(self.pending) > 16:
                    self.pending.pop(next(iter(self.pending)))

    def sample(self, tick, positions, on_screen, contacts, owned, owners, sites=()):
        now = {uid: [name, side, *point, tick] for uid, name, _, side, point in contacts}
        identity = {uid: (name, kind, side, owners.get(uid))
                    for uid, name, kind, side, _ in contacts}
        # Invalidate open attempts too. An ID can be re-used or switch owners.
        changed = (self.last.keys() & (set(on_screen) | owned.keys())) - now.keys()
        changed.update(u for u in identity if u in self.identities and identity[u] != self.identities[u])
        if changed:
            for uid in changed:
                del self.last[uid]
                del self.identities[uid]
            self.open = {k: v for k, v in self.open.items() if v[0] not in changed}
            self.pending = {k: v for k, v in self.pending.items() if k[0] not in changed}
            self.submitted = {k: v for k, v in self.submitted.items() if k[0] not in changed}
        self.identities.update(identity)
        self.last.update(now)
        if self.transient:
            positions = {k: pos for k, pos in positions.items() if not self.transient(owned.get(k, {}))}
        roster = {uid: row["type"] for uid, row in owned.items()
                  if row.get("type") and not (self.transient and self.transient(row))}
        self.course.observe(tick, now, changed, positions, roster)
        self.sites.observe(tick, sites, positions, roster, on_screen)
        for ref, item in list(self.pending.items()):
            uid = ref[0]
            if uid not in self.last or (uid in now and uid not in self.visible):
                del self.pending[ref]
            elif uid in now:
                item.update(sighting=now[uid], closest=None, cameraOrders=0)
            elif positions and (not item["closest"] or item["closest"][0]):
                x, y = item["sighting"][2:4]
                d = min(max(abs(a-x), abs(b-y)) for a, b in positions.values())
                if item["closest"] is None or d < item["closest"][0]:
                    item["closest"] = [d, tick]
        self.visible = set(now)

    def missing(self):
        return [v for (uid, _), v in self.pending.items() if uid not in self.visible]


class Coverage:
    """Small, monotonic current-session sector ledger. Never add a visit from an order."""
    def __init__(self, span):
        self.span = span
        self.lock = RLock()
        self.search = None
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

    def update(self, session, tick, positions, on_screen, contacts, *, owned=None, owners=None, sites=()):
        with self.lock:
            if self.session not in (None, session) or tick < self.tick:
                raise ValueError("Late or foreign coverage sample")
            self.tick, self.session = tick, session
            if self.search is not None:
                positions = dict(positions)
                contacts = list(contacts)
                self.search.sample(tick, positions, on_screen, contacts,
                                   owned if owned is not None else dict.fromkeys(positions, {}),
                                   owners or {}, sites)
                positions = positions.items()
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

    def recheck(self, session, tick):
        with self.lock:
            if self.session != session or self.tick > tick or self.search is None:
                return {"available": False}
            return {"asOf": self.tick, "missed": deepcopy(self.search.missing())}

    def unresolved(self, session, tick, focus=()):
        with self.lock:
            if self.session != session or tick != self.tick or self.search is None:
                return {"available": False}
            return self.search.course.view(tick, focus, limit=32) or {"available": False}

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
                "missed": deepcopy(self.search.missing()) if self.search else [],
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
        self.missed = {}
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
            missed = snap.pop("missed")
            previous = self.last.get(role, {})
            if previous.get("asOf", -1) >= snap["asOf"]:
                return {}
            counts = snap["toKnownSector"], snap.pop("returnCrossings"), snap.pop("contactPairs")
            ground = self._ground(role, clock, counts,
                                  snap["passedSectors"] != previous.get("passedSectors"))
            self.last[role] = deepcopy(snap)
            if missed != self.missed.get(role, []):
                self.missed[role] = missed
                snap["missed"] = deepcopy(missed)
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

"""Read-only mission progress for games with public object sightings and command receipts.

Sightings may disappear when the camera moves. A command, a return visit, the end of
a timer and a kill are four different facts. No path, tactic or grant is inferred.
The owner serializes updates using the spatial history lock.
"""

from collections import Counter
from copy import deepcopy

from game_campaign_evidence import xy


def distance(point, other):
    return max(abs(point[0] - other[0]), abs(point[1] - other[1]))


class MissionCourse:
    """Retain unresolved contacts across orders, waits and changes of prose plan."""

    def __init__(self):
        self.targets = {}
        self.current = set()
        self.history = {}
        self.counts = Counter()
        self.last = {}
        self.roster = None
        self.incoming, self.departed = Counter(), Counter()
        self.commands = {}
        self.tick = -1
        self.last_receipt = {}
        self.issued = {}
        self.generations = Counter()
        self.not_before = -1

    def _record(self, event, tick):
        self.counts[event] += 1
        self.last[event] = tick

    def _retire(self, uid):
        self.targets.pop(uid, None)
        self.current.discard(uid)
        self.history.pop(uid, None)

    def confirm_eliminated(self, uid, tick, native_reference):
        """Adapter hook for explicit object-specific adjudication, never visibility loss."""
        if not native_reference or tick != self.tick or uid not in self.targets:
            return False
        info = self.targets[uid]
        self.last_receipt = {"at": tick, "type": info["type"], "evidence": str(native_reference)[:96]}
        self._record("eliminated", tick)
        self._retire(uid)
        return True

    def observe(self, tick, shown, invalid, positions, roster):
        self.tick = tick
        for uid in invalid:
            self._retire(uid)
        if self.roster is not None:
            for uid, name in self.roster.items():
                if roster.get(uid) != name:
                    self.departed[name] += 1
                    self.generations[uid] += 1
            for uid, name in roster.items():
                if self.roster.get(uid) != name:
                    self.incoming[name] += 1
        self.roster = roster
        now = set()
        for uid, (name, side, x, y, _) in shown.items():
            if side != "enemy":
                continue
            now.add(uid)
            if uid not in self.targets:
                self.targets[uid] = {
                    "case": self.counts["new"] + 1,
                    "type": name,
                    "first": tick,
                    "returns": 0,
                }
                self._record("new", tick)
            info = self.targets[uid]
            if uid not in self.current and "at" in info:
                info["returns"] += 1
                info["back"] = tick
                self._record("resighted", tick)
                for k in ("lost", "nearest", "best", "initial", "farthest", "turnedBack"):
                    info.pop(k, None)
            info.update(at=tick, cell=(x, y))
        for uid in self.current - now:
            self.targets[uid]["lost"] = tick
            self._record("lost", tick)
        self.current = now
        # Only commanded targets need per-team motion tracking; one scan of the
        # entire roster per lost object on every frame would block sensing.
        for uid, members in self.history.items():
            if uid in now:
                continue
            info = self.targets[uid]
            if tick < info["attempt"][-1]:
                continue
            distances = [
                distance(positions[i], info["cell"])
                for i, generation in members
                if i in positions and self.generations[i] == generation
            ]
            if not distances:
                info.pop("nearest", None)
                continue
            d = min(distances)
            info.setdefault("initial", d)
            if d < info.get("best", [float("inf")])[0]:
                info["best"] = [d, tick]
            if d > info.get("farthest", info["initial"]):
                info["farthest"] = d
            if "farthest" in info and d < info["farthest"] and d < info.get("nearest", d):
                info.setdefault("turnedBack", tick)
            info["nearest"] = d

    def dispatch(self, row):
        key = row["key"]
        if row["status"] == "queued":
            req = row.get("request") or {}
            p = req.get("params")
            if not isinstance(p, dict):
                return
            ids = p.get("units") or [p.get("unit")]
            units = (
                tuple(
                    (str(i), self.generations[str(i)])
                    for i in ids
                    if type(i) in (int, str) and str(i) in (self.roster or {})
                )
                if isinstance(ids, (list, tuple))
                else ()
            )
            target = self.targets.get(str(p.get("target")))
            if units or target:
                self.commands[key] = (
                    str(p.get("target")),
                    target,
                    units,
                    xy(p),
                    str(p.get("action", req.get("method", ""))),
                )
            return
        if row["status"] != "closed" or key not in self.commands:
            return
        uid, target, units, cell, what = self.commands.pop(key)
        receipt = row["receipt"]
        status = receipt["status"]
        tick = max(
            [self.tick]
            + [
                receipt[name]
                for name in ("frame", "checkedFrame", "clickFrame")
                if type(receipt.get(name)) is int
            ]
        )
        units = tuple((i, g) for i, g in units if self.generations[i] == g)
        self.not_before = max(self.not_before, tick)
        sent = status in ("submitted", "confirmed")
        if (
            target is not None
            and self.targets.get(uid) is target
            and (sent or status in ("not-sent", "rejected"))
        ):
            target["attempt"] = [key, what, status, tick]
            target.pop("interruptedBy", None)
            target.pop("nextOrder", None)
            for k in ("nearest", "best", "initial", "farthest", "turnedBack"):
                target.pop(k, None)
            if sent:
                target["issued"] = key
            elif isinstance(reason := receipt.get("reason"), str) and reason.startswith(
                "reaction already submitted: "
            ):
                earlier = reason.split(": ", 1)[1]
                if set(units).intersection(self.issued.get(earlier, ())):
                    target["interruptedBy"] = earlier
            self.history[uid] = units
        if sent and units:
            self.issued[key] = units
            self._record("ordered", tick)
            for i, members in self.history.items():
                info = self.targets[i]
                if (
                    target is info
                    or not set(members).intersection(units)
                    or tick < info["attempt"][-1]
                    or tick < info.get("nextOrder", [-1])[-1]
                ):
                    continue
                info["nextOrder"] = [key, what, list(cell) if cell else None, tick]

    def view(self, tick, focus=(), limit=4):
        if tick != self.tick or tick < self.not_before:
            return {}
        items = [i for k, i in self.targets.items() if k not in self.current]

        # No stale object ID in a report. A stable case reference identifies a
        # sighting without making it possible to issue a command on that ID.
        def rank(i):
            failed = (i.get("attempt") or (None, None, ""))[2] in ("not-sent", "rejected")
            return (i["type"] in focus, failed, "attempt" not in i, i["at"])

        items.sort(key=rank, reverse=True)
        selected, extra, kinds = [], [], set()
        for i in items:
            (extra if i["type"] in kinds else selected).append(i)
            kinds.add(i["type"])
        return dict(
            frame=tick,
            counts=dict(self.counts),
            last=dict(self.last),
            offscreen=dict(Counter(i["type"] for i in items).most_common(24)),
            unresolved=deepcopy((selected + extra)[:limit]),
            **({"native": dict(self.last_receipt)} if self.last_receipt else {}),
        )


class CampaignGoals:
    """Compare observable changes since the team's own declared strategic milestone.

    Plans and orders can change without proving progress. Only new accepted strategy
    reports may set a milestone. It grants no authority and never wakes a controller.
    """

    def __init__(self):
        self.goal = {}
        self.types = ()
        self.start = None
        self.baseline = {}
        self.windows = {}

    def compare(self, role, clock, data):
        """Independent clocks spanning rewrites of both the plan and its milestone."""
        if type(clock) not in (int, float):
            return
        values = data["totals"]
        quiet = {}
        for field in ("new", "areas", "resighted"):
            n = values.get(field, 0)
            key = (role, field)
            last = self.windows.get(key)
            if last is None or clock < last[0] or last[1] != n:
                self.windows[key] = (clock, n, values.get("ordered", 0), values["crossings"])
                continue
            quiet[field] = [
                round(clock - last[0], 1),
                values.get("ordered", 0) - last[2],
                values["crossings"] - last[3],
            ]
        if quiet:
            data["unchanged"] = quiet

    def adopt(self, frame, advice, baseline):
        if frame < self.goal.get("frame", -1):
            return
        name = advice.get("milestone", "").strip()
        if "trackTypes" in advice:
            self.types = tuple(advice["trackTypes"])
        if (name and name != self.goal.get("milestone")) or self.start is None:
            self.start = frame
            self.baseline = deepcopy(baseline)
        self.goal.update({k: advice[k][:160] for k in ("goal", "watch", "milestone") if advice.get(k)})
        self.goal["frame"] = frame

    def snapshot(self, course, tick, sectors, crossings, cash, available, queues, *, full=False):
        if not (data := course.view(tick, self.types)):
            return {}
        totals = dict(
            data["counts"],
            areas=sectors,
            crossings=crossings,
            joined=sum(course.incoming.values()),
            left=sum(course.departed.values()),
        )
        data["totals"] = totals
        data.pop("counts")
        if self.goal and self.goal["frame"] <= tick:
            data["stage"] = dict(self.goal, since=self.start, trackTypes=list(self.types))
            data["change"] = {
                k: totals.get(k, 0) - self.baseline.get(k, 0)
                for k in sorted(totals.keys() | self.baseline.keys())
            }
        if full:
            names = set(course.incoming) | set(course.departed)
            current = Counter((course.roster or {}).values())
            data["resources"] = {
                "cash": cash,
                "queue": list(queues)[:12],
                "offered": sorted(available)[:48],
                "roster": [
                    [k, current[k], course.incoming[k], course.departed[k], k in available]
                    for k in sorted(names | set(current))[:36]
                ],
            }
        return data

"""Observed spatial memory and clocks for games. No access to hidden maps or scripts."""

from collections import Counter, deque
from math import hypot
from threading import RLock

from game_survey import Coverage, visible_contacts


def xy(obj):
    p = obj["cell"]
    return p["x"], p["y"]


class SpatialHistory:
    """Links are evidence of travel for one class, not guarantees of pathability."""

    def __init__(self, span=12):
        self.lock = RLock()
        self.session = None
        self.links = Counter()
        self.terrain = {}
        self.objects = {}
        self.visible = set()
        self.owned = {}
        self.span = span
        self.coverage = Coverage(span)
        self.latest = 0
        self.recent = deque(maxlen=30)

    def zone(self, obj):
        return tuple(int(i // self.span) for i in xy(obj))

    def add(self, session, tick, owned, visible, terrain=()):
        with self.lock:
            if self.session and self.session != session:
                raise ValueError("New map requires a new spatial history")
            if tick < self.latest:
                raise ValueError("Late observation")
            self.latest, self.session = tick, session
            for cell in terrain:
                if cell.get("observed") is True:
                    self.terrain[xy(cell)] = (cell["kind"], tick)
            roster = {str(obj["id"]): obj for obj in owned}
            now = {uid: obj for uid, obj in roster.items() if obj.get("cell")}
            for uid, obj in now.items():
                prev = self.owned.get(uid)
                if not prev or prev["type"] != obj["type"]:
                    continue
                z, y = self.zone(prev), self.zone(obj)
                if (
                    z != y
                    and max(abs(a - b) for a, b in zip(z, y)) <= 1
                    and hypot(*(a - b for a, b in zip(xy(prev), xy(obj)))) <= self.span
                ):
                    self.links[(z, y, obj["type"])] += 1
                    self.recent.append([z, y, obj["type"], tick])
            self.owned = now
            visible = tuple(visible)
            self.visible = {str(e["id"]) for e in visible}
            self.coverage.update(session, tick, (
                (uid, xy(obj)) for uid, obj in now.items() if obj.get("kind") != "building"
            ), self.visible, visible_contacts(visible, roster), owned=roster,
                owners={str(e["id"]): e.get("owner") for e in visible},
                sites=((str(e["id"]), e["type"], e.get("relation", "unknown"), xy(e))
                       for e in visible if e.get("cell") and e.get("type") and e.get("kind") == "building"))
            for e in visible:
                if e.get("cell") and str(e["id"]) not in now:
                    self.objects[str(e["id"])] = {
                        "type": e["type"],
                        "owner": e.get("owner"),
                        "relation": e.get("relation", "unknown"),
                        "cell": e["cell"],
                        "lastSeen": tick,
                    }

    def read(self, center=None, radius=None):
        with self.lock:

            def near(pos):
                return (
                    center is None
                    or radius is None
                    or hypot(pos[0] - center["x"], pos[1] - center["y"]) <= radius
                )

            links = [
                [*src, *dst, t, n]
                for (src, dst, t), n in self.links.items()
                if near([v * self.span for v in src]) or near([v * self.span for v in dst])
            ]
            return {
                "zoneSize": self.span,
                "lastTick": self.latest,
                "travelByType": links,
                "observedTerrain": [
                    [x, y, v, t] for (x, y), (v, t) in self.terrain.items() if near((x, y))
                ],
                "lastSeenOnly": [
                    [u, e["type"], e["owner"], e["relation"], *xy(e), e["lastSeen"]]
                    for u, e in self.objects.items()
                    if u not in self.visible and u not in self.owned and near(xy(e))
                ],
            }


def passive_roster_event(event):
    """A hint for default wakeups only. Raw events, conditions and receipts are untouched."""
    return event.get("observationOnly") is True and event["kind"] in ("joined", "roster-left")


def repeated_notice(last, event):
    """Collapse adjacent resamples of the same notification, not a later reminder."""
    if last is None:
        return False

    def text(obj):
        return tuple(line.get("text") for line in obj.get("lines", ()) if isinstance(line, dict))

    current = text(event)
    now = event.get("seen", event.get("at"))
    then = last.get("seen", last.get("at"))
    return bool(current) and current == text(last) and (
        (now is not None and then is not None and 0 <= now-then <= 2)
        or (now is None and then is None and last.get("tick") == event.get("tick"))
    )


class EventWindow:
    """Aggregate repeated signals without erasing the source events."""

    def __init__(self):
        self.groups = {}
        self.identifiers = {}

    def add(self, events):
        for event in events:
            kind = event["kind"]
            group = self.groups.setdefault(kind, {"first": event["index"], "n": 0})
            group.update(n=group["n"] + 1, last=event["index"], tick=event.get("tick"))
            fields = {k: v for k, v in event.items() if k not in ("at", "kind", "index", "tick")}
            if fields:
                group["latest"] = fields
            if isinstance(event.get("ids"), list):
                seen = self.identifiers.setdefault(kind, {})
                seen.update(dict.fromkeys(str(i) for i in event["ids"]))
        # Preserve earlier objects even when a more recent event has the same kind.
        for kind, seen in self.identifiers.items():
            group = self.groups[kind]
            latest = set(map(str, group["latest"].get("ids", [])))
            others = [i for i in seen if i not in latest]
            if others:
                group["otherIds"] = others
            else:
                group.pop("otherIds", None)
        return self.groups


def attribution(previous, current, result):
    """Describe a transition, never assign a cause just from temporal proximity."""
    from game_context import rows

    before = {str(x["id"]): x for x in rows(previous.get("owned"))}
    after = {str(x["id"]): x for x in rows(current.get("owned"))}
    extra = {}
    if result.get("via") == "player-ui" and result.get("status") == "submitted":
        from game_control import still_visible

        old = {str(x["id"]): x for x in rows(previous.get("entities"))}
        now = {str(x["id"]): x for x in rows(current.get("entities"))}
        found = still_visible(old, now, result["selected"])
        extra["selectedLater"] = [[i, found.get(i, {}).get("cell")] for i in result["selected"]]
    return {
        **extra,
        "submission": result.get("status"),
        "frame": [previous.get("frame"), current.get("frame")],
        "cash": [previous.get("cash"), current.get("cash")],
        "newlyOwned": sorted(after.keys() - before.keys()),
        "noLongerOwned": sorted(before.keys() - after.keys()),
        "moved": sorted(
            k for k in before.keys() & after.keys() if before[k].get("cell") != after[k].get("cell")
        ),
    }

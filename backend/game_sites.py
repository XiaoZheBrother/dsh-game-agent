"""Evidence about places, independent of hostility and the prose of the plan.

Only sites a player has seen can become anchors. Their display has no target IDs.
An actor may narrow the comparison to a particular place and class of travellers.
A repeated order is a reason to review, never proof of failure or a new order.
The caller owns the per-match spatial lock.
"""

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field

from game_campaign_evidence import xy


def validate(spec):
    if spec is None:
        return
    if (not isinstance(spec, dict) or set(spec) - {"type", "cell", "byTypes"}
            or not isinstance(spec.get("type"), str) or not 1 <= len(spec["type"].strip()) <= 48
            or ("cell" in spec and xy(spec) is None)):
        raise ValueError("objective needs a site type and optionally a cell and byTypes")
    kinds = spec.get("byTypes", [])
    if (not isinstance(kinds, list) or len(kinds) > 8
            or any(not isinstance(k, str) or not 1 <= len(k.strip()) <= 48 for k in kinds)):
        raise ValueError("invalid objective byTypes")


def validate_focus(advice):
    validate(advice.get("objective"))
    kinds = advice.get("trackTypes", [])
    if (not isinstance(kinds, list) or len(kinds) > 24
            or any(not isinstance(k, str) or not 1 <= len(k) <= 48 for k in kinds)
            or not isinstance(advice.get("milestone", ""), str)):
        raise ValueError("Invalid observation focus")


@dataclass
class Site:
    point: tuple
    name: str
    tick: int = -1
    uid: str = ""
    side: str = ""
    changed: int = -1
    instances: set = field(default_factory=set)
    orders: Counter = field(default_factory=Counter)
    last: dict = field(default_factory=dict)
    nearest: dict = field(default_factory=dict)
    best: dict = field(default_factory=dict)
    since: int = -1

    def sight(self, tick, uid, side):
        if (uid, side) != (self.uid, self.side):
            self.changed = tick
        self.uid, self.side, self.tick = uid, side, tick
        self.instances.add(uid)

    def measure(self, tick, roster, positions, kinds):
        self.nearest = {}
        if self.since < 0:
            self.since = tick
        x, y = self.point
        for uid, pos in positions.items():
            kind = roster.get(uid)
            if kind not in kinds:
                continue
            d = max(abs(x - pos[0]), abs(y - pos[1]))
            if d < self.nearest.get(kind, float("inf")):
                self.nearest[kind] = d
                if kind not in self.best or self.best[kind][0] > d:
                    self.best[kind] = (d, tick)

    def describe(self, current, kinds):
        return dict(type=self.name, cell=list(self.point), lastSeen=self.tick, inView=current,
                    relationAtLastSight=self.side, distinctIds=len(self.instances),
                    comparedFrom=self.since, attempts=dict(self.orders), lastOrder=dict(self.last),
                    distance=[[k, self.nearest.get(k), *self.best[k]] for k in kinds if k in self.best][:8])


class SiteHistory:
    def __init__(self):
        self.focus = ()
        self.explicit = None
        self.sites, self.by_id, self.latest = {}, {}, {}
        self.locations = Counter()
        self.visible = set()
        self.pending, self.checks = {}, {}
        self.active = []
        self.notice = None
        self.serial = 0
        self.tick = -1

    def adopt(self, advice):
        old = self.focus, self.explicit
        if "objective" in advice:
            validate(advice["objective"])
        if "trackTypes" in advice:
            self.focus = tuple(dict.fromkeys(advice["trackTypes"]))
        if "objective" in advice:
            self.explicit = deepcopy(advice["objective"])
        if old != (self.focus, self.explicit):
            available = dict(self.selected())
            self.active = [(k, available[k]) for k, _ in self.active if k in available]
            if old[1] != self.explicit:
                self.notice = None
                self.checks.clear()

    def selected(self):
        if self.explicit:
            spec = self.explicit
            name = spec["type"]
            anchor = (name, xy(spec)) if "cell" in spec else self.latest.get(name)
            if anchor in self.sites:
                yield anchor, tuple(dict.fromkeys(spec.get("byTypes", self.focus)))
        for name in self.focus:
            if (name in self.latest and (not self.explicit or name != self.explicit["type"])
                    and self.sites[self.latest[name]].side not in ("self", "ally", "allied")):
                yield self.latest[name], self.focus

    def observe(self, tick, sightings, positions, roster, on_screen=()):
        self.tick = tick
        self.visible.clear()
        # A visible ID is not an immutable identity: the same ID might now
        # be a mobile object. Off-screen IDs are used only to bind receipts.
        for uid in on_screen:
            self.by_id.pop(uid, None)
        for uid, name, side, point in sightings:
            key = name, point
            if key not in self.sites:
                self.sites[key] = Site(point, name)
                self.locations[name] += 1
            self.sites[key].sight(tick, uid, side)
            self.by_id[uid] = key
            if side not in ("self", "ally", "allied") or name not in self.latest:
                self.latest[name] = key
            self.visible.add(uid)
        self.active = []
        for key, kinds in self.selected():
            self.sites[key].measure(tick, roster, positions, kinds)
            self.active.append((key, kinds))
            if len(self.active) == 4:
                break

    def dispatch(self, row):
        cmd = row["key"]
        if row["status"] == "queued":
            req = row.get("request") or {}
            params = req.get("params") or {}
            if not isinstance(params, dict):
                return
            uid = str(params.get("target"))
            if uid in self.by_id:
                self.pending[cmd] = self.by_id[uid], uid, str(params.get("action") or req.get("method"))
            return
        if row["status"] != "closed" or cmd not in self.pending:
            return
        key, uid, action = self.pending.pop(cmd)
        site = self.sites[key]
        status = row["receipt"]["status"]
        if (uid != site.uid or self.by_id.get(uid) != key
                or status not in ("submitted", "confirmed", "rejected", "not-sent")):
            return
        site.orders[status] += 1
        site.last = dict(key=cmd, action=action, status=status, atFrame=self.tick)
        if status not in ("submitted", "confirmed"):
            return
        # Compare commands directed at one place against *another* watched place.
        # A whole volley issued by a single decision is just one opportunity.
        # Re-arm only on new proximity / identity / ownership evidence.
        for other, kinds in self.active:
            if other == key:
                continue
            anchor = self.sites[other]
            if self.explicit and anchor.name != self.explicit["type"]:
                continue
            # A type with several known sites is not a unique landmark.
            # Continue showing its history but never choose one for a review
            # unless the actor has distinguished it by position.
            if self.locations[anchor.name] > 1 and not (self.explicit and xy(self.explicit)):
                continue
            # Compare each monitored class separately. A scout reaching a new
            # best distance says nothing about a different class on the same map.
            # New sightings of another instance at the destination still count
            # as work at the same place, never as a confirmed kill.
            compare = {k: anchor.best[k] for k in kinds if k in anchor.best}
            decision = str(cmd).split(".")[0]
            pair = other, key, action
            previous = self.checks.get(pair)
            if previous and previous["decision"] == decision:
                continue
            old = previous if previous and previous["changed"] == anchor.changed else {}
            shared = {k: v for k,v in compare.items() if old.get("distances", {}).get(k) == v}
            latched = old.get("latched", {})
            novel = any(latched.get(k) != v for k,v in shared.items())
            self.checks[pair] = dict(decision=decision, changed=anchor.changed, command=cmd,
                                     distances=compare, latched={**latched, **shared})
            if shared and novel:
                self.serial += 1
                self.notice = dict(sequence=self.serial, frame=self.tick, orders=[old["command"], cmd],
                                   action=action, repeatedAt=[site.name, *site.point],
                                   compareWith=[anchor.name, *anchor.point], observedChange=anchor.changed,
                                   noCloser={k:list(v) for k,v in shared.items()})
                break

    def snapshot(self):
        report = {}
        if self.active:
            report["sites"] = [self.sites[k].describe(self.sites[k].uid in self.visible
                                                      and self.by_id.get(self.sites[k].uid) == k, types)
                               for k, types in self.active]
        if self.explicit:
            report["objective"] = deepcopy(self.explicit)
            report["objectiveObserved"] = any(
                k[0] == self.explicit["type"] and (not xy(self.explicit) or k[1] == xy(self.explicit))
                for k, _ in self.active
            )
        if self.notice:
            for k, kinds in self.active:
                site = self.sites[k]
                if ([site.name, *site.point] == self.notice["compareWith"]
                        and site.changed == self.notice["observedChange"]
                        and (self.locations[site.name] == 1 or self.explicit and xy(self.explicit))
                        and (not self.explicit or site.name == self.explicit["type"])):
                    current = {n:list(site.best[n]) for n,v in self.notice["noCloser"].items()
                               if n in kinds and n in site.best and list(site.best[n]) == v}
                    if current:
                        report["reconsider"] = dict(deepcopy(self.notice), noCloser=current)
                    break
        return report

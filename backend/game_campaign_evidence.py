"""Distil a finished attempt from observable positions and accepted commands.

Adapters supply (id, type, x, y, hp) for controlled movers and
(id, type, x, y, mine, hp) for observed fixed objects. A location change
has a source frame, even if no order can be associated with it.
"""

import math
from collections import Counter


def nearby(a, b):
    return max(abs(a[0] - b[0]), abs(a[1] - b[1])) <= 1


def xy(obj):
    p = obj.get("cell")
    if isinstance(p, (list, tuple)) and len(p) == 2 and all(type(i) is int for i in p):
        return tuple(p)
    if isinstance(p, dict) and all(type(p.get(k)) is int for k in ("x", "y")):
        return (p["x"], p["y"])
    return None


def hp_loss(hp, was):
    return max(was - hp, 0) if type(hp) is int and type(was) is int else 0


class Trace:
    """One pass, no interpolation across missing observations or a lost binding."""

    def __init__(self, session, scope, start, *, adjacent=nearby, max_gap=1.1):
        self.session, self.scope, self.start = session, scope, start
        self.adjacent, self.max_gap = adjacent, max_gap
        self.tick, self.at = -1, start
        self.segments = []
        self.units, self.buildings, self.by_cell = {}, {}, {}
        self.active, self.orders, self.signals = {}, [], []
        self.order_starts = {}
        self.problems = Counter()
        self.gaps = []

    def separate(self, frame):
        """A resume may not have a jump in game ticks. Never bridge its observations."""
        if self.tick >= 0:
            self.gaps.append([self.tick, frame])
        self.units.clear()
        self.active.clear()
        self.discontinuity = True

    def forget_actor(self, uid):
        """A recycled identifier has no shared movement history or active orders."""
        self.units.pop(uid, None)
        self.active.pop(uid, None)

    def order(
        self,
        key,
        op,
        frame,
        ids,
        target=None,
        destination=None,
        *,
        submitted_as=None,
        count=1,
        product=None,
        quantity=None,
        sources=None,
    ):
        """Only pass orders for which submission has been confirmed by the adapter."""
        action = {"step": key, "action": op, "frame": frame}
        if submitted_as and submitted_as != op:
            action["submittedAs"] = submitted_as
        if count > 1:
            action["submittedCount"] = count
        if product:
            action["type"] = product
        if quantity is not None:
            action["quantity"] = quantity
        if target is not None and target in self.buildings:
            obj = self.buildings[target]
            action["object"] = obj["kind"]
            action["where"] = obj["cell"]
            obj.setdefault("interactions", {}).setdefault(op, [frame, key])
        if destination is not None:
            action["intended"] = list(destination)
        self.orders.append(action)
        action["size"] = len(ids)
        if sources is not None and len(sources) != len(ids):
            action["untracked"] = len(ids) - len(sources)
        for uid in ids:
            if sources is None or uid in sources:
                self.active[uid] = action
            else:
                self.active.pop(uid, None)

    def _mobile(self, obs, at, frame, previous):
        uid, kind, x, y, hp = obs
        pos = (x, y)
        old = previous.get(uid)
        if old and old[0] != kind:
            self.active.pop(uid, None)
        action = self.active.get(uid)
        if action and frame <= action["frame"]:
            action = None
        key = action["step"] if action else None
        if old and old[0] == kind and self.adjacent(old[1], pos):
            path = old[2]
            lost = hp_loss(hp, old[3])
        else:
            path = []
            self.segments.append({"actor": uid, "kind": kind, "points": path})
            lost = 0
        if action and action.get("from") and (not old or old[2] is not path):
            self.active.pop(uid, None)
            action = key = None
        if path and old[1] == pos:
            point = path[-1]
            point[4] += lost
            # Keep the order in force at departure, not an earlier order to reach the cell.
            if key:
                point[3] = key
            point[6] = frame
        else:
            # x, y, arrival frame, latest command at this cell, visible drop, seconds, last frame
            path.append([x, y, frame, key, lost, round(at - self.start, 3), frame])
        if action and action.get("intended") == [x, y]:
            self.active.pop(uid, None)
        if action and action["size"] == 1:
            if not action.get("from"):
                action["from"] = [x, y]
                action["kind"] = kind
                action["seen"] = frame
                self.order_starts[key] = at
            if [x, y] == action.get("intended"):
                action.setdefault("atTarget", frame)
            if [x, y] != action["from"]:
                action.setdefault("otherPosition", frame)
            if (
                "otherPosition" not in action
                and "intended" in action
                and action["intended"] != action["from"]
                and at - self.order_starts[key] >= 3
            ):
                action["held"] = round(at - self.order_starts[key], 2)
            if frame > action["seen"]:
                action["through"] = frame
            if lost:
                action["laterDrop"] = action.get("laterDrop", 0) + lost
        return uid, (kind, pos, path, hp)

    def observe(self, at, frame, movers, buildings):
        if not math.isfinite(at) or at < self.at or frame < self.tick:
            raise ValueError("Non-monotonic campaign observation")
        joined = at - self.at <= self.max_gap and not getattr(self, "discontinuity", False)
        self.discontinuity = False
        previous = self.units if joined else {}
        if not joined:
            self.active = {k: v for k, v in self.active.items() if v["frame"] > self.tick}
        self.units = dict(self._mobile(u, at, frame, previous) for u in movers)
        for uid in self.active.keys() - self.units.keys():
            self.active.pop(uid, None)
        for uid, kind, x, y, mine, hp in buildings:
            item = self.buildings.get(uid)
            if not item or item["kind"] != kind or item["cell"] != [x, y]:
                item = {"kind": kind, "cell": [x, y], "first": frame, "firstMine": mine, "drop": 0}
                self.buildings[uid] = item
                self.by_cell[(uid, frame)] = item
            if mine:
                item.setdefault("owned", frame)
                if joined and item.get("last") == self.tick and item.get("mine"):
                    drop = hp_loss(hp, item.get("lastHP"))
                    if drop:
                        item["drop"] += drop
                        item.setdefault("hit", frame)
                        item["lastHit"] = frame
                if type(hp) is int:
                    item["lastHP"] = hp
            item["last"] = frame
            item["mine"] = mine
        self.at, self.tick = at, frame

    def finish(self, ended, tick, outcome, review):
        if (
            not self.scope
            or not self.session
            or not math.isfinite(ended)
            or ended < self.at
            or tick < self.tick
            or self.tick < 0
            or outcome not in ("victory", "defeat", "draw", "win", "loss")
        ):
            raise ValueError("Unverified campaign result")
        return {
            "version": 1,
            "session": self.session,
            "scope": self.scope,
            "started": self.start,
            "ended": ended,
            "frame": tick,
            "lastObservation": self.tick,
            "outcome": outcome,
            "review": " ".join(review.split())[:480] if isinstance(review, str) else "",
            "landmarks": list(self.by_cell.values()),
            "signals": self.signals,
            "orders": self.orders,
            "unissued": dict(self.problems),
            "recoveryGaps": self.gaps,
            "tracks": [s for s in self.segments if len(s["points"]) >= 2 or s["points"][0][4]],
        }

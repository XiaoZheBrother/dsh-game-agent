"""Read-only, match-local capacity and movement history for concurrent actors."""

from collections import Counter, defaultdict, deque
from copy import deepcopy
from statistics import median
from game_supply import SupplyWatch, EVENT, MET, BRIEF as SUPPLY_BRIEF

EVENTS = frozenset({"capacity-open", "capacity-loss", EVENT, MET})

BRIEF = (
    "\noperations 是同局共用的态势记录，不含行动规则。windowSec 内现金净变化 cashDelta，"
    "joined/departed 是在册增减，离册可能有多种原因。lanes 按界面分类，有在制项 active 或本次连续空闲秒数 idleSec，"
    "不代表各自有独立工厂。capacity-open 是出现空闲，capacity-loss 是可生产类型的成员离册。"
    "pressure 为最近一次观察到己方受损的位置和距今秒数。buildSec 是同类近期从开始生产到新增的用时中位数，"
    "travelSec 是据上次生产附近新增位置到受损点的格距和实测移动速度估算的直达秒数，"
    "不含排队、绕路和装卸，缺数据就省略。生产、留资、增援、是否并行及调整时机都由自己决定。"
    "跨分工用 note、notify 交接。可用 wait.stopOn 订阅变化。"
) + SUPPLY_BRIEF


def _distance(a, b):
    return max(abs(x - y) for x, y in zip(a, b))


class Operations:
    """Observe public facts once per tick; no game, model, disk or network calls.

    project(world) supplies cash, lanes of offered types, work in progress
    (fraction, paused), and owned ID -> (kind, hit points, optional position).
    A same-type join near an observed completion is evidence, not proof of origin.
    All methods are called under the Runtime observation lock.
    """

    def __init__(self, project, window=60):
        self.project = project
        self.window = window
        self.session = None
        self.prev = None
        self.started = None
        self.history = deque()
        self.entries = deque()
        self.frames = {}
        self.idle = {}
        self.building = {}
        self.ready = {}
        self.build = defaultdict(lambda: deque(maxlen=8))
        self.origin = {}
        self.motion = {}
        self.rates = defaultdict(lambda: deque(maxlen=24))
        self.pressure = None
        self.supply = SupplyWatch(window)

    def _move(self, uid, name, pos, t, reset):
        if not pos:
            self.motion.pop(uid, None)
            return
        if not reset and uid in self.motion:
            at, source = self.motion[uid]
            elapsed = t - at
            if elapsed < 1:
                return
            if 0 < elapsed <= 3 and (steps := _distance(pos, source)):
                self.rates[name].append(steps / elapsed)
        self.motion[uid] = t, pos

    def _lead(self, current, now):
        for name, (fraction, paused) in current.items():
            old = self.building.get(name)
            if not old or old[1] > fraction:
                self.building[name] = (now if fraction <= 0.1 and not paused else None, fraction)
            else:
                self.building[name] = (None if paused else old[0], fraction)
            if old and old[1] > fraction and old[1] >= 0.85 and old[0] is not None:
                self.ready[name] = now, old[0]
        for name in self.building.keys() - current.keys():
            start, fraction = self.building.pop(name)
            if fraction >= 0.85 and start is not None:
                self.ready[name] = now, start
        self.ready = {k: v for k, v in self.ready.items() if now - v[0] <= 2}

    def _flow(self, data, t):
        now = data["members"]
        before = self.prev["members"] if self.prev else now
        joined, left = Counter(), Counter()
        for uid, (name, hp, pos) in before.items():
            if uid not in now or now[uid][0] != name:
                self.motion.pop(uid, None)
                left[name] += 1
            elif pos and hp is not None and now[uid][1] is not None and hp > now[uid][1]:
                self.pressure = t, now[uid][2] or pos, name
        for uid, (name, hp, pos) in now.items():
            fresh = uid not in before or before[uid][0] != name
            self._move(uid, name, pos, t, fresh)
            if fresh:
                joined[name] += 1
                if name in self.ready:
                    _, start = self.ready.pop(name)
                    if t > start:
                        self.build[name].append(t - start)
                        if pos:
                            self.origin[name] = pos
        if joined or left:
            self.entries.append((t, joined, left))
        return left

    def observe(self, sample):
        if self.session is None:
            self.session, self.started = sample.session, sample.clock
        if sample.session != self.session or sample.world.get("terminal"):
            return []
        t = sample.clock
        data = self.project(sample.world)
        if data is None:
            self.prev = None
            self.supply.gap()
            self.history.clear()
            self.pressure = None
            self.entries.clear()
            self.started = t
            self.idle.clear()
            self.building.clear()
            self.motion.clear()
            self.ready.clear()
            return []
        lanes, active = data["lanes"], data["active"]
        self._lead(active, t)
        known = data.get("rosterKnown", True)
        if not known:
            self.prev = None
            self.ready.clear()
            self.motion.clear()
            self.pressure = None
        left = self._flow(data, t) if known else {}
        trimmed = {}
        idle = {}
        build, travel = {}, {}
        offered = set()
        for lane, items in lanes.items():
            offered.update(items)
            jobs = sorted(active.keys() & set(items))
            if jobs:
                trimmed[lane] = {"active": jobs}
            else:
                idle[lane] = self.idle.get(lane, t)
                trimmed[lane] = {"idleSec": round(t - idle[lane], 1)}
        events = []
        if self.prev and (opened := idle.keys() - self.idle.keys()):
            events.append({"kind": "capacity-open", "ids": sorted(opened)})
        if names := left.keys() & offered:
            events.append({"kind": "capacity-loss", "ids": sorted(names)})
        self.idle = idle
        self.prev = data if known else None
        self.history.append((t, data["cash"]))
        while len(self.history) > 1 and t - self.history[0][0] > self.window:
            self.history.popleft()
        while self.entries and t - self.entries[0][0] > self.window:
            self.entries.popleft()
        joined, departed = Counter(), Counter()
        for _, arrivals, losses in self.entries:
            joined.update(arrivals)
            departed.update(losses)
        summary = {
            "windowSec": round(min(self.window, t - self.started), 1),
            "lanes": trimmed,
        }
        if known:
            summary.update(joined=dict(joined), departed=dict(departed))
        if self.history[0][1] is not None and data["cash"] is not None:
            summary["cashDelta"] = data["cash"] - self.history[0][1]
        pressure = self.pressure and 0 <= t - self.pressure[0] <= self.window
        if pressure:
            summary["pressure"] = {"at": list(self.pressure[1]), "ageSec": round(t - self.pressure[0], 1)}
        for name in sorted(offered & self.build.keys()):
            build[name] = round(median(self.build[name]), 1)
            if pressure and name in self.origin and len(self.rates[name]) >= 2:
                distance = _distance(self.origin[name], self.pressure[1])
                travel[name] = round(distance / median(self.rates[name]), 1)
        if build:
            summary["buildSec"] = build
        if travel:
            summary["travelSec"] = travel
        if data.get("supply") is not None or self.supply.follow or self.supply.pending:
            counts = Counter(v[0] for v in data["members"].values())
            if data.get("supply") is not None:
                info = dict(data["supply"], windowSec=self.window)
                if known:
                    info["rosterOffered"] = sorted(counts.keys() & offered)[:24]
                data = dict(data, supply=info)
                if pressure:
                    summary["pressure"].update(type=self.pressure[2], offered=self.pressure[2] in offered)
            events.extend(self.supply.observe(sample, data, summary, counts))
        self.frames[(sample.tick, t)] = summary
        if len(self.frames) > 128:
            del self.frames[next(iter(self.frames))]
        return events

    def read(self, sample):
        if sample.session != self.session:
            return None
        return deepcopy(self.frames.get((sample.tick, sample.clock)))

"""Explicit, event-driven local custody. A monitor never selects or submits an action."""

from dataclasses import dataclass, field

EVENT = "opportunity"


@dataclass
class Waypoints:
    """Actor-supplied choices, not a route planner. One owner, one trip in flight.

    A vote cannot advance this list. The writer must report success and the
    adapter must then observe all commanded members simultaneously in range.
    """
    points: tuple
    tolerance: int
    visited: set = field(default_factory=set)
    traveling: tuple | None = None

    def remaining(self):
        return [p for i,p in enumerate(self.points) if i not in self.visited]

    def offered(self):
        return [] if self.traveling else self.remaining()

    def acknowledge(self, key, frame, subjects, point):
        if point is None:
            if self.traveling and set(subjects).intersection(self.traveling[2]):
                self.traveling = None
            return
        if subjects and point in self.offered():
            self.traveling = (key, frame, tuple(subjects), self.points.index(point))

    def observe(self, tick, positions, distance):
        if not self.traveling or tick <= self.traveling[1]:
            return
        key, _, ids, index = self.traveling
        if not all(i in positions and distance(positions[i], self.points[index]) <= self.tolerance
                   for i in ids):
            return
        self.visited.add(index)
        self.traveling = None
        return {"order": key, "visitedFrame": tick, "point": self.points[index], "remaining": len(self.remaining())}

    def public(self):
        return {"visited": [self.points[i] for i in sorted(self.visited)],
                "movingTo": self.points[self.traveling[-1]] if self.traveling else None}

GUIDE = (
    '\n前线可按任务持续托管给本地副官。tasks 的 scope 模式另可用 when:{event:"opportunity",'
    "exceptionsOnly:true}，可附 test。登记时已有机会、范围内新对象出现或可行动集合改变时，"
    "由本地按你的 intent 和权限自主判断，不周期重发。exceptionsOnly 可省略，"
    "true 时已覆盖的普通接触由本地先管，显式订阅、损失、遇险、失败和交还仍能唤醒你。"
    "本地交还时该托管结束。你可用 until 指定提前交接条件，随时 revoke 或给出新直令。"
    "你预设的 do 拿到提交回执后，涉及成员默认退出原持续托管（不可拆组则整组交还）。"
    '见到回执后可重新授权。希望原托管继续时，在其 when 内加 afterDirect:"continue"。'
    '\n只有上述 opportunity+scope 在 lifetime:"session" 时还可省略 uses，跨命令持续到你收回、'
    'until 命中、本地交还、失去成员或本局会话结束。无需定期续签，不能跨局或重连。'
    '不同编队用不同 id，普通编队同名重授才会更换名单，不自动拉入新成员。'
    '可在 when 加 reconsiderOn 事件名数组。成员事件可独立触发已有权限内的选择，未授予的动作不会自动开放。'
    '同一 opportunity 任务可选填顶层 phases:[{name,test,actions,intent?},…]。'
    '由你按公开事实划分阶段，进入阶段时本地可重新选择，actions 只能取 scope.actions 的子集。'
    '同时匹配、多义、条件未知、无匹配或空动作时暂停本地发令。各阶段共用原范围、次数和交还条件。'
    'leftMs 或 leftUses 为 null 表示未另限，eligibleNow 为当前可选范围，covered 仅表示已交本地处理。'
)


@dataclass
class Monitor:
    exceptions_only: bool
    after_direct: str = "yield"
    current: dict = field(default_factory=dict)
    dirty: bool = False
    handled: frozenset = frozenset()
    reconsider: frozenset = frozenset()
    pending_members: dict = field(default_factory=dict)
    superseded: set = field(default_factory=set)
    trigger_deadline: float = 0

    @classmethod
    def from_rule(cls, rule, mission, adapter):
        if rule.get("event") != EVENT:
            return None
        if (
            not mission
            or not callable(getattr(adapter, "opportunities", None))
            or not callable(getattr(adapter, "yield_scope", None))
            or rule.keys() - {"event", "exceptionsOnly", "test", "afterDirect", "reconsiderOn"}
            or rule.get("afterDirect", "yield") not in ("yield", "continue")
            or type(rule.get("exceptionsOnly", False)) is not bool
        ):
            raise ValueError(
                "opportunity requires a supported live scope, optional test, boolean exceptionsOnly "
                "and afterDirect yield or continue"
            )
        events = rule.get("reconsiderOn", [])
        if not isinstance(events, list) or not all(
            isinstance(s, str) and s in getattr(adapter, "member_events", ()) for s in events
        ):
            raise ValueError("reconsiderOn requires supported member events")
        return cls(rule.get("exceptionsOnly", False), rule.get("afterDirect", "yield"),
                   reconsider=frozenset(events))

    def advance(self, eligible, sample, busy, events=(), *, independent=(), lifetime=None, affected_only=False):
        # The adapter supplies stable visible opportunity IDs -> bound actors.
        # Positions/health can drift without causing repeated commands. A gap
        # is observed even while busy; only the latest live set can be offered.
        independent = set(independent)
        if eligible != self.current:
            self.superseded.clear()
            self.current = eligible
            self.handled = self.handled.intersection(eligible)
            self.dirty = bool(eligible)
        if self.reconsider:
            actors = {i for group in eligible.values() for i in group} | independent
            self.pending_members = {k: v for k, v in self.pending_members.items()
                                    if k[1] in actors and sample.clock < v[1]}
            for event in events:
                affected = actors.intersection(map(str, event.get("ids", ())))
                if event.get("kind") in self.reconsider and affected:
                    if not affected_only:
                        self.superseded.clear()
                    deadline = sample.clock + lifetime if lifetime is not None else float("inf")
                    for uid in sorted(affected):
                        self.pending_members[event["kind"], uid] = sample.tick, deadline
        if not (self.dirty or self.pending_members) or busy:
            return None
        trigger = None
        if self.pending_members:
            # One decision per distinct signal, with deadlines per affected member.
            # Coalesce repeat hits on the same member only. Never lose a simultaneous arrival.
            (kind, _), (tick, self.trigger_deadline) = next(iter(self.pending_members.items()))
            members = sorted(uid for (name, uid), value in self.pending_members.items()
                             if name == kind and value == (tick, self.trigger_deadline))
            for uid in members:
                del self.pending_members[kind, uid]
            trigger = dict(kind=kind, members=members, tick=tick)
        self.dirty = bool(affected_only and trigger and self.dirty and any(
            set(group).isdisjoint(trigger["members"]) for group in eligible.values()))
        self.handled = frozenset()
        return {"kind": EVENT, "ids": sorted(eligible), "tick": sample.tick,
                **({"trigger": trigger} if trigger else {})}

    def restrict(self, eligible, independent=()):
        """A writer check can only remove coverage, never add a target or offer work."""
        if self.pending_members:
            allowed = set(independent).union(*eligible.values())
            self.pending_members = {k:v for k,v in self.pending_members.items() if k[1] in allowed}
        narrowed = {}
        for key, actors in self.current.items():
            remain = tuple(i for i in actors if i in eligible.get(key, ()))
            if remain:
                narrowed[key] = remain
        if narrowed != self.current:
            self.handled = frozenset(k for k in self.handled if k in narrowed and narrowed[k] == self.current[k])
            self.current = narrowed
            self.dirty = bool(narrowed)

    def detach(self, removed):
        """Project the visible set now. Do not re-offer an unchanged sibling decision."""
        removed = frozenset(removed)
        self.current = {
            key: remaining for key, actors in self.current.items()
            if (remaining := tuple(i for i in actors if i not in removed))
        }
        self.dirty = bool(self.current) and self.dirty
        self.pending_members = {k:v for k,v in self.pending_members.items() if k[1] not in removed}
        self.handled = frozenset()

    def covers(self, ids):
        return bool(self.exceptions_only and ids and ids <= self.handled and ids <= self.current.keys())

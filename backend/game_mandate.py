"""Explicit, event-driven local custody. A monitor never selects or submits an action."""

from dataclasses import dataclass, field

EVENT = "opportunity"
GUIDE = (
    '\n前线可按任务持续托管给 Qwen。tasks 的 scope 模式另可用 when:{event:"opportunity",'
    "exceptionsOnly:true}，可附 test。登记时已有机会、范围内新对象出现或可行动集合改变时，"
    "由本地按你的 intent 和权限自主判断，不周期重发。exceptionsOnly 可省略，"
    "true 时已覆盖的普通接触由本地先管，显式订阅、损失、遇险、失败和交还仍能唤醒你。"
    "本地交还时该托管结束。你可用 until 指定提前交接条件，随时 revoke 或给出新直令。"
    "你预设的 do 拿到提交回执后，涉及成员默认退出原持续托管（不可拆组则整组交还）。"
    '见到回执后可重新授权。希望原托管继续时，在其 when 内加 afterDirect:"continue"。'
    '\n编队托管可选两种期限。普通任务给 durationMs 和 uses。只有上述 opportunity+scope 可改填'
    ' lifetime:"session"（与 scope 同层，省去 durationMs，uses 可选限次），跨命令持续到你收回、'
    'until 命中、本地交还、失去成员或本局会话结束。无需定期续签，不能跨局或重连。'
    '不同编队用不同 id，同名重授才会更换名单，不自动拉入新成员。'
    '可在 when 加 reconsiderOn 事件名数组，当前可行动成员发生指定事件时可重新判断。'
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
    trigger: dict | None = None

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

    def advance(self, eligible, sample, busy, events=()):
        # The adapter supplies stable visible opportunity IDs -> bound actors.
        # Positions/health can drift without causing repeated commands. A gap
        # is observed even while busy; only the latest live set can be offered.
        if eligible != self.current:
            self.trigger = None
            self.current = eligible
            self.handled = self.handled.intersection(eligible)
            self.dirty = bool(eligible)
        if self.reconsider and eligible:
            actors = {i for group in eligible.values() for i in group}
            for event in events:
                affected = actors.intersection(map(str, event.get("ids", ())))
                if event.get("kind") in self.reconsider and affected:
                    self.trigger = dict(kind=event["kind"], members=sorted(affected), tick=sample.tick)
        if not (self.dirty or self.trigger) or busy:
            return None
        self.dirty = False
        self.handled = frozenset()
        trigger, self.trigger = self.trigger, None
        return {"kind": EVENT, "ids": sorted(eligible), "tick": sample.tick,
                **({"trigger": trigger} if trigger else {})}

    def restrict(self, eligible):
        """A writer check can only remove coverage, never add a target or offer work."""
        narrowed = {}
        for key, actors in self.current.items():
            remain = tuple(i for i in actors if i in eligible.get(key, ()))
            if remain:
                narrowed[key] = remain
        if narrowed != self.current:
            self.handled = frozenset(k for k in self.handled if k in narrowed and narrowed[k] == self.current[k])
            self.current = narrowed
            self.dirty = bool(narrowed)
            self.trigger = None

    def detach(self, removed):
        """Project the visible set now. Do not re-offer an unchanged sibling decision."""
        removed = frozenset(removed)
        self.current = {
            key: remaining for key, actors in self.current.items()
            if (remaining := tuple(i for i in actors if i not in removed))
        }
        self.dirty = bool(self.current) and self.dirty
        if self.trigger:
            kept = [uid for uid in self.trigger["members"] if uid not in removed]
            self.trigger = dict(self.trigger, members=kept) if kept else None
        self.handled = frozenset()

    def covers(self, ids):
        return bool(self.exceptions_only and ids and ids <= self.handled and ids <= self.current.keys())

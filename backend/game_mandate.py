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
)


@dataclass
class Monitor:
    exceptions_only: bool
    after_direct: str = "yield"
    current: dict = field(default_factory=dict)
    dirty: bool = False
    handled: frozenset = frozenset()

    @classmethod
    def from_rule(cls, rule, mission, adapter):
        if rule.get("event") != EVENT:
            return None
        if (
            not mission
            or not callable(getattr(adapter, "opportunities", None))
            or not callable(getattr(adapter, "yield_scope", None))
            or rule.keys() - {"event", "exceptionsOnly", "test", "afterDirect"}
            or rule.get("afterDirect", "yield") not in ("yield", "continue")
            or type(rule.get("exceptionsOnly", False)) is not bool
        ):
            raise ValueError(
                "opportunity requires a supported live scope, optional test, boolean exceptionsOnly "
                "and afterDirect yield or continue"
            )
        return cls(rule.get("exceptionsOnly", False), rule.get("afterDirect", "yield"))

    def advance(self, eligible, sample, busy):
        # The adapter supplies stable visible opportunity IDs -> bound actors.
        # Positions/health can drift without causing repeated commands. A gap
        # is observed even while busy; only the latest live set can be offered.
        if eligible != self.current:
            self.current = eligible
            self.handled = self.handled.intersection(eligible)
            self.dirty = bool(eligible)
        if not self.dirty or busy:
            return None
        self.dirty = False
        self.handled = frozenset()
        return {"kind": EVENT, "ids": sorted(eligible), "tick": sample.tick}

    def detach(self, removed):
        """Project the visible set now. Do not re-offer an unchanged sibling decision."""
        removed = frozenset(removed)
        self.current = {
            key: remaining for key, actors in self.current.items()
            if (remaining := tuple(i for i in actors if i not in removed))
        }
        self.dirty = bool(self.current) and self.dirty
        self.handled = frozenset()

    def covers(self, ids):
        return bool(self.exceptions_only and ids and ids <= self.handled and ids <= self.current.keys())

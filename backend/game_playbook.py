"""Actor-authored sequences of capabilities. No planner, driver writes or model calls.

The owner pre-binds every stage to the *same* observation. The sampler alone
may advance the active link, after a receipt and strictly newer evidence. The
native preflight may veto a link but never opens one. All state lives under
Runtime.cv, for this match only.
"""

from copy import deepcopy
from dataclasses import dataclass, field

import game_conditions


MENU = (
    "\n可用 tasks:[{id,intent,durationMs,until?,sequence:[{name,when?,do 或 options 或 scope,expect,checkMs},…]}]。"
    "预案逐段核实再继续，一段一令。仅 options、scope 交副官，do 不用模型。"
    "按 sequenceState 同名重写或 revoke。"
)

GUIDE = (
    '期限也可用 lifetime:"session"。'
    "每段 name 唯一，可另写 intent。省略 when 表示轮到即做。do 由本地原样执行一次，不问副官。"
    "options 或 scope 才授权副官在这一步选择，可用 autonomy 收窄 scope。"
    "每段只发一次，需持续多次判断可另立普通托管。expect 是你指定的可观察结果测试，"
    "checkMs 是提交后等待核实的毫秒数。只有提交后更新的现场证据符合才进入下一段。"
    "看不清不算完成，已满足、超时、失败、放弃或交还都会停下来交你决定。"
    "只绑定现在的成员，无增援自动加入。可并行不同小组，随时 revoke，"
    "同 id 重写整体替换，涉及剩余成员的新直令中断预案。进度见 localControl 的 sequenceState。"
)


@dataclass
class Link:
    """A singly linked chain. A later link cannot rearm a previous one."""

    name: str
    index: int
    total: int
    remaining: frozenset
    following: object = None
    receipt: str | None = None
    after: int = -1
    since: float = 0
    deadline: float = float("inf")
    negative: bool = False
    checked: int = -1
    changes: dict = field(default_factory=dict)

    def interrupted(self, rt, cursor):
        """Include future actors even if the old writer finishes after a replacement was queued."""
        return any(
            (j := rt.last_change.get(c)) and j.completed_cursor > cursor and j.key != self.receipt
            for c in self.remaining
        )

    def view(self):
        row = dict(
            name=self.name,
            index=self.index,
            total=self.total,
            state="verifying" if self.receipt else "ready",
        )
        if self.receipt:
            row.update(key=self.receipt, afterFrame=self.after)
        if self.following:
            row["next"] = self.following.link.name
        return row

    def issued(self, p, job, rt):
        self.receipt = job.key
        self.after = max(rt.latest.tick, job.last_known_tick or 0)
        self.since = job.acknowledged if job.acknowledged is not None else rt.clock()
        self.deadline = self.since + p.spec["checkMs"] / 1000

    def inspect(self, p, rt, sample):
        """Return None until a genuinely later observation can resolve the action."""
        job = rt.by_id[self.receipt]
        if any(rt.last_change.get(c) is not job for c in job.plan.replaces):
            return "superseded"
        if sample.clock > self.deadline:
            return "not-observed" if self.negative else "unknown"
        if sample.tick > self.after and sample.clock >= self.since:
            value = game_conditions.level(p.spec["expect"], rt.driver.facts(sample))
            if value is True:
                return "observed"
            if value is False:
                self.negative = True
        return None


def compile_sequence(raw, build, adapter):
    """Validate all stages before replacing a live grant. No late re-binding."""
    if raw.keys() - {"id", "intent", "durationMs", "lifetime", "until", "sequence"}:
        raise ValueError("put triggers, actions and expectations inside the sequence")
    if not isinstance(raw.get("intent"), str) or not raw["intent"].strip():
        raise ValueError("sequence requires its own intent")
    stages = raw["sequence"]
    if not isinstance(stages, list) or not stages:
        raise ValueError("expected a non-empty sequence")
    if not callable(getattr(adapter, "plan_claims", None)):
        raise ValueError("adapter cannot bind sequence membership")
    inherited = {k: v for k, v in raw.items() if k != "sequence"}
    permits, names = [], set()
    for i, stage in enumerate(stages, 1):
        if (
            not isinstance(stage, dict)
            or stage.keys()
            - {
                "name",
                "intent",
                "when",
                "do",
                "options",
                "scope",
                "expect",
                "checkMs",
                "autonomy",
                "locate",
            }
            or not {"name", "expect", "checkMs"} <= stage.keys()
        ):
            raise ValueError(f"sequence[{i - 1}] needs name, action, expect, checkMs")
        name = stage["name"]
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError("sequence needs distinct stage names")
        names.add(name)
        if "when" in stage and not stage["when"]:
            raise ValueError("omit when for an immediate action")
        spec = {**inherited, "when": {}, "uses": 1, **{k: v for k, v in stage.items() if k != "name"}}
        locate = spec.pop("locate", False)
        if type(locate) is not bool:
            raise ValueError("locate must be boolean")
        p = build(deepcopy(spec))
        if locate:
            if (
                p.via != "direct-task"
                or not callable(getattr(adapter, "expand_located", None))
                or not callable(getattr(adapter, "can_locate", None))
                or not adapter.can_locate(p.bindings[0])
            ):
                raise ValueError("locate requires a supported explicit action")
            p.spec["locate"] = True
        if p.via == "qwen-mission" and (
            (getattr(adapter, "intake", None) and adapter.intake(p.bindings[0]))
            or "visitRadius" in spec["scope"]
        ):
            raise ValueError("use independent ongoing tasks for dynamic intakes or itineraries")
        claims = frozenset(c for b in p.bindings for c in adapter.plan_claims(b))
        if not claims:
            raise ValueError("sequence requires identifiable actors")
        p.link = Link(name, i, len(stages), claims)
        permits.append(p)
    first = permits[0]
    for p, next_p in reversed(list(zip(permits, permits[1:]))):
        next_p.deadline = first.deadline
        p.link.remaining |= next_p.link.remaining
        p.link.following = next_p
    return first


def narrow_mission(p, sample, adapter):
    """One irreversible roster/escort policy for active, dormant and ordinary mandates."""
    reduce = getattr(adapter, "narrow_scope", None)
    update = getattr(adapter, "update_escort", None)
    if p.via != "qwen-mission":
        return
    for n, old in enumerate(p.bindings):
        if n in p.dropped:
            continue
        if reduce:
            reduced, removed = reduce(old, sample)
            if removed:
                p.bindings[n] = reduced
                yield n, "scope-reduced", dict(removed=removed)
        if update and (change := update(p.bindings[n], sample)):
            if "apartActions" in p.spec["scope"]["escort"]:
                if p.inquiry:
                    p.inquiry.invalid.update(p.inquiry.commands)
                if p.monitor:
                    p.monitor.dirty = bool(p.monitor.current)
                    p.monitor.handled = frozenset()
            yield n, "escort-changed", dict(cohesion=change)


def guard(p, rt, sample, adapter, *, offering=False):
    """Fail closed on an interrupted binding, even for a future member."""
    if rt.clock() >= p.deadline:
        return "expired"
    if p.link.interrupted(rt, p.cursor):
        return "plan-interrupted"
    p.link.checked = max(p.link.checked, sample.tick)
    current = p
    while current:
        for n, status, details in narrow_mission(current, sample, adapter):
            # The fast writer veto must not wait for journal I/O. Coalesce
            # changes until the sampler publishes this stage.
            changes = current.link.changes
            if "removed" in details:
                changes.setdefault((n, status), {"removed": []})["removed"].extend(details["removed"])
            else:
                changes[n, status] = details
                if details["cohesion"]["state"] == "lost":
                    return "lost-control"
        owns = adapter.owned
        if current.link.receipt:
            owns = getattr(adapter, "still_controlled", owns)
        if any(not owns(b, sample) for b in current.bindings):
            return "lost-control"
        current = current.link.following
    if (offering or p.inquiry) and game_conditions.matches(p.spec["expect"], rt.driver.facts(sample)):
        # A fact already true is not evidence this command achieved anything.
        return "already-met"
    return None

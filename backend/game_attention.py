"""Match-local scheduling of decisions. Events and actor watches never grant write authority."""

from __future__ import annotations

import unicodedata
from time import time

import game_conditions
import game_tempo
from game_world import passive_roster_event, repeated_notice

PROTOCOL = """本局持续采样，只有局势变化才需要下一轮。无需用短间隔轮询。空对象或 wait:{} 表示等相关变化。wait.stopOn 可订阅事件，wait.until 可写与 when.test 相同的公开事实判断，wait.durationMs 仅在确实需要定时复查时填写。wait.reviewMs 可指定无进展时的复查间隔。等候不会阻塞已授权动作，紧急变化或操作未达预期会打断等候。screen:true 是下一次唤醒时附图，不单独触发新轮。需要立即接着决策可用 wait.durationMs=0。note 供队友下次阅读；有新的紧急交接可同时给 notify:[对方分工名]。只交接信息，不能代别人下令。"""
CONTROL = """你可以预先给多个有条件的 steps；同组互斥预案给每项同一个 branch 名，执行器空闲时按调度顺序选取一项当前满足条件的动作进入核验，其余作废。不同答复的分组独立。要等上一项回执和后续事实可用 after:"observed" + when。条件变化、过期、被覆盖只给回执，不从自然语言补出任何操作。localAttention 如有，仅供参考，是本机的观察排序与建议，不是事实或指令。"""

CONTROL += (
    "\n制定或调整打算时也可考虑突发变化。strategy.advice.contingencies 是可选想法，不代表授权或已执行。"
    "是否采纳、何时调整由你决定。已确定的动作可提前交 react，尚需临场选择可按工具权限交给本地判断，"
    "要自己重看可订阅变化或请求 consult。对照 outstanding、localControl（如有）、outcomes 和新观察。"
    "没有实质变化时原计划可以继续，不按经过的时间重复下令。"
)

# The adapter decides which *observations* concern each role. No action policies here.
ALWAYS = frozenset({"result", "viewer-command", "hud"})
FAILURE = frozenset({"rejected", "partial", "not-sent", "unknown", "failed"})


def validate(wait, tools, driver):
    if not isinstance(wait, dict):
        raise TypeError("wait must be an object")
    names = wait.get("stopOn", [])
    if not isinstance(names, list) or any(not isinstance(x, str) for x in names):
        raise ValueError("wait.stopOn needs event names")
    known = getattr(tools, "supported_events", None)
    if known:
        # A directed handoff belongs to the crew, not to any game adapter.
        # This is a watch subscription only, never an executable predicate.
        known = set(known) | {"handoff"}
    if known and (unknown := set(names) - known):
        raise ValueError(f"unsupported wait events {sorted(unknown)}; available {sorted(known)}")
    for key in ("durationMs", "reviewMs"):
        if key in wait and (
            not game_conditions.number(wait[key]) or wait[key] < 0 or (key == "reviewMs" and not wait[key])
        ):
            raise ValueError("invalid wait." + key)
    if "until" in wait:
        game_conditions.validate_rule({"test": wait["until"]}, driver)


class Edges:
    """Per-consumer episode detection; preserve the unfiltered journal and raw predicate stream."""

    def __init__(self, continuous=()):
        self.previous = None
        self.last = {}
        self.gaps = {"contact": 5.0, **dict.fromkeys(continuous, 2.0)}

    def new(self, event):
        kind = event["kind"]
        if kind in ("left-view", "roster-left"):
            reset = "contact" if kind == "left-view" else "damage"
            for item in event.get("ids", ()):
                self.last.pop((reset, str(item)), None)
        if kind == "hud":
            previous, self.previous = self.previous, event
            return not repeated_notice(previous, event)
        if kind not in self.gaps or not event.get("ids"):
            return True
        changed = False
        for item in event["ids"]:
            key = kind, str(item)
            at = event["at"]
            previous = self.last.get(key)
            changed |= previous is None or at - previous >= self.gaps[kind] or at < previous
            self.last[key] = at
        return changed


class Briefings:
    """Deduplicate advisory wakeups only. Raw observations stay visible on the next turn."""

    def __init__(self):
        self.notice = None
        self.objects = {}
        self.merged = {}

    def repeat(self, event, sample, contact_key, *, explicit=False, passive=False):
        kind = event["kind"]
        duplicate = False
        if kind == "hud" and passive:
            key = tuple(unicodedata.normalize("NFKC", row.get("text") or "").strip()
                        for row in event.get("lines", ()) if isinstance(row, dict))
            duplicate = bool(key and all(key) and key == self.notice)
            self.notice = key
        elif kind == "contact" and contact_key and passive:
            keys = contact_key(sample, event)
            duplicate = bool(keys) and all(self.objects.get(k) == v for k,v in keys.items())
            self.objects.update(keys)
        elif kind in ("damage", "roster-left", "capacity-loss", "progress-changed"):
            self.objects.clear()
            self.notice = None
        if not duplicate or explicit:
            return False
        self.merged[kind] = self.merged.get(kind, 0) + 1
        return True


class DeliveredFacts:
    """Hold ordinary inspect votes for the next observation when the fact is already in this turn.

    A vote does not establish that a fact was delivered. Only full game views replace
    the comparison set. Urgency, an unseen subject or a change defeats coalescing.
    """

    def __init__(self):
        self.known = {}
        self.deferred = set()

    def replace(self, keys):
        self.known = dict(keys)

    def redundant(self, proposal, current):
        uid = str(proposal.get("subject"))
        return bool(proposal.get("signal") == "contact" and proposal.get("action") == "inspect"
                    and proposal.get("urgent") is False and not proposal.get("target")
                    and current is not None and self.known.get(uid) == current)


class Watch:
    """A cursor independent of admission and of the model's in-flight supplements."""

    def __init__(self, loop):
        self.loop = loop
        self.rt = loop.rt
        self.primary = loop.role.name == loop.board.roles.primary
        self.edges = Edges(getattr(loop.tools, "continuous_signals", ()))
        self.scanned = 0
        self.wake = {"reason": "initial"}
        self.last_progress = game_tempo.routine(self.rt)
        self.last_strategy = 0
        self.last_material = 0
        self.stalls = set()
        self.briefings = Briefings() if getattr(loop.tools, "merge_briefings", False) else None

    def _event(self, event, sample, wait, direct):
        role = self.loop.role
        kind, key = event["kind"], event.get("key")
        explicit = wait.get("stopOn")
        if kind in ALWAYS:
            return True
        if kind == "handoff":
            return role.name in event["to"]
        if kind == "local-return":
            return role.name == event["to"]
        if kind == "advice":
            if role.controls and role.name in event.get("considerBy", ()):
                return True
            return (role.controls and event.get("topic") != "strategy") or (explicit and kind in explicit)
        if kind in ("receipt", "progress-changed", "arrived"):
            if not self.loop.mine(key):
                return bool(not role.controls and explicit and kind in explicit)
            if kind != "receipt":
                return True
            if event.get("status") in FAILURE:
                return True
            if key in direct or (explicit and kind in explicit):
                return True
            job = self.rt.by_id.get(key)
            return bool(job and job.request.get("react"))
        if explicit and kind in explicit:
            return True
        if passive_roster_event(event):
            return False
        if self.primary and kind == "contact":
            local = getattr(self.rt, "delegation", None)
            if local and local.covers(role.name, event):
                return False
        route = getattr(self.loop.tools, "attention_route", None)
        if route:
            return route(role, event, sample, bool(explicit))
        if self.primary and kind in getattr(self.loop.tools, "fast_signals", ()):
            return True
        return not explicit and kind in (role.wake or getattr(self.loop.tools, "wake", ()))

    def _scan(self, sample, stop, cursor, wait, direct):
        found = None
        for event in self.rt.events[self.scanned : stop]:
            kind = event["kind"]
            if self.briefings and not self.primary and self.briefings.repeat(
                event, sample, getattr(self.loop.tools, "contact_key", None),
                explicit=kind in (wait.get("stopOn") or ()), passive=not self.loop.role.controls
            ):
                continue
            if (not self.edges.new(event) or passive_roster_event(event)) and kind not in (wait.get("stopOn") or ()):
                continue
            if kind in ("start", "hud", "production-ready", "joined", "arrived", "support-change"):
                self.last_progress = game_tempo.routine(self.rt, sample)
            if kind in (
                "start",
                "hud",
                "production-ready",
                "joined",
                "arrived",
                "support-change",
                "capacity-open",
                "capacity-loss",
                "supply-review",
                "focus-met",
                "damage",
                "contact",
                "roster-left",
                "progress-changed",
            ):
                self.last_material = event["index"]
            if (
                event["index"] > cursor
                and self._event(event, sample, wait, direct)
                and (not found or kind in ALWAYS or kind in ("damage", "progress-changed"))
            ):
                found = {"reason": kind, "event": event["index"], "observedAt": event["at"]}
        self.scanned = stop
        return found

    def mark(self, sample, cursor):
        self._scan(sample, cursor, cursor, {}, set())
        if self.briefings and self.briefings.merged:
            self.wake["alsoObserved"] = self.briefings.merged
            self.briefings.merged = {}
        self.loop.log("wake", dict(self.wake, step=self.loop.step, at=time(), frame=sample.tick))

    def strategy_due(self):
        if self.last_material > self.last_strategy or self.wake["reason"] in ("stalled", "review", "initial"):
            self.last_strategy = self.last_material
            return True
        return False

    def validate(self, wait):
        validate(wait, self.loop.tools, self.rt.driver)

    def sleep(self, wait, cursor, orders):
        self.validate(wait)
        requested = wait.get("durationMs")
        started = self.rt.clock()
        deadline = started + requested / 1000 if requested is not None else float("inf")
        # No role polls when idle. The primary gets a progress review, never an automatic move.
        review = wait.get("reviewMs", 35000 if self.primary else None)
        direct = {j.key for j in orders if not wait and not j.request.get("when") and not j.request.get("after")}
        while not self.rt.end.is_set():
            sample, stop = self.rt.snapshot()
            if not sample or sample.world.get("terminal"):
                return
            wake = self._scan(sample, stop, cursor, wait, direct)
            if not wake and self.primary and self.rt.strategy_watch:
                _, signal = self.rt.strategy_watch.due(sample)
                if signal:
                    wake = {"reason": "strategy-review", **signal}
            if (
                not wake
                and "until" in wait
                and game_conditions.matches(wait["until"], self.rt.driver.facts(sample))
            ):
                wake = {"reason": "until"}
            if not wake and self.loop.role.controls:
                with self.rt.cv:
                    tracks = list(self.rt.progress.tracks.items())
                active = set()
                for key, track in tracks:
                    if self.loop.mine(key) and track.unchanged is not None and game_tempo.stationary(self.rt, sample, track) >= 5:
                        active.add(key)
                if active - self.stalls:
                    wake = {"reason": "stalled", "ids": sorted(active - self.stalls)}
                self.stalls = active
            now = self.rt.clock()
            if not wake and now >= deadline:
                wake = {"reason": "requested"}
            due = self.last_progress + review / 1000 if review is not None else float("inf")
            review_now = game_tempo.routine(self.rt, sample) if game_tempo.hz(self.rt) else now
            if review_now >= due:
                self.last_progress = review_now
                wake = dict(wake or {"reason": "review"}, checkProgress=True)
            if wake:
                self.wake = dict(wake, frame=sample.tick, at=time())
                self.loop.last_wait_sec = round(max(0, now - started), 3)
                self.loop.log(
                    "waits",
                    {
                        "step": self.loop.step,
                        "requestedMs": requested,
                        "actualSec": self.loop.last_wait_sec,
                        "at": time(),
                        "wake": wake["reason"],
                        "event": wake.get("event"),
                    },
                )
                return
            # Snapshot identity matters even if this frame did not produce an event.
            with self.rt.cv:
                if self.rt.latest is sample and len(self.rt.events) == stop and not self.rt.end.is_set():
                    # New samples notify the condition, even while the world clock is stopped.
                    poll = 1 if game_tempo.hz(self.rt) else due - self.rt.clock()
                    self.rt.cv.wait(min(1, max(0, min(deadline - self.rt.clock(), poll))))

"""Match-scoped revocable options and task boundaries for an event-driven controller.

The local model never gets a driver. A release is one letter on an actor-authored
menu or a verified action within an explicit live scope. All changes share Runtime.cv with
the one native writer. Only inference runs outside that lock.
"""

from __future__ import annotations

import re
import threading
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
from time import time

import game_conditions
import game_cooperation
import game_dispatch
import game_formation
import game_mandate
import game_playbook
import game_task_rules

HELP = """本局多一种可选工具。你仍是操作负责人，本地副官 默认只建议。你可以自主授予、收回有限操作权，或一直不授。只有你在答复顶层明确提交 delegate 或 tasks 才能登记。delegate 是数组，可与 steps 一起提交。每项都写 id(自取短名)、when、durationMs(从登记起的有效毫秒)、uses(最多提交几次)、options(允许的动作列表)，可加 intent 表达判断意图。when 用 event 和可选 subject，或用 test(由不成立变为成立，登记时已成立也算)，也可同时指定事件与 test。每次匹配，本地可选其中一个提交、放弃或交回。与受托操作冲突的新直令优先，直令之间仍按原队列调度。localControl 显示仍有效的范围和近期结果。顶层 revoke:[授权名] 收回，["*"] 全收回；同名重授替代旧授权。撤回影响尚未提交的操作。仅限本局，恢复连接后不自动恢复授权。"""
HELP += (
    "\nwhen.subjects 可替代单个 subject，按指定 ID 中任一对象触发，仅传递命中的 ID。"
    "触发范围不改变 options 里的执行者。interruptRoute 默认 false；为 true 时，你允许本地应变"
    "在提交成功后取代你对相同成员尚未发出的后续路点。新指令、已在执行的操作、观众指令与独立条件指令仍优先。"
)
LETTERS = "ABCDEFGHIJKLMNOP"


def _events(events, rule):
    subjects = rule.get("subjects")
    scope = set(map(str, subjects)) if subjects else None
    for event in events:
        if not game_conditions.event_matches(event, rule):
            continue
        if scope is None:
            yield event
        else:
            ids = [str(i) for i in event.get("ids", ()) if str(i) in scope]
            if ids:
                yield dict(event, ids=ids)


@dataclass
class Permit:
    spec: dict
    owner: str
    step: int
    deadline: float
    cursor: int
    bindings: list
    admitted: int = 0
    used: int = 0
    level: bool = False
    dropped: set = field(default_factory=set)
    busy: bool = False
    key: str | None = None
    inquiry: Inquiry | None = None
    via: str = "qwen"
    lesson_source: str | None = None
    monitor: game_mandate.Monitor | None = None
    phase: dict | None = None
    phase_frame: int = -1
    link: game_playbook.Link | None = None

    @property
    def name(self):
        return self.spec["id"]

    @property
    def remaining(self):
        return self.spec["uses"] - self.used if "uses" in self.spec else None

    @property
    def available(self):
        return self.remaining is None or self.remaining > 0


@dataclass
class Inquiry:
    permit: Permit
    sample: object
    event: dict
    cursor: int
    commands: dict
    changes: dict
    deadline: float
    serial: int
    invalid: set = field(default_factory=set)
    before: object = None
    consult: str | None = None
    opportunities: dict | None = None
    scope: dict | None = None
    sighted: int | None = None
    displaced: set = field(default_factory=set)
    requested: str | None = None


class Delegation:
    """Adapter owns facts, scope validation and projection, never the choice."""

    def __init__(self, choose, adapter, *, ttl=4.0, book=None, cooperation=None):
        self.book = book
        self.cooperation = cooperation or game_cooperation.Cooperation()
        self.choose, self.adapter, self.ttl = choose, adapter, ttl
        self.has_scope = all(callable(getattr(adapter, k, None))
                             for k in ("bind_scope", "expand_scope", "within_scope"))
        menu = game_task_rules.menu(adapter.scope_help if self.has_scope else None)
        plan_guide = ""
        if callable(getattr(adapter, "plan_claims", None)):
            menu += game_playbook.MENU + getattr(adapter, "plan_help", "")
            plan_guide = game_playbook.GUIDE
        if self.has_scope and all(callable(getattr(adapter, k, None)) for k in ("opportunities", "yield_scope")):
            menu += game_mandate.GUIDE
        self.instructions = (self.cooperation.intro() + "\n" + HELP + menu
                             + game_task_rules.GUIDE + plan_guide + "\n" + adapter.help)
        self.checks = game_task_rules.Checks()
        # The same concise contract survives compaction and in-flight updates.
        # No suggested use, preferred action, expiry or scenario-specific cue.
        self.menu = (
            "顶层可选 delegate:[{id,when,durationMs,uses,options,intent?,interruptRoute?}] 本地副官 可择一、放弃或交回。"
            "when 用 {event,subject?,test?} 或 {test}，单个 subject 可换 subjects 数组。"
            "interruptRoute:true 允许中断同成员未发的后续路点，默认不打断。revoke:[id] 撤回，[\"*\"] 全收回。"
            + getattr(adapter, "option_format", "")
            + menu
        )
        self.active, self.changes, self.keys = {}, {}, {}
        self.direct_receipts, self.direct_pending = {}, {}
        self.history, self.pending = deque(maxlen=4), deque()
        self.serial = 0
        self.stopping = False
        self.checked = None
        self.interrupted_at = {}
        # One ordered actor stream. A turn may revoke first and grant once
        # afterwards. Preserve the watermark even after a plan disappears.
        self.last_edit = (-1, False)
        self.registry = game_formation.Registry() if hasattr(adapter, "public_roster") else None
        self.worker = threading.Thread(target=self._run, name="local-choice", daemon=True)

    def bind(self, board):
        rt = board.rt
        with rt.cv:
            if rt.delegation or not callable(getattr(rt.driver, "execute_until", None)):
                raise ValueError("one revocation-aware writer is required")
            self.board, self.rt = board, rt
            self.cooperation.session = rt.latest.session
            self.cooperation.owner = board.roles.primary
            self.previous = rt.latest
            if self.registry:
                self._arrivals(rt.latest)
            rt.delegation = board.delegation = self

    def start(self):
        self.worker.start()

    def close(self):
        with self.rt.cv:
            self.stopping = True
            self.revoke_all("match-end")
            self.checks.observe(self, self.rt.latest, closing=True)
            self.cooperation.follow(self, self.rt.latest, closing=True)
            self.rt.cv.notify_all()
        if self.worker.ident is not None:
            self.worker.join(5)

    def _log(self, p, status, *, notice=False, **fields):
        if p.link:
            fields["sequenceState"] = p.link.view()
        if p.monitor and status in {"ignored", "failed", "ambiguous", "unavailable", "covered",
                                   "until", "expired", "exhausted", "lost-control"}:
            p.monitor.handled = frozenset()
            notice = status not in {"ignored","failed"} or self.active.get(p.name) is p
        row = dict(
            id=p.name,
            via=p.via,
            grantStep=p.step,
            role=p.owner,
            status=status,
            at=time(),
            frame=self.rt.latest.tick,
            **fields,
        )
        self.board.log("local-control", row)
        self.cooperation.record(row)
        self.history.append(
            {k: row[k] for k in ("id", "grantStep", "via", "status", "frame", "key", "choice",
                                  "reason", "suggestion", "sourceFrame", "question", "removed", "members",
                                  "cohesion", "positions", "activePhase", "atFrame", "sequenceState") if k in row}
        )
        if notice and not self.rt.end.is_set():
            self.rt.emit("local-return", to=p.owner, grant=p.name, tick=self.rt.latest.tick, status=status)

    def attribute(self, item):
        with self.rt.cv:
            if source := self.keys.get(item["id"]):
                item["localDecision"] = dict(source)

    def covers(self, role, event):
        """Only defer default, completely covered contacts, never damage or explicit watches."""
        if event.get("kind") != "contact":
            return False
        ids = set(map(str, event.get("ids", ())))
        with self.rt.cv:
            pending = set(ids)
            now = self.rt.clock()
            for p in self.active.values():
                if (p.owner == role and p.monitor and p.monitor.exceptions_only and p.deadline > now
                        and (not p.link or not p.link.receipt)
                        and event.get("tick", -1) >= p.admitted):
                    pending.difference_update(p.monitor.handled.intersection(p.monitor.current))
            return bool(ids) and not pending

    def _display_spec(self, p):
        result = deepcopy(p.spec)
        if p.via == "qwen-mission" and hasattr(self.adapter, "remaining_scope"):
            result["scope"] = self.adapter.remaining_scope(result["scope"], p.bindings, p.dropped)
            if self._intake(p):
                result["scope"]["intake"] = self.adapter.intake_view(p.bindings[0], self.rt.latest)
        return result

    def _intake(self, p):
        if p.via == "qwen-mission" and hasattr(self.adapter, "intake"):
            return self.adapter.intake(p.bindings[0])

    def _arrivals(self, sample, events=(), *, writer=False):
        """Take one snapshot for all mandates. Never enroll from a writer-only check."""
        ids, describe = self.adapter.public_roster(sample)
        fresh = self.registry.record(sample.tick, ids, describe, writer=writer)
        if writer:
            prior = {}
            for p in self.active.values():
                if intake := self._intake(p):
                    if "phases" in p.spec:
                        # A first sighting while the owner has closed intake
                        # cannot acquire rights from a subsequent open sampler.
                        phase = game_task_rules.current_phase(p.spec, self.rt.driver, sample)
                        gate = p.spec["when"].get("test")
                        if (not phase or not phase["actions"] or
                                gate and not game_conditions.matches(gate, self.rt.driver.facts(sample))):
                            for uid in ids:
                                seen = intake.admitted.get(uid) or self.registry.unconfirmed.get(uid)
                                if seen and sample.tick <= seen.tick:
                                    intake.excluded_at_birth.add(uid)
                    pending = self.adapter.member_handles(p.bindings[0])
                    lost = intake.conflicts(pending, p.admitted, sample.tick, ids, describe,
                                            self.adapter.formation_distance)
                    prior.update({"entity:" + uid: "earlier-evidence" for uid in lost})
            self._retire_intakes(prior)
            return
        if not fresh or not self.active:
            return
        selectors, blocked = {}, set()
        for p in self.active.values():
            if intake := self._intake(p):
                if intake.continuing:
                    # Last member lost on the same tick as a new arrival: an
                    # ended formation cannot transfer its authority to a stranger.
                    narrowed, _ = self.adapter.narrow_scope(p.bindings[0], sample)
                    if not self.adapter.owned(narrowed, sample):
                        continue
                if (self.rt.clock() < p.deadline and p.available
                        and (sample.tick >= p.phase_frame
                             or game_task_rules.current_phase(p.spec, self.rt.driver, sample) is p.phase)
                        and not game_task_rules.ended(p.spec, self.rt.driver, sample, events)
                        and self._condition(p, sample)):
                    selectors[p.name] = intake, p.admitted
            else:
                for index, binding in enumerate(p.bindings):
                    if index not in p.dropped:
                        blocked.update(self.adapter.member_handles(binding))
        if not selectors:
            return
        blocked.update(uid for uid in fresh if "entity:" + uid in self.changes)
        offers, conflicts = self.registry.match(fresh, describe, self.adapter.formation_distance,
                                                selectors, blocked, self.interrupted_at)
        for name, members in conflicts.items():
            self._log(self.active[name], "intake-conflict", members=members, notice=True)
        for name, batch in offers.items():
            p = self.active[name]
            self.adapter.admit(p.bindings[0], batch)
            self._log(p, "intake-bound", notice=True, members=list(batch),
                      positions={k: entry.point for k, entry in batch.items()},
                      firstSeen={k: entry.tick for k, entry in batch.items()})

    def _release_arrival(self, p, q, reason):
        """A new member has only one assignment. No retry, implicit chase or renewal."""
        if (not q or self.active.get(p.name) is not p or not self._intake(p)
                or self._intake(p).continuing):
            return
        releases = dict.fromkeys(q.changes, reason)
        reduced, removed, _ = self.adapter.yield_scope(p.bindings[0], releases)
        if removed:
            p.monitor.detach(removed)
            self._log(p, "intake-released", reason=reason, members=removed, notice=True)
            if reduced is None:
                self._drop(p, "intake-complete")
            else:
                p.bindings[0] = reduced

    def view(self):
        with self.rt.cv:
            now = self.rt.clock()
            active = [
                dict(
                    self._display_spec(p),
                    via=p.via,
                    grantStep=p.step,
                    leftMs=int((p.deadline - now) * 1000) if "durationMs" in p.spec else None,
                    leftUses=p.remaining,
                    issued=p.used,
                    disabledOptions=sorted(i + 1 for i in p.dropped),
                    **({"sequenceState": p.link.view()} if p.link else {}),
                    **({"activePhase": p.phase["name"] if p.phase else None}
                       if "phases" in p.spec else {}),
                    **({"covered": sorted(p.monitor.handled),
                        "eligibleNow":deepcopy(p.monitor.current)} if p.monitor else {}),
                )
                for p in self.active.values()
                if p.deadline > now and (p.available or p.link)
            ]
            if inspect := getattr(self.adapter, "filter_gap", None):
                for entry in active:
                    permit = self.active[entry["id"]]
                    if permit.monitor and self._condition(permit, self.rt.latest):
                        gap = {}
                        for n, binding in enumerate(permit.bindings):
                            if n not in permit.dropped:
                                gap.update(inspect(binding, self.rt.latest))
                        if gap:
                            entry["filterGap"] = gap
            view = dict(active=active, recent=deepcopy(list(self.history)), **self.cooperation.view())
            if self.checks.recent:
                view["checks"] = list(self.checks.recent)
            return view

    def _compile(self, role, spec, origin, step, *, task=False, phased=False, sequence=False):
        fields = {"id", "when", "uses", "durationMs", "options", "intent", "interruptRoute"}
        if task:
            fields.add("lifetime")
        mission = task and isinstance(spec, dict) and "scope" in spec
        if mission:
            if not self.has_scope:
                raise ValueError("adapter does not support task scopes")
            fields = fields - {"options"} | {"scope"}
        if not isinstance(spec, dict) or spec.keys() - fields:
            raise ValueError("unknown delegation fields")
        if type(spec.get("interruptRoute", False)) is not bool:
            raise ValueError("interruptRoute must be a boolean")
        if not isinstance(spec.get("id"), str) or not re.fullmatch(r"[\w.-]{1,64}", spec["id"]):
            raise ValueError("missing/invalid delegation id")
        standing = "lifetime" in spec
        if standing and (spec["lifetime"] != "session" or "durationMs" in spec):
            raise ValueError("choose durationMs plus uses or lifetime=session plus uses (optional for opportunity scope)")
        for name in ("durationMs", "uses"):
            if standing and name not in spec:
                continue
            if type(spec.get(name)) is not int or not 0 < spec[name] <= 86400000:
                raise ValueError("positive integer required: " + name)
        if not isinstance(spec.get("intent", ""), str):
            raise ValueError("invalid delegation intent")
        rule = spec.get("when")
        if not isinstance(rule, dict) or (not rule and not sequence):
            raise ValueError("delegate.when requires a public event or test")
        game_conditions.check_write_events(spec)
        monitor = game_mandate.Monitor.from_rule(rule, mission, self.adapter)
        # Repeated event/condition work always needs a finite submission budget.
        # Only the opportunity monitor tracks which choices have already been handled.
        if standing and not monitor and "uses" not in spec:
            raise ValueError("session task requires uses unless it monitors an opportunity scope")
        if not monitor and rule.keys() & {"exceptionsOnly", "afterDirect", "reconsiderOn"}:
            raise ValueError("exceptionsOnly, afterDirect and reconsiderOn apply only to opportunity in tasks[].when")
        if not monitor and rule.keys() - {"event", "subject", "subjects", "test"}:
            raise ValueError("unknown trigger field")
        game_conditions.validate_rule(
            {k: v for k, v in rule.items() if k not in ("exceptionsOnly", "afterDirect", "reconsiderOn")}, self.rt.driver
        )
        if not monitor and "event" in rule and rule["event"] not in self.adapter.events:
            raise ValueError("unsupported local event")
        if mission:
            if not isinstance(spec.get("scope"), dict) or not spec["scope"]:
                raise ValueError("explicit task scope required")
            if phased and not callable(getattr(self.adapter, "phase_scope", None)):
                raise ValueError("adapter cannot enforce phases")
            scope_rule = dict(rule, phased=True) if phased else rule
            bindings = self.adapter.bind_scope(deepcopy(spec["scope"]), scope_rule, origin, self.rt.latest)
            if not isinstance(bindings, list) or not bindings:
                raise ValueError("no eligible task members")
        else:
            options = spec.get("options")
            if not isinstance(options, list) or not 1 <= len(options) <= len(LETTERS):
                raise ValueError("expected 1..16 specific local options")
            bindings = [self.adapter.bind(opt, rule, origin, self.rt.latest) for opt in options]
        handles = getattr(self.adapter, "tracked_handles", None) or getattr(self.adapter, "member_handles", None)
        if handles and any(origin.tick <= self.interrupted_at.get(uid, -1)
                           for binding in bindings for uid in handles(binding)):
            raise ValueError("member control interrupted since this observation")
        return Permit(
            deepcopy(spec),
            role.name,
            step,
            float("inf") if standing else self.rt.clock() + spec["durationMs"] / 1000,
            len(self.rt.events),
            bindings,
            admitted=self.rt.latest.tick,
            monitor=monitor,
        )

    def _task(self, role, raw, origin, step, cursor, *, sequence=False):
        compiled = game_task_rules.task(raw, self.rt.driver, self.adapter.events)
        if "until" in raw and not callable(getattr(self.rt.driver, "preflight_events", None)):
            raise ValueError("adapter cannot recheck task completion before sending")
        p = self._compile(role, compiled, origin, step, task=True, phased="phases" in raw, sequence=sequence)
        if game_task_rules.ended(raw, self.rt.driver, self.rt.latest, self.rt.events[cursor:]):
            raise ValueError("task end already observed")
        p.spec = deepcopy(raw)
        p.lesson_source = game_task_rules.freeze(p.spec, self.book)
        p.via = "qwen-mission" if "scope" in raw else "direct-task" if "do" in raw else "qwen-task"
        return p

    def update(self, role, answer, origin, step, cursor):
        with self.rt.cv:
            if (
                role.name != self.board.roles.primary
                or not role.controls
                or self.stopping
                or type(step) is not int or self.board.owner_of(step) != role.name
                or type(cursor) is not int or not 0 <= cursor <= len(self.rt.events)
            ):
                raise ValueError("invalid authority or observation")
            self.rt.check_current(origin, cursor)
            revoke, grants = answer.get("revoke", []), answer.get("delegate", [])
            if not isinstance(revoke, list) or not all(isinstance(i, str) and i for i in revoke):
                raise ValueError("revoke requires an array of grant names")
            last, granted = self.last_edit
            if step < last or (step == last and (granted or "revoke" in answer)):
                raise ValueError("stale control revision")
            if "revoke" in answer:
                self.last_edit = (step, False)
            # A valid withdrawal is not contingent on a valid replacement.
            self._withdraw(list(self.active) if "*" in revoke else revoke, "revoked", byStep=step)
            if not isinstance(grants, list):
                raise ValueError("delegate must be an array")
            new = [self._compile(role, s, origin, step) for s in grants]
            tasks = answer.get("tasks", [])
            if not isinstance(tasks, list):
                raise ValueError("tasks must be an array")
            originals = {}
            for index, raw in enumerate(tasks):
                try:
                    if isinstance(raw, dict) and "sequence" in raw:
                        p = game_playbook.compile_sequence(
                            raw, lambda s: self._task(role, s, origin, step, cursor, sequence=True), self.adapter
                        )
                        originals[p.name] = deepcopy(raw)
                    else:
                        p = self._task(role, raw, origin, step, cursor)
                except ValueError as exc:
                    retained = sorted({s["id"] for s in (*grants, *tasks)
                                       if isinstance(s, dict) and isinstance(s.get("id"), str)
                                       and s["id"] in self.active})
                    note = f". Earlier grants unchanged: {', '.join(retained)}" if retained else ""
                    raise ValueError(f"tasks[{index}]: {exc}{note}") from exc
                new.append(p)
            names = {p.name for p in new}
            if len(names) != len(new):
                raise ValueError("ambiguous duplicate grant")
            for p in new:
                old = self.active.get(p.name)
                relevant = (p.link.remaining if p.link else frozenset())
                if old and old.link:
                    relevant |= old.link.remaining
                if any((j := self.rt.last_reaction.get(c)) and j.completed_cursor > cursor for c in relevant):
                    raise ValueError("observe the newer reaction before revising this plan")
            occupied = set()
            for p in [*(g for name, g in self.active.items() if name not in names), *new]:
                if p.link:
                    if not occupied.isdisjoint(p.link.remaining):
                        raise ValueError("overlapping sequences: revise or revoke the previous plan")
                    occupied.update(p.link.remaining)
            if new:
                self.last_edit = (step, True)
            if self.registry:
                # Stop the writer before a replacement can journal or close
                # another grant. A read-only escort reference claims nothing.
                # A conditional preset is a reservation only on trigger. It yields
                # members on a positive receipt, never on mere registration.
                claims = {"entity:" + uid: p.name for p in new if p.via != "direct-task"
                          for b in p.bindings for uid in self.adapter.member_handles(b)}
                self._retire_intakes(claims)
            self._withdraw([p.name for p in new], "replaced", byStep=step)
            for p in new:
                if self._intake(p):
                    # A writer can have seen members ahead of the last public frame.
                    # Earlier evidence cannot be turned into a new-arrival privilege.
                    p.admitted = max(p.admitted, self.registry.watermark)
                self._log(p, "armed", scope=originals.get(p.name, p.spec), session=origin.session, observed=origin.tick,
                          after=p.cursor, lessonSource=p.lesson_source)
                self.active[p.name] = p
                if p.via == "qwen-mission" and (detail := getattr(self.adapter, "initial_losses", None)):
                    if removed := detail(p.bindings[0]):
                        self._log(p, "scope-reduced", option=1, removed=removed, notice=True)
                # A new grant may have been composed before a preset actually fired.
                if p.monitor:
                    self._handoff(p, {k: j for k, (at, j) in self.direct_receipts.items() if at > cursor})
            self.rt.cv.notify_all()

    def _retire_intakes(self, claims):
        if not claims:
            return
        incoming = [p for p in self.active.values() if self._intake(p)]
        keys = {p.key for p in incoming if p.key and
                not self.rt.by_id[p.key].plan.replaces.isdisjoint(claims)}
        if keys:
            self.rt.cancel(keys, "explicit-takeover")
        for p in incoming:
            if self.active.get(p.name) is p:
                self._handoff(p, claims)

    def _supersede_members(self, p, claims):
        """An earlier signal is not a fresh reason to overwrite a newer controller action."""
        if not p.monitor or not (p.monitor.pending_members or p.monitor.dirty):
            return
        hit = {uid for i, b in enumerate(p.bindings) if i not in p.dropped
               for uid in self.adapter.yield_scope(b, claims)[1]}
        if not hit:
            return
        if p.monitor.dirty:
            p.monitor.dirty = any(set(group) - hit for group in p.monitor.current.values())
            if p.monitor.dirty:
                p.monitor.superseded.update(claims)
        if p.spec.get("scope", {}).get("eventMembers") == "affected":
            p.monitor.pending_members = {k:v for k,v in p.monitor.pending_members.items() if k[1] not in hit}
        else:
            p.monitor.pending_members.clear()

    def _handoff(self, p, receipts):
        """Yield to a successful preset or an explicit takeover of a fresh member."""
        if not receipts or not p.monitor:
            return
        self._supersede_members(p, receipts)
        if p.monitor.after_direct == "continue":
            if cancel := getattr(self.adapter, "cancel_leg", None):
                for n, old in enumerate(p.bindings):
                    if n not in p.dropped and (prior := cancel(old, receipts)):
                        self._log(p, "leg-superseded", option=n + 1, order=prior, notice=True)
            return
        for n, old in enumerate(p.bindings):
            if n in p.dropped:
                continue
            reduced, removed, keys = self.adapter.yield_scope(old, receipts)
            if not removed:
                continue
            if reduced is None:
                p.dropped.add(n)
            else:
                p.bindings[n] = reduced
            p.monitor.detach(removed)
            self._log(p, "handoff", option=n + 1, removed=removed, by=keys, notice=True)
        if len(p.dropped) == len(p.bindings):
            self._drop(p, "handed-back")

    def _reserved(self, p):
        return bool(self.direct_pending) and any(
            self.adapter.yield_scope(b, self.direct_pending)[1]
            for n, b in enumerate(p.bindings) if n not in p.dropped
        )

    def _reserve(self, job, superseded):
        """Reserve until receipt. Discard a conflicting ballot, never replay or remap it."""
        self.direct_pending.update(dict.fromkeys(job.plan.replaces, job.key))
        for p in list(self.active.values()):
            if not p.monitor or not p.inquiry:
                continue
            if p.key in superseded or (not p.key and not job.plan.replaces.isdisjoint(p.inquiry.changes)):
                # The ballot is invalidated, but the signal is still real. Keep
                # only the event and original expiry while awaiting a receipt.
                # Successful handoff clears it; a refusal needs a fresh ballot.
                q = p.inquiry
                fresh = (q.deadline > self.rt.clock() and q.invalid < q.commands.keys()
                         and all(self.changes.get(k) == revision for k, revision in q.changes.items()))
                if fresh and p.monitor.current:
                    p.monitor.dirty = True
                if fresh and (trigger := q.event.get("trigger")):
                    for uid in trigger["members"]:
                        p.monitor.pending_members.setdefault(
                            (trigger["kind"], uid), (trigger["tick"], p.inquiry.deadline))
            if p.key in superseded:
                # Unselected, never sent. Release the slot even on its last use.
                p.used -= 1
                self.rt.cancel({p.key}, "pending-preset")
            elif not p.key and not job.plan.replaces.isdisjoint(p.inquiry.changes):
                p.inquiry.invalid.update(p.inquiry.commands)
                p.monitor.handled = frozenset()

    def _drop(self, p, status, **fields):
        if self.active.get(p.name) is p:
            self._withdraw([p.name], status, **fields)

    def _withdraw(self, names, status, **fields):
        removed = [self.active.pop(name) for name in names if name in self.active]
        # Cancel the native in-flight slot before any synchronous close
        # or withdrawal journal write, regardless of grant ordering.
        if keys := {p.key for p in removed if p.key}:
            self.rt.cancel(keys, status)
        for p in removed:
            notice = p.link is not None and status not in {"revoked", "replaced", "viewer-input", "match-end"}
            self._log(p, status, **{"notice": notice, **fields})

    def revoke_all(self, reason):
        self._withdraw(list(self.active), reason)

    def _supersede_sequences(self, job, *, except_permit=None):
        if job.plan.replaces:
            names = [p.name for p in self.active.values()
                     if p.link and p is not except_permit and not p.link.remaining.isdisjoint(job.plan.replaces)]
            self._withdraw(names, "plan-interrupted", by=job.key)

    def direct(self, job):
        # A decision being computed may not overwrite a newer command,
        # even if that command has not reached the engine yet.
        for claim in job.plan.replaces:
            self.changes[claim] = job.registered
        self._supersede_sequences(job)
        claims = dict.fromkeys(job.plan.replaces, job.key)
        for p in self.active.values():
            self._supersede_members(p, claims)
        if keys := {
            p.key
            for p in self.active.values()
            if p.key and not self.rt.by_id[p.key].plan.replaces.isdisjoint(job.plan.replaces)
        }:
            self.rt.cancel(keys, "direct-order")
        self._retire_intakes(claims)

    def _condition(self, p, sample):
        rule = p.spec["when"]
        if "phases" in p.spec and (not p.phase or not p.phase["actions"]):
            return False
        return "test" not in rule or game_conditions.matches(rule["test"], self.rt.driver.facts(sample))

    def _stage_check(self, p, sample):
        reason = game_playbook.guard(p, self.rt, sample, self.adapter)
        for (n, status), details in p.link.changes.items():
            self._log(p, status, option=n + 1, notice=True, **details)
        p.link.changes.clear()
        if reason:
            self._drop(p, reason)
        return not reason

    def _progress(self, p, sample):
        """Only a fresh sampler observation can advance a plan. Never receipt alone."""
        link = p.link
        if not self._stage_check(p, sample):
            return None
        if sample.tick < link.checked:
            return None
        if not link.receipt:
            return p
        result = link.inspect(p, self.rt, sample)
        if not result:
            return None
        if result != "observed":
            self._drop(p, result, key=link.receipt, expect=p.spec["expect"])
            return None
        self._log(p, "stage-observed", key=link.receipt, expect=p.spec["expect"])
        if not (child := link.following):
            self._drop(p, "plan-complete", key=link.receipt)
            return None
        self.active[p.name] = child
        child.cursor = len(self.rt.events)
        child.admitted = sample.tick
        child.link.checked = link.checked
        if not self._stage_check(child, sample):
            return None
        self._log(child, "stage-ready", previousKey=link.receipt, scope=child.spec)
        return child

    def _phase(self, p, sample, *, writer=False):
        if "phases" not in p.spec:
            return
        late = sample.tick < p.phase_frame
        if late and (not p.inquiry or sample.tick < p.inquiry.sample.tick):
            return
        current = game_task_rules.current_phase(p.spec, self.rt.driver, sample)
        p.phase_frame = max(p.phase_frame, sample.tick)
        if current is p.phase:
            return
        # Even A -> B -> A needs a new decision. Never carry an old member
        # event, covered contact, in-flight vote or queued order across an edge.
        # A native snapshot can veto a ballot, not activate a new branch.
        if not late:
            p.phase = None if writer else current
        if p.inquiry:
            p.inquiry.invalid.update(p.inquiry.commands)
        p.monitor.restrict({})
        p.monitor.handled = frozenset()
        if not writer and not late:
            self._log(p, "phase", activePhase=current["name"] if current else None, atFrame=sample.tick)

    def _binding(self, p, binding):
        return self.adapter.phase_scope(binding, p.phase) if p.phase else binding

    def _narrow(self, p, sample):
        """Observations can only remove bindings and in-flight choices; never restore."""
        if not p.link:
            for n, status, details in game_playbook.narrow_mission(p, sample, self.adapter):
                self._log(p, status, option=n + 1, notice=True, **details)
        lost = [n for n, b in enumerate(p.bindings)
                if n not in p.dropped and not self.adapter.owned(b, sample)]
        p.dropped.update(lost)
        q = p.inquiry
        if q:
            self._limits(q, sample)
            level = self._condition(p, sample)
            for letter in q.commands:
                if not level or not self._eligible(q, letter, sample):
                    q.invalid.add(letter)
                    if (level and p.monitor and (changed := getattr(self.adapter, "point_changed", None))):
                        n, command, _ = q.commands[letter]
                        if changed(p.bindings[n], command):
                            q.displaced.add(letter)
        if p.key:
            job = self.rt.by_id[p.key]
            if reason := job.clearance():
                self.rt.cancel({p.key}, reason)
        for n in lost:
            self._log(p, "scope-lost", option=n + 1, notice=True)
        if len(p.dropped) == len(p.bindings):
            self._drop(p, "lost-control")

    def _remember_breaks(self, previous, current):
        if previous is None or current.world.get("terminal"):
            return
        if observer := getattr(self.adapter, "interrupted_handles", None):
            for uid in observer(previous, current):
                self.interrupted_at[uid] = max(self.interrupted_at.get(uid, -1), current.tick)

    def _refresh_displaced(self, q):
        """An obsolete *unsent* destination can open a fresh choice, not another write."""
        if (q and q.displaced and not q.consult and q.permit.monitor
                and self.active.get(q.permit.name) is q.permit
                and (q.requested in q.displaced or
                     (q.requested is None and len(q.invalid) == len(q.commands)))):
            q.permit.monitor.dirty = bool(q.permit.monitor.current)
            return True
        return False

    def _opportunities(self, p, sample):
        result = {}
        for i, binding in enumerate(p.bindings):
            if i not in p.dropped:
                result.update(self.adapter.opportunities(self._binding(p, binding), sample))
        return result

    def _event_members(self, p, sample):
        # A member signal is independent of the target list. An adapter can
        # only nominate live members of an explicit binding, never more actors.
        eligible = getattr(self.adapter, "event_members", None)
        handles = getattr(self.adapter, "member_handles", None)
        if not p.monitor.reconsider or not eligible or not handles:
            return set()
        return {uid for i, b in enumerate(p.bindings) if i not in p.dropped
                for uid in eligible(self._binding(p, b), sample) if uid in handles(b)}

    def preflight(self, job, previous, current):
        """A writer-only snapshot can invalidate any older permit, never trigger a new task."""
        if current.world.get("terminal"):
            self.revoke_all("match-end")
            return "match-end"
        backwards = self.checked and current.tick < self.checked.tick
        if self.checked and previous.tick < self.checked.tick <= current.tick:
            previous = self.checked
        if self.checked is None or self.checked.tick <= current.tick:
            self.checked = current
        self._remember_breaks(previous, current)
        if self.registry:
            self._arrivals(current, writer=True)
        for p in list(self.active.values()):
            if p.admitted > current.tick:
                continue
            try:
                if p.link and (reason := game_playbook.guard(p, self.rt, current, self.adapter)):
                    self._drop(p, reason, checkedFrame=current.tick)
                    continue
                if "until" in p.spec:
                    events = self.rt.driver.preflight_events(previous, current) if "event" in p.spec["until"] else ()
                    if game_task_rules.ended(p.spec, self.rt.driver, current, events):
                        self._drop(p, "until", checkedFrame=current.tick)
                        continue
                if p.link and p.link.receipt:
                    continue
                if p.link and current.tick < p.link.checked:
                    continue
                self._phase(p, current, writer=True)
                self._narrow(p, current)
                if p.monitor and self.active.get(p.name) is p:
                    possible = self._opportunities(p, current) if self._condition(p, current) else {}
                    independent = (self._event_members(p, current)
                                   if p.monitor.pending_members and self._condition(p, current) else ())
                    p.monitor.restrict(possible, independent)
            except (ValueError, KeyError, AttributeError, IndexError, TypeError, OverflowError):
                self._drop(p, "unverified-task-end", checkedFrame=current.tick)
        if job.clearance:
            return job.withdrawn or ("older native frame" if backwards else self.recheck_end(job, previous, current))

    def recheck_end(self, job, previous, current):
        """Use public observations only. Called under the writer lock, including before journal I/O."""
        source = self.keys.get(job.key)
        if not source:
            return "unknown capability"
        p = self.active.get(source["id"])
        if not p or p.key != job.key:
            return "no-longer-authorized"
        if p.inquiry and (p.via == "qwen-mission" or p.link):
            original = p.inquiry.commands[source["choice"]][1]
            if any(job.request.get(k) != original.get(k) for k in ("method", "params", "boundMembers", "locateNew")):
                return "changed local command"
            if (original.get("locateNew") and p.inquiry.sighted is None
                    and self.adapter.valid(dict(original, locateNew=False), current)):
                # The camera privilege is spent. A stale, still-hidden sampler
                # frame cannot overrule the newer native view. Later loss can.
                p.inquiry.sighted = current.tick
        try:
            # Runtime.publish must signal an active helper before any log I/O.
            if p.link and (reason := game_playbook.guard(p, self.rt, current, self.adapter)):
                return reason
            # Observe the transition later, even if the new branch also permits this verb.
            if "phases" in p.spec and (current.tick < p.phase_frame or not p.phase or
                    game_task_rules.current_phase(p.spec, self.rt.driver, current) is not p.phase):
                return "task phase changed"
            events = self.rt.driver.preflight_events(previous, current) if "event" in p.spec.get("until", {}) else ()
            if not game_task_rules.ended(p.spec, self.rt.driver, current, events):
                if (p.via == "qwen-mission" or p.link) and not self._eligible(p.inquiry, source["choice"], current):
                    return "task scope changed"
                if p.via == "qwen-mission":
                    return self._limits(p.inquiry, current, source["choice"])
                return None
            reason = "until"
        except (ValueError, KeyError, AttributeError, IndexError, TypeError, OverflowError):
            reason = "unverified-task-end"
        self._drop(p, reason, checkedFrame=current.tick)
        return reason

    def observe(self, sample, events):
        """Called only on a new sample. No network, observation or game call here."""
        before, self.previous = self.previous, sample
        self._remember_breaks(before, sample)
        terminal_events = events
        if self.checked and self.checked.tick <= sample.tick:
            if before and before.tick < self.checked.tick and hasattr(self.rt.driver, "preflight_events"):
                terminal_events = [*events, *self.rt.driver.preflight_events(self.checked, sample)]
            self.checked = None
        # Resolve once before first-sighting intake. Ownership never depends on
        # the previous snapshot's branch or on a writer-only positive reading.
        for p in list(self.active.values()):
            if "phases" in p.spec:
                try:
                    self._phase(p, sample)
                except (ValueError, KeyError, AttributeError, IndexError, TypeError, OverflowError, RuntimeError):
                    self._drop(p, "unverified-phase")
        if self.registry:
            self._arrivals(sample, terminal_events)
        for p in list(self.active.values()):
            try:
                if self.active.get(p.name) is not p:
                    continue
                signals = events
                if self.rt.clock() >= p.deadline:
                    self._drop(p, "expired")
                    continue
                if game_task_rules.ended(p.spec, self.rt.driver, sample, terminal_events):
                    self._drop(p, "until")
                    continue
                if p.link:
                    prior = p
                    if not (active := self._progress(p, sample)):
                        continue
                    p = active
                    if p is not prior:
                        # Never reuse the previous stage's event as a new trigger.
                        signals = ()
                self._narrow(p, sample)
                if self.active.get(p.name) is not p:
                    continue
                if p.monitor and (progress := getattr(self.adapter, "progress_scope", None)):
                    for n, binding in enumerate(p.bindings):
                        if n in p.dropped or not (visit := progress(binding, sample, self.rt.last_change)):
                            continue
                        if visit.get("interrupted"):
                            self._drop(p, "itinerary-interrupted", notice=True, **visit)
                            break
                        self._log(p, "visited", **visit)
                        if not visit["remaining"]:
                            self._drop(p, "itinerary-end", notice=True)
                            break
                    if self.active.get(p.name) is not p:
                        continue
                if sample.tick < p.phase_frame:
                    continue
                level = self._condition(p, sample)
                rising, p.level = level and not p.level, level
                rule = p.spec["when"]
                if p.monitor:
                    eligible = self._opportunities(p, sample) if level else {}
                    signal = p.monitor.pending_members or any(e["kind"] in p.monitor.reconsider for e in signals)
                    independent = self._event_members(p, sample) if level and signal else ()
                    match = p.monitor.advance(eligible, sample, p.busy or self._reserved(p),
                                              signals if level else (), independent=independent, lifetime=self.ttl,
                                              affected_only=p.spec["scope"].get("eventMembers") == "affected")
                    matches = [match] if match else []
                elif "event" in rule:
                    # The actor chose raw events, not a debounced notification.
                    matches = list(_events(signals, rule))
                else:
                    matches = [{"kind": "test", "tick": sample.tick}] if rising else []
                if not matches or not level or p.busy or not p.available or self.active.get(p.name) is not p:
                    continue
                if p.link and (reason := game_playbook.guard(p, self.rt, sample, self.adapter, offering=True)):
                    self._drop(p, reason)
                    continue
                self._offer(p, sample, matches[0], before)
                if p.link and not p.busy:
                    self._drop(p, "plan-no-order")
            except game_task_rules.AmbiguousScope as exc:
                self._log(p, "ambiguous", notice=True, reason=str(exc)[:140])
                if p.link:
                    self._drop(p, "plan-no-order")
            except (KeyError, TypeError, ValueError, AttributeError, IndexError, OverflowError) as exc:
                self._drop(p, "scope-error", detail=str(exc)[:140], notice=True)
        # A one-frame expiry cannot be replayed. All permissions take precedence
        # over optional observations of earlier receipts.
        self.checks.observe(self, sample)
        self.cooperation.follow(self, sample)

    def _eligible(self, q, letter, sample):
        n, command, _ = q.commands[letter]
        p = q.permit
        if q.sighted is not None and sample.tick >= q.sighted:
            command = dict(command, locateNew=False)
        return (letter not in q.invalid and n not in p.dropped and self.adapter.valid(command, sample)
                and (p.via != "qwen-mission" or (
                    self._condition(p, sample)
                    and (not p.phase or (q.event.get("phase") == p.phase["name"]
                                         and command["params"].get("action") in p.phase["actions"]))
                    and self.adapter.within_scope(self._binding(p, p.bindings[n]), command, q.event, sample)
                )))

    def _same_menu(self, q, sample):
        """Compare bindings and complete commands, not just the chosen target or a count."""
        if sample is q.sample:
            return True
        p = q.permit
        expected = [(i, cmd) for i, cmd, _ in q.commands.values()]
        try:
            if q.opportunities is not None and q.opportunities != self._opportunities(p, sample):
                return False
            for n, binding in enumerate(p.bindings):
                if n in p.dropped:
                    continue
                for cmd in self.adapter.expand_scope(deepcopy(self._binding(p, binding)), q.event, sample, q.before):
                    expected.remove((n, cmd))
            return not expected
        except (AttributeError, KeyError, TypeError, IndexError, ValueError, RuntimeError, OverflowError):
            return False

    def _limits(self, q, sample, letter=None):
        """Apply only actor-defined restrictions, sticky for the life of this one ballot."""
        policy = q.permit.spec.get("autonomy")
        if not policy:
            return None
        if not q.consult:
            if len(q.commands) > policy.get("maxChoices", len(q.commands)):
                q.consult = "choice-limit"
            elif "maxChoices" in policy and not self._same_menu(q, sample):
                q.consult = "changed-options"
            else:
                q.consult = game_task_rules.execution_limit(policy, self.rt.driver, sample)
        if q.consult and q.permit.monitor:
            q.permit.monitor.handled = frozenset()
        if not q.consult and letter and "actions" in policy:
            if q.commands[letter][1]["params"].get("action") not in policy["actions"]:
                return "consult-action"
        return q.consult

    def _offer(self, p, sample, event, before=None):
        if p.phase:
            event = dict(event, phase=p.phase["name"])
        if "subject" in p.spec["when"]:
            event = dict(event, ids=[str(p.spec["when"]["subject"])])
        candidates = {}
        changes = {}
        for n, b in enumerate(p.bindings):
            if n in p.dropped:
                continue
            scoped = p.via == "qwen-mission"
            b = self._binding(p, b)
            if scoped:
                options = self.adapter.expand_scope(b, event, sample, before)
            elif p.link and p.spec.get("locate"):
                options = self.adapter.expand_located(b, event, sample)
            else:
                options = self.adapter.expand(b, event, sample)
            for command in options:
                if p.phase and command["params"].get("action") not in p.phase["actions"]:
                    raise ValueError("outside current phase")
                if len(candidates) >= len(LETTERS):
                    self._log(p, "ambiguous", notice=True, reason="too many current options")
                    return
                if self.board.roles.owner(command) != p.owner:
                    raise ValueError("invalid action owner")
                if scoped and not self.adapter.within_scope(b, command, event, sample):
                    raise ValueError("outside task scope")
                plan = game_dispatch.describe(self.rt.driver, command, sample)
                if not plan.replaces or plan.pieces:
                    raise ValueError("local option must be a scoped atomic action")
                if p.link and not plan.replaces.issubset(self.adapter.plan_claims(b)):
                    raise ValueError("outside plan membership")
                if p.monitor and not event.get("trigger") and not plan.replaces.isdisjoint(p.monitor.superseded):
                    continue
                candidates[LETTERS[len(candidates)]] = (n, command, plan.replaces)
                changes.update({key: self.changes.get(key) for key in plan.replaces})
        if not candidates:
            self._log(p, "unavailable", event=event, notice=True)
            return
        self.serial += 1
        if (intake := self._intake(p)) and not intake.continuing:
            (intake.reserved,) = {uid for group in p.monitor.current.values() for uid in group}
        p.busy = True
        q = Inquiry(
            p,
            sample,
            event,
            len(self.rt.events),
            candidates,
            changes,
            min(p.deadline, sample.clock + self.ttl,
                p.monitor.trigger_deadline if p.monitor and event.get("trigger") else float("inf")),
            self.serial,
            before=before,
            scope=self._display_spec(p)["scope"] if p.via == "qwen-mission" else None,
        )
        p.inquiry = q
        if p.phase:
            q.scope["actions"] = list(p.phase["actions"])
        if "maxChoices" in p.spec.get("autonomy", {}) and p.monitor:
            q.opportunities = deepcopy(p.monitor.current)
        self._limits(q, sample)
        if p.monitor:
            allowed = p.spec.get("autonomy", {}).get("actions")
            all_allowed = allowed is None or all(cmd["params"].get("action") in allowed
                                                  for _, cmd, _ in q.commands.values())
            p.monitor.handled = (frozenset(self.adapter.covered(q))
                                 if not q.consult and all_allowed and hasattr(self.adapter, "covered") else frozenset())
        self._log(p, "offered", question=q.serial, event=event)
        if p.via == "direct-task":
            try:
                if len(candidates) != 1:
                    self._log(p, "ambiguous", notice=True, reason="no unique target", question=q.serial)
                    return
                # Queue under the same lock. Only the native writer can send.
                self._settle(q, "A", None, 0)
            finally:
                if not p.key and p.inquiry is q:
                    p.busy = False
                    p.inquiry = None
            return
        self.pending.append(q)
        self.rt.cv.notify_all()

    def _last_orders(self, inquiry):
        """Supply receipt facts as of this observation, not a guess about current intent."""
        describe = getattr(self.adapter, "brief_order", None)
        rows = {}
        if not describe:
            return []
        for claim in sorted(inquiry.changes):
            job = self.rt.last_change.get(claim)
            if (not job or job.completed_cursor > inquiry.cursor
                    or job.completed_tick > inquiry.sample.tick or job.origin.session != inquiry.sample.session
                    or job.receipt.get("status") not in ("submitted", "confirmed")):
                continue
            detail = describe(claim, job)
            if detail:
                actor, order = detail
                source = self.keys.get(job.key, {})
                if source.get("via") == "direct-task":
                    order = dict(order, source=source["via"], intent=source["intent"])
                rows.setdefault(job.key, {"actors":[],"order":order})["actors"].append(actor)
        return list(rows.values())[-6:]

    def _stale(self, q):
        p, rt = q.permit, self.rt
        if self.stopping or rt.end.is_set() or q.sample.session != rt.latest.session:
            return "session-ended"
        if self.active.get(p.name) is not p or q.cursor < rt.priority_after:
            return "no-longer-authorized"
        now = rt.clock()
        if now >= q.deadline or now - rt.latest.clock > 1.6:
            return "expired"
        if len(q.invalid) == len(q.commands) or not self._condition(p, rt.latest):
            return "condition-changed"
        return None

    def _may_yield(self, q, job, claims):
        """Only a compiled, unstarted tail of this owner's existing movement."""
        if not q.permit.spec.get("interruptRoute"):
            return False
        req = job.request
        if (job is self.rt.active or job.selected or job.viewer is not None or job.clearance
                or job.withdrawn or job.plan.pieces or job.plan.claims != job.plan.replaces
                or not job.plan.replaces.issubset(claims)
                or not req.get("afterArrival") or req.get("routeTail") is not True or req.get("react")
                or job.missing_parent):
            return False
        parent = self.rt.by_id.get(req.get("after"))
        step, _, _ = job.key.partition(".")
        return bool(
            parent and parent.plan.replaces == job.plan.replaces and parent.key.partition(".")[0] == step
            and step.isdecimal() and self.board.owner_of(int(step)) == q.permit.owner
        )

    def _check(self, q, letter, yielding=None, superseded=None):
        claims = q.commands[letter][2]
        if reason := self._stale(q):
            return reason
        if q.permit.link and q.permit.link.interrupted(self.rt, q.permit.cursor):
            return "plan-interrupted"
        if not self._eligible(q, letter, self.rt.latest):
            return "invalid-scope"
        if yielding is None and (reason := self._limits(q, self.rt.latest, letter)):
            return reason
        if any(self.changes.get(k) != q.changes[k] for k in claims):
            return "direct-order"
        for job in [*self.rt.pending, self.rt.active]:
            if job is None or job.key == q.permit.key or claims.isdisjoint(job.plan.replaces):
                continue
            if (job is not self.rt.active and not job.selected and job.viewer is None
                    and (job.withdrawn or (job.request.get("react") and self.rt.expired(job, self.rt.clock())))):
                # The writer must still close the superseded job for the record.
                continue
            if (superseded is not None and q.permit.via == "direct-task" and job is not self.rt.active
                    and not job.selected and job.viewer is None and not job.yield_to and job.clearance
                    and (prior := self.active.get(self.keys.get(job.key, {}).get("id")))
                    and prior.key == job.key and prior.owner == q.permit.owner and prior.monitor):
                superseded.add(job.key)
                continue
            if not self._may_yield(q, job, claims):
                return "conflicting-order"
            if yielding is not None:
                yielding.append(job.key)
        if any((prev := self.rt.last_change.get(k)) and prev.completed_cursor > q.cursor for k in claims):
            return "newer-action"
        return None

    def _settle(self, q, selected, packet, ms):
        p, rt = q.permit, self.rt
        q.requested = str(selected)
        extra = dict(question=q.serial, choice=selected, packet=packet, elapsedMs=ms,
                     session=q.sample.session, sourceFrame=q.sample.tick)
        if hasattr(selected, "audit"):
            extra["ballot"] = selected.audit
            selected = str(selected)
        # A handback only takes rights away. It survives a changed battlefield
        # or a late ballot, but cannot affect a replacement with the same ID.
        split = extra.get("ballot", {}).get("agreement") is False and p.via == "qwen-mission"
        if selected == "Y" and not split and p.monitor and self.active.get(p.name) is p and p.inquiry is q:
            self._log(p, "returned", notice=True, **extra)
            self._drop(p, "handed-back")
            return
        if reason := self._stale(q):
            self._log(p, "ignored", reason=reason, **extra)
            return
        if split:
            if p.monitor:
                p.monitor.handled = frozenset()
            self._log(p, "consult", reason="no-agreement", notice=True, **extra)
            return
        if selected in ("X", "Y"):
            self._log(p, "pass" if selected == "X" else "returned", notice=selected == "Y", **extra)
            return
        if selected not in q.commands or not p.available:
            raise ValueError("unknown or exhausted option")
        entry = q.commands[selected]
        yielding, superseded = [], set()
        if reason := self._check(q, selected, yielding, superseded):
            self._log(p, "ignored", reason=reason, notice=True, **extra)
            return
        n, request, _ = entry
        if reason := self._limits(q, rt.latest, selected):
            if p.monitor:
                p.monitor.handled = frozenset()
            self._log(p, "consult", reason=reason, notice=True,
                      suggestion=deepcopy(request["params"]), **extra)
            return
        source = dict(id=p.name, via=p.via, grantStep=p.step, question=q.serial, option=n + 1, trigger=q.event.get("index"))
        if p.link:
            source["stage"] = p.link.name
            source["choice"] = selected
        if p.via == "qwen-mission":
            source["choice"] = selected
            if "phase" in q.event:
                source["phase"] = q.event["phase"]
        elif p.via == "direct-task":
            source["intent"] = p.spec["intent"]
        if p.lesson_source:
            source.update(lessonSource=p.lesson_source, trialOf=p.spec["trialOf"], role=p.owner,
                          probe={k:deepcopy(p.spec[k]) for k in ("expect","checkMs")})
        if yielding:
            source["yielding"] = yielding
        if extra.get("ballot", {}).get("recalls"):
            source["recalledLessonIds"] = [r["id"] for r in extra["ballot"]["recalls"]]
        command = dict(deepcopy(request), delegated=source, expiresMs=max(0, (q.deadline - rt.clock()) * 1000))
        if "test" in p.spec["when"]:
            command["when"] = {"test": p.spec["when"]["test"]}
        step = self.board.allocate(p.owner, q.sample, phase="local")
        key = f"{step}.1"
        self._log(p, "selected", key=key, **extra)
        rt.enqueue(
            key,
            command,
            q.sample,
            observed_cursor=q.cursor,
            clearance=lambda: self._check(q, selected),
            deadline=q.deadline,
        )
        p.key = key
        self.keys[key] = source
        self._supersede_sequences(rt.by_id[key], except_permit=p)
        if p.via == "direct-task":
            self._reserve(rt.by_id[key], superseded)
        for prior in yielding:
            rt.by_id[prior].yield_to = key
        p.used += 1
        for claim in entry[2]:
            # Other concurrent local requests cannot undo this one.
            self.changes[claim] = q.changes[claim] = rt.by_id[key].registered
        self._log(p, "queued", key=key, question=q.serial, choice=selected)

    def closed(self, job):
        source = self.keys[job.key]
        if source["via"] == "direct-task":
            for claim in job.plan.replaces:
                if self.direct_pending.get(claim) == job.key:
                    del self.direct_pending[claim]
            if job.receipt["status"] in ("submitted", "confirmed"):
                claims = dict.fromkeys(job.plan.replaces, job.key)
                self.direct_receipts.update(dict.fromkeys(claims, (job.completed_cursor, job.key)))
                for grant in list(self.active.values()):
                    self._handoff(grant, claims)
        # Keep every waypoint until the writer actually gets a receipt. On
        # rejection, withdrawal or expiry a still-valid route can proceed.
        for key in source.get("yielding", ()):
            prior = self.rt.by_id[key]
            if prior.yield_to == job.key:
                prior.yield_to = None
                if not prior.finished.is_set() and job.receipt["status"] in ("submitted", "confirmed"):
                    prior.withdrawn = "route superseded by " + job.key
        p = self.active.get(source["id"])
        if p and p.key == job.key:
            if (p.monitor and job.receipt.get("status") in ("submitted", "confirmed")
                    and (ack := getattr(self.adapter, "submitted_scope", None))):
                ack(p.bindings[source["option"]-1], job)
            # Reserve one use at enqueue. Only a definitely unsent command stopped
            # by this grant's own limits can return its reservation to the same grant.
            q = p.inquiry
            if p.link:
                if job.receipt.get("status") in ("submitted", "confirmed") and not job.withdrawn:
                    p.link.issued(p, job, self.rt)
            elif (job.receipt.get("status") == "not-sent"
                    and job.withdrawn not in ("pending-preset", "direct-order", "explicit-takeover")
                    and self._refresh_displaced(q)):
                p.used -= 1
                self._log(p, "point-changed", key=job.key, question=q.serial)
            elif (q and q.consult and job.receipt.get("status") == "not-sent"
                    and job.receipt.get("reason") == q.consult and not self._stale(q)
                    and self._eligible(q, source["choice"], self.rt.latest)
                    and q.permit is p and q.serial == source["question"]
                    and job.withdrawn in (None, "", q.consult)):
                p.used -= 1
                self._log(p, "consult", reason=q.consult, notice=True, key=job.key, question=q.serial,
                          choice=source["choice"], sourceFrame=q.sample.tick,
                          suggestion=deepcopy(q.commands[source["choice"]][1]["params"]))
            else:
                self.checks.arm(self, p, job, source)
            if p.monitor and job.receipt.get("status") not in {"submitted","confirmed"}:
                p.monitor.handled = frozenset()
            p.key = None
            p.busy = False
            p.inquiry = None
            self._release_arrival(p, q, job.receipt.get("status", "unknown"))
            if p.link:
                if p.link.receipt:
                    self._log(p, "stage-verifying", key=job.key, expect=p.spec["expect"])
                else:
                    self._drop(p, "plan-stopped", key=job.key, reason=job.withdrawn or job.receipt.get("status"))
            elif not p.available:
                self._drop(p, "exhausted")
        row = dict(source, at=time(), frame=self.rt.latest.tick, key=job.key,
                   fromSampleMs=(None if job.acknowledged is None
                                 else round((job.acknowledged-job.origin.clock)*1000, 2)),
                   status="receipt", receipt=job.receipt)
        self.board.log("local-control", row)
        self.cooperation.receipt(self, job, row)

    def resolve(self, q):
        rt, p = self.rt, q.permit
        start = rt.clock()
        packet = None
        try:
            with rt.cv:
                if reason := self._stale(q):
                    self._log(p, "ignored", reason=reason, question=q.serial)
                    return
                # Skip inference only for complete coverage from an eligible
                # reaction or a more recent successful intervention. Never
                # remove an alternative or change its meaning mid-ballot.
                now = rt.clock()
                fixed = [j for j in (*rt.pending, rt.active)
                         if j and j.request.get("react") and j.ready_at is not None
                         and not j.request.get("after") and not rt.interruption(j)
                         and not rt._stale_after_reaction(j)
                         and not rt.expired(j, now)]
                prior = {x.key: x for k in q.changes if (x := rt.last_reaction.get(k))}
                fixed.extend(j for j in prior.values() if j.completed_cursor > q.cursor)
                if fixed and all(any(not j.plan.replaces.isdisjoint(claims) for j in fixed)
                                 for _, _, claims in q.commands.values()):
                    self._log(p, "covered", question=q.serial,
                              reason="reserved-by-controller",
                              by=[j.key for j in fixed if j.plan.replaces.intersection(q.changes)])
                    return
                previous = self._last_orders(q) if p.via == "qwen-mission" else []
                scope = q.scope
            packet = dict(
                intent=p.spec.get("intent", ""),
                event={k: q.event[k] for k in ("kind", "ids", "tick", "trigger", "phase") if k in q.event},
                options={k: deepcopy(cmd["params"]) for k, (_, cmd, _) in q.commands.items()},
            )
            if "phase" in q.event:
                phase = next(x for x in p.spec["phases"] if x["name"] == q.event["phase"])
                if detail := phase.get("intent", "").strip():
                    packet["intent"] += " / " + detail
            packet["observation"] = self.adapter.project(q.sample, packet)
            if previous:
                packet["lastOrders"] = previous
            if p.via == "qwen-mission":
                packet["scope"] = scope
            if q.before and hasattr(self.adapter, "change"):
                delta = self.adapter.change(q.before, q.sample, packet)
                if delta:
                    packet["change"] = delta
            if p.spec.get("expect"):
                packet["expect"] = deepcopy(p.spec["expect"])
            if "test" in p.spec["when"]:
                packet["event"]["test"] = deepcopy(p.spec["when"]["test"])
            selected = self.choose(deepcopy(packet))
            if not isinstance(selected, str) or (selected not in ("X", "Y") and selected not in q.commands):
                raise ValueError("unknown local option")
        except Exception as exc:  # No retry or new command on unavailable or malformed local inference.
            with rt.cv:
                self._log(
                    p,
                    "failed",
                    question=q.serial,
                    packet=packet,
                    session=q.sample.session, sourceFrame=q.sample.tick,
                    reason=type(exc).__name__,
                    notice=self.active.get(p.name) is p,
                )
        else:
            with rt.cv:
                try:
                    self._settle(q, selected, packet, round((rt.clock() - start) * 1000, 2))
                except Exception as exc:
                    # A registration failure can happen *after* enqueue. Close admission
                    # under the writer lock; never describe it as a request for a retry.
                    rt.finish(error="local command registration failed: " + type(exc).__name__)
        finally:
            with rt.cv:
                if not p.key and p.inquiry is q:
                    p.busy = False
                    p.inquiry = None
                    self._refresh_displaced(q)
                    self._release_arrival(p, q, "no-order")
                    if p.link:
                        self._drop(p, "plan-no-order", question=q.serial)

    def _run(self):
        while True:
            with self.rt.cv:
                self.rt.cv.wait_for(lambda: self.pending or self.stopping or self.rt.end.is_set())
                if self.stopping or self.rt.end.is_set():
                    return
                q = self.pending.popleft()
            self.resolve(q)

"""Game-independent, two-clock runtime. Only an actor can supply work."""

from __future__ import annotations

import json
import os
import uuid
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import count
from threading import Condition, Event, Thread
from typing import Callable
from time import monotonic, time

import game_conditions
import game_dispatch
from game_progress import Progress, Travel


@contextmanager
def exclusive_output(folder):
    folder.mkdir(exist_ok=True, parents=True)
    with (folder / ".controller.lock").open("a+b") as lock:
        try:
            lock.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise RuntimeError("Output already has an active recorder/controller") from e
        yield


def check_journal(stream):
    unresolved = set()
    for record in stream:
        k = record["key"]
        if record["status"] == "checking" or record.get("receipt", {}).get("status") == "unknown":
            unresolved.add(k)
        if record["status"] == "closed" and record["receipt"]["status"] != "unknown":
            unresolved.discard(k)
    if unresolved:
        raise RuntimeError(f"Inspect original receipts before resuming: {sorted(unresolved)}")


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def atomic(path, value):
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(compact(value), encoding="utf8")
    for i in range(8):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == 7:
                raise
            Event().wait(0.02)


def patch(old, new):
    """Sparse reversible JSON delta; an absent key differs from a null value."""
    if not isinstance(old, dict) or not isinstance(new, dict):
        return [new]
    changed = {k: patch(old.get(k), v) for k, v in new.items() if k not in old or old[k] != v}
    delta = [changed, [k for k in old if k not in new]]
    return min((delta, [new]), key=lambda v: len(compact(v)))


def restore(old, delta):
    if len(delta) == 1:
        return delta[0]
    out = {k: v for k, v in old.items() if k not in delta[1]}
    out.update({k: restore(old.get(k), v) for k, v in delta[0].items()})
    return out


@dataclass(frozen=True)
class Sample:
    session: str
    tick: int
    world: dict
    at: float = field(default_factory=time)
    clock: float = field(default_factory=monotonic)


@dataclass
class Work:
    key: str
    origin: Sample
    request: dict
    queued: float
    cursor: int
    finished: Event = field(default_factory=Event)
    receipt: dict | None = None
    completed_tick: int | None = None
    acknowledged: float | None = None
    missing_parent: bool = False
    progress_end: str | None = None
    movement_members: tuple = ()
    movement: Travel | None = None
    observed_cursor: int | None = None
    completed_cursor: int | None = None
    withdrawn: str | None = None
    viewer: dict | None = None
    trigger_event: int | None = None
    registered: int = 0
    selected: int = 0
    plan: game_dispatch.Plan = field(default_factory=game_dispatch.Plan)
    execution: game_dispatch.Execution = field(default_factory=game_dispatch.Execution)
    queued_at: float = field(default_factory=time)
    ready_at: float | None = None
    ready_tick: int | None = None
    release_follow: Callable[[], None] | None = None
    view_valid: Callable[[], bool] | None = None
    clearance: Callable[[], str | None] | None = None
    observation_guard: Callable[[Sample], str | None] | None = None
    yield_to: str | None = None

    def invalidated_by(self, sample):
        """A read can veto a pending click. It cannot create, rewrite or renew one."""
        if self.observation_guard:
            try:
                return self.observation_guard(sample)
            except Exception:
                return "interaction evidence unavailable"

    @property
    def last_known_tick(self):
        # A confirmed action may have observed a later native frame than
        # either the preflight or the sampler running in parallel.
        receipt = self.receipt or {}
        return max(v for v in (self.completed_tick, receipt.get("checkedFrame"), receipt.get("frame"), 0)
                   if type(v) is int)


class Runtime:
    """One reader and one serialized writer. Thinking and rendering block neither.

    Driver interface: observe() -> Sample, diff(old,new) -> event list,
    execute(request, origin, latest) -> receipt, ready(rule, sample) -> bool.
    No policy, timer-driven action or implicit retry is implemented here.
    """

    def __init__(self, driver, log, interval=0.3, clock=monotonic):
        self.driver, self.log, self.interval, self.clock = driver, log, interval, clock
        # Lifecycle hooks must be explicitly implemented by the adapter.
        # Proxies can fabricate arbitrary operation names via __getattr__.
        self.guard_for = (driver.observation_guard
                          if callable(getattr(type(driver), "observation_guard", None)) else None)
        self.cv, self.end = Condition(), Event()
        self.latest = self.result = self.fault = self.active = None
        self.events, self.pending = [], deque()
        self.by_id, self.threads = {}, []
        self.sequence = count(1)  # Serialize arming vs trigger even between identical snapshots.
        self.last_control = 0
        self.view_revision = 0
        self.samples = 0
        self.progress = Progress(driver)
        self.priority_after = 0
        self.viewer_messages = {}
        self.on_observed = None
        self.awaiting_observation = []
        self.served = set()
        self.last_reaction = {}
        self.branch_winners = {}
        self.last_change = {}
        self.delegation = None
        self.strategy_watch = None
        self.operations = None

    def priority_input(self, data):
        with self.cv:
            if self.end.is_set() or not self.latest or data["id"] in self.viewer_messages:
                return False
            if self.delegation:
                self.delegation.revoke_all("viewer-input")
            self.priority_after = self.emit("viewer-command", message=data, tick=self.latest.tick)["index"]
            self.viewer_messages[data["id"]] = (self.priority_after, data)
            self.cancel([j.key for j in self.pending] + ([self.active.key] if self.active else []),
                        "superseded by viewer input")
            return True

    def emit(self, kind, **data):
        with self.cv:
            obj = dict(index=len(self.events) + 1, kind=kind, at=time(), **data)
            self.log("events", obj)
            self.events.append(obj)
            if self.active and kind in (self.active.request.get("cancelOn") or []):
                self._withdraw_active("interrupted by " + kind)
            self.cv.notify_all()
            return obj

    def _check_pending(self, sample):
        # A different operation's native read may be the only observation
        # of a control break. Never revive that click if a later frame agrees.
        for job in self.pending:
            if job.observation_guard and not job.withdrawn and sample.tick >= job.origin.tick:
                job.withdrawn = job.invalidated_by(sample)

    def publish(self, sample):
        with self.cv:
            old = self.latest
            if self.end.is_set():
                return
            if old and old.session != sample.session:
                self.finish(error="different game session")
                return
            if old and sample.tick < old.tick:
                self.emit("late-observation", tick=sample.tick)
                return
            if old and old.world.get("viewport") != sample.world.get("viewport"):
                # A -> B -> A may happen entirely between two director ticks.
                self.view_revision += 1
            self.latest = sample
            # A native helper may already be between Python's final
            # preflight and send. Signal loss before any observer/disk I/O.
            if self.active and self.active.observation_guard and not self.active.withdrawn:
                if invalid := self.active.invalidated_by(sample):
                    self._withdraw_active(invalid)
            self._check_pending(sample)
            if self.active and self.active.clearance and not self.active.withdrawn:
                try:
                    invalid = "match-end" if sample.world.get("terminal") else self.active.clearance()
                    if self.delegation and not sample.world.get("terminal"):
                        invalid = self.delegation.recheck_end(self.active, old, sample) or invalid
                except Exception:
                    invalid = "eligibility unavailable"
                if invalid:
                    self._withdraw_active(invalid)
            self.samples += 1
            start = len(self.events)
            for signal in self.driver.diff(old, sample):
                self.emit(tick=sample.tick, **signal)
            if self.delegation and not sample.world.get("terminal"):
                self.delegation.observe(sample, self.events[start:])
            if self.operations:
                for signal in self.operations.observe(sample):
                    event = self.emit(tick=sample.tick, **signal)
                    if (event["kind"] in ("focus-met", "supply-review")
                            and getattr(self.strategy_watch, "on_focus", None)):
                        self.strategy_watch.on_focus(sample, event)
            self.progress.observe(sample, self.emit)
            if self.strategy_watch:
                self.strategy_watch.observe(sample)
            if sample.world.get("terminal"):
                self.finish(result=sample.world["terminal"])
            elif self.awaiting_observation:
                unresolved = []
                for job in self.awaiting_observation:
                    if sample.tick <= job.last_known_tick:
                        unresolved.append(job)
                        continue
                    self.on_observed(job, sample)
                self.awaiting_observation = unresolved
            # Timestamp the first eligible sample even while another native
            # operation is finishing. Selection and preflight still recheck it.
            for job in [*self.pending, self.active]:
                if job is None or job.withdrawn or not job.request.get("when"):
                    continue
                running = job.plan.pieces and job.selected
                if not running and (not job.request.get("react") or job.request.get("after")):
                    # Probe other eligible work only when an actual camera
                    # write is in flight. Dormant chains remain untouched.
                    if not (self.active and not self.active.withdrawn
                            and self.active.key.startswith("view/") and job.yield_to is None):
                        continue
                    if parent_key := job.request.get("after"):
                        parent = self.by_id.get(parent_key)
                        if (not parent or not parent.finished.is_set()
                                or parent.receipt.get("status") not in {"submitted", "confirmed", "observed"}
                                or job.request.get("afterArrival") and parent.progress_end != "arrived"):
                            continue
                try:
                    ready = self._note_ready(job, self._ready(job, self.clock()))
                    if ready:
                        self._yield_camera(job)
                    if ready or not running:
                        continue
                except (KeyError, TypeError, ValueError):
                    if not running:
                        continue  # The writer closes invalid work on its normal path.
                # The first false sample revokes the rest of one already
                # started quantity, even if it becomes true before we yield.
                if job is self.active:
                    self._withdraw_active("condition no longer holds")
                else:
                    job.withdrawn = "condition no longer holds"
            self.cv.notify_all()

    def _sample_loop(self):
        failures = 0
        while not self.end.is_set():
            t = self.clock()
            try:
                sample = self.driver.observe()
            except (TimeoutError, ConnectionError, OSError) as exc:
                failures += 1
                self.emit("read-error", message=str(exc)[:250], consecutive=failures)
                if failures >= 12:
                    raise
            else:
                # A failed journal write after observing an edge is not a retryable read.
                # Never keep issuing commands past a partially published revocation.
                if sample is not None:
                    with self.cv:
                        try:
                            self.publish(sample)
                        except Exception:
                            self.finish(error="failed to publish game observation")
                            raise
                failures = 0
            self.end.wait(max(0, self.interval - (self.clock() - t)))

    def check_current(self, origin, observed_cursor):
        if self.end.is_set() or not self.latest or self.latest.session != origin.session:
            raise ValueError("session no longer active")
        if observed_cursor is not None and observed_cursor < self.priority_after:
            raise ValueError("New viewer command arrived before submission")

    def enqueue(self, key, request, origin, priority=False, *, observed_cursor=None, viewer=None,
                clearance=None, deadline=None):
        with self.cv:
            if not isinstance(request, dict) or not isinstance(request.get("method"), str):
                raise TypeError("missing action method")
            if key in self.by_id:
                old = self.by_id[key]
                if old.request != request or old.origin.session != origin.session:
                    raise ValueError("conflicting action identity")
                return old
            self.check_current(origin, observed_cursor)
            rule = request.get("when") or {}
            game_conditions.validate_rule(rule, self.driver)
            game_conditions.check_write_events(request)
            if "branch" in request and (not isinstance(request["branch"], str) or not request["branch"].strip()
                                        or not request.get("react") or not key.rpartition(".")[0]):
                raise ValueError("invalid conditional branch")
            if "react" in request and (type(request["react"]) is not bool or (
                    request["react"] and not rule.keys() - {"afterMs"})):
                raise ValueError("react requires a condition")
            job = Work(key, origin, request, self.clock(), len(self.events))
            if deadline is not None:
                # Preserve the original monotonic cut-off across capability
                # logging, registration, preflight and native queue delays.
                left = max(0., (deadline-job.queued)*1000)
                job.request = request = dict(request, expiresMs=min(left, request.get("expiresMs",left)))
            job.registered = next(self.sequence)
            job.plan = game_dispatch.describe(self.driver, request, origin)
            job.clearance = clearance
            if self.guard_for:
                job.observation_guard = self.guard_for(request, origin)
                job.withdrawn = job.invalidated_by(self.latest)
            job.observed_cursor = observed_cursor
            job.viewer = viewer
            # An earlier, already identified job is the only valid parent.
            # Do not let a future insertion turn a missing dependency into
            # a cycle merely because the writer had not yet run.
            parent = request.get("after")
            job.missing_parent = bool(parent and parent not in self.by_id)
            if self.delegation and not clearance and not job.withdrawn:
                # A known stale answer cannot invalidate the next authorized
                # intervention while awaiting its own not-sent receipt.
                job.withdrawn = self._stale_after_reaction(job)
                if not job.withdrawn:
                    self.delegation.direct(job)
            # If a durable intent cannot be recorded, no writer can see this job.
            self.log(
                "dispatch",
                {"key": key, "at": time(), "origin": origin.tick, "status": "queued", "request": request,
                 **({"respondTo":viewer["id"]} if viewer else {}),
                 **({"objects": sorted(job.plan.claims)} if job.plan.claims else {}),
                 **({"pieces": len(job.plan.pieces)} if job.plan.pieces else {})},
            )
            self.by_id[key] = job
            if not self.pending and self.active is None:
                self.served.clear()
            (self.pending.appendleft if priority else self.pending.append)(job)
            self._yield_camera(job)
            self.cv.notify_all()
            return job

    def _complete(self, job, result):
        result = job.execution.close(result, job.plan)
        if job.execution.results:
            result["elapsed_ms"] = round((self.clock() - job.execution.started) * 1000, 2)
        job.receipt = result
        job.completed_tick = self.latest.tick
        self.log("dispatch", {"key": job.key, "at": time(), "status": "closed", "receipt": result})
        self.progress.submitted(job, self.latest)
        if job.release_follow and result.get("status") in {"submitted", "confirmed"}:
            job.release_follow()
        if not job.key.startswith("view/"):
            if (self.on_observed and not self.end.is_set()
                    and result.get("status") in {"submitted", "confirmed"}):
                self.awaiting_observation.append(job)
            self.emit("receipt", key=job.key, status=result.get("status"), tick=self.latest.tick)
        job.completed_cursor = len(self.events)
        if job.clearance:
            self.delegation.closed(job)
        # Partial batches can move some members. Do not let a stale branch
        # overwrite any possibly touched member; camera-only work is separate.
        partial_write = (result.get("status") == "partial" and
                         (result.get("operation") or {}).get("status") != "not-sent" and
                         any(r.get("state") == "submitted" for r in result.get("settled") or ()
                             if isinstance(r, dict)))
        if result.get("status") in {"confirmed", "submitted"} or partial_write:
            for target in job.plan.replaces:
                self.last_change[target] = job
                if job.request.get("react") or job.clearance:
                    self.last_reaction[target] = job
        job.finished.set()
        self.cv.notify_all()

    def _withdraw_active(self, reason):
        if self.active.withdrawn is None:
            self.active.withdrawn = reason
            stop = getattr(self.driver, "withdraw_current", None)
            if stop:
                stop()

    def _yield_camera(self, incoming):
        """Close the native pre-send race without rewriting submitted receipts."""
        if (self.active and self.active.key.startswith("view/") and not incoming.withdrawn
                and not incoming.key.startswith("view/")):
            self._withdraw_active("camera yielded to a new order")

    def cancel(self, keys, reason="actor-cancelled"):
        with self.cv:
            if self.active and self.active.key in keys:
                self._withdraw_active(reason)
            for job in list(self.pending):
                if job.key in keys:
                    self.pending.remove(job)
                    self._complete(job, {"status": "not-sent", "reason": reason})

    def _ready(self, job, now):
        rule = job.request.get("when") or {}
        if not rule:
            return True
        if "afterMs" in rule and 1000 * (now - job.queued) < rule["afterMs"]:
            return False
        start, newer_than = job.cursor, None
        if job.request.get("afterObservation") or job.request.get("afterArrival"):
            parent = self.by_id[job.request["after"]]
            newer_than = parent.last_known_tick
            if self.latest.tick <= newer_than:
                return False
            start = max(start, parent.completed_cursor)
        # The OCR event may have been published recently, but its source
        # image can predate the preceding command. Untimed evidence cannot
        # prove an after-observation dependency either.
        if rule.get("event") and job.trigger_event is None:
            job.trigger_event = next((
                ev["index"] for ev in self.events[start:]
                if game_conditions.event_matches(ev, rule)
                and (newer_than is None or (
                    type(ev.get("tick")) is int and newer_than < ev["tick"] <= self.latest.tick
                ))
            ), None)
            if job.trigger_event is None:
                return False
        return game_conditions.ready(rule, self.latest, self.driver)

    def _note_ready(self, job, ready):
        if not ready:
            job.ready_at = job.ready_tick = None
        elif job.ready_at is None:
            job.ready_at = max(job.queued_at, self.latest.at, self.events[job.trigger_event - 1]["at"]
                               if job.trigger_event else self.latest.at)
            job.ready_tick = self.latest.tick
        return ready

    def _follows(self, job, earlier):
        while not job.missing_parent:
            parent = self.by_id.get(job.request.get("after"))
            if not parent or parent.registered >= job.registered:
                break
            if parent is earlier:
                return True
            job = parent
        return False

    def _stale_after_reaction(self, job):
        """A reply based on a pre-trigger snapshot cannot silently undo an accepted reaction."""
        if job.observed_cursor is None or job.viewer:
            return
        prior = [self.last_reaction.get(key) for key in job.plan.replaces]
        describe = getattr(self.driver, "travel", None)
        if describe:
            try:
                subjects, _ = describe(job.request)
                prior.extend(self.by_id.get(self.progress.latest_by_member.get(i)) for i in subjects)
            except (TypeError, ValueError, KeyError, AttributeError):
                pass  # The adapter checks the request at preflight.
        for earlier in prior:
            if (earlier and (earlier.request.get("react") or earlier.clearance) and earlier.completed_cursor is not None
                    and earlier.completed_cursor > job.observed_cursor
                    and (not job.request.get("react") or job.registered > earlier.selected)
                    and not self._follows(job, earlier)):
                return "reaction already submitted: " + earlier.key

    def _camera_change(self, job, sample):
        # The adapter can see interactive targeting before our regular sampler.
        busy = getattr(self.driver, "camera_busy", None)
        if sample.world.get("terminal") or (busy and busy(sample.world)):
            return "camera no longer available"
        if sample.world.get("viewport") != job.origin.world.get("viewport"):
            return "camera has moved"

    def camera_reserved(self, shot=None):
        """Read under cv. A camera never evaluates or consumes trigger state."""
        if shot is not None and self.last_control > shot.registered:
            return True
        for other in self.pending:
            if other.key.startswith("view/"):
                if shot is None:
                    return True
                continue
            if other.withdrawn:
                continue
            if other.observation_guard:
                return True
            parent = self.by_id.get(other.request.get("after"))
            if parent and not parent.finished.is_set():
                # A dormant chain can live for the whole match. Its first
                # eligible write reserves the view, not all its successors.
                continue
            # A fresh conditional order can already be eligible before publish()
            # stamps ready_at. Leave its first check to the normal writer.
            if (other.ready_at is not None or not other.request.get("when")
                    or (shot is not None and other.registered > shot.registered)):
                return True
        return False

    def interruption(self, job):
        """An actor can withdraw unsubmitted work on events of its own choosing."""
        if job.withdrawn:
            return job.withdrawn
        if job.key.startswith("view/"):
            with self.cv:
                if self.camera_reserved(job):
                    return "camera yielded to a new order"
                if job.view_valid and not job.view_valid():
                    return "camera cue changed"
                if reason := self._camera_change(job, self.latest):
                    return reason
        if job.clearance:
            with self.cv:
                if reason := job.clearance():
                    return reason
        if "branch" in job.request:
            first = self.branch_winners.get((job.key.rpartition(".")[0], job.request["branch"]))
            if first and first != job.key:
                return "alternate branch already selected: " + first
        if job.request.get("react") or job.request.get("membersFrom"):
            for subject in job.plan.replaces:
                change = self.last_change.get(subject)
                if (change and change.registered > job.registered
                        and change.key.rpartition(".")[0] != job.key.rpartition(".")[0]
                        and not self._follows(change, job)):
                    return "newer order already submitted: " + change.key
        if not job.key.startswith("view/") and job.cursor < self.priority_after:
            return "superseded by viewer input"
        kinds = job.request.get("cancelOn")
        if kinds:
            # Stop signals received while the model was thinking count too.
            start = job.observed_cursor if job.observed_cursor is not None else job.cursor
            for event in self.events[start:]:
                if event["kind"] in kinds:
                    return "interrupted by " + event["kind"]
        if job.request.get("afterArrival"):
            parent = self.by_id.get(job.request.get("after"))
            if parent and parent.progress_end == "arrived" and not self.progress.still_there(parent, self.latest):
                return "arrival no longer current"
        return None

    @staticmethod
    def expired(job, now):
        limit = job.request.get("expiresMs")
        return limit is not None and 1000 * (now - job.queued) >= limit

    def select(self):
        """Resolve the actor's own dependencies; independent work need not wait."""
        with self.cv:
            if self.end.is_set() or self.active is not None:
                return
            now = self.clock()
            for job in game_dispatch.ordered(self.pending, self.served):
                if job.yield_to is not None:
                    continue
                req = job.request
                dep = req.get("after")
                parent = self.by_id.get(dep) if dep else None
                reason = self.interruption(job) or self._stale_after_reaction(job)
                if self.expired(job, now):
                    reason = "expired"
                elif dep and (
                    job.missing_parent or not parent
                    or (
                        parent.finished.is_set()
                        and parent.receipt.get("status") not in ("submitted", "confirmed", "observed")
                    )
                ):
                    reason = "prerequisite not accepted"
                elif parent and req.get("afterObservation") and parent.finished.is_set() and self.progress.replaced(parent):
                    reason = "previous action superseded"
                elif parent and req.get("afterArrival") and parent.finished.is_set():
                    if self.progress.replaced(parent):
                        reason = "previous movement superseded"
                    elif parent.progress_end not in (None, "arrived"):
                        reason = parent.progress_end
                    elif parent.progress_end is None and parent.key not in self.progress.tracks:
                        reason = "previous action has no observable arrival"
                    elif parent.progress_end != "arrived" and reason is None:
                        continue
                if reason:
                    self.pending.remove(job)
                    self._complete(job, {"status": "not-sent", "reason": reason})
                    continue
                if parent and not parent.finished.is_set():
                    continue
                try:
                    if not self._note_ready(job, self._ready(job, now)):
                        if job.execution.results:
                            self.pending.remove(job)
                            self._complete(job, {"status": "not-sent", "reason": "condition no longer holds"})
                        continue
                except (KeyError, TypeError, ValueError) as exc:
                    self.pending.remove(job)
                    self._complete(job, {"status": "not-sent", "reason": f"invalid condition {exc}"})
                    continue
                self.pending.remove(job)
                self.active = job
                if not job.plan.claims or not job.plan.claims.isdisjoint(self.served):
                    self.served.clear()
                self.served.update(job.plan.claims)
                if not job.selected:
                    job.selected = next(self.sequence)
                    if "branch" in req:
                        self.branch_winners[job.key.rpartition(".")[0], req["branch"]] = job.key
                if not job.key.startswith("view/"):
                    self.last_control = job.selected
                return job, self.latest

    def execute_one(self):
        selected = self.select()
        if selected is None:
            return False
        job, latest = selected
        started = self.clock()
        part = len(job.execution.results)
        if not part:
            job.execution.started = started
        request = job.plan.pieces[part] if job.plan.pieces else job.request
        if job.request.get("react") and not part:
            rule = job.request["when"]
            self.log("triggers", dict(key=job.key, at=time(), tick=latest.tick, sampleAt=latest.at,
                                      event=job.trigger_event, readyAt=job.ready_at, readyTick=job.ready_tick,
                                      when=rule, armedMs=round((started-job.queued)*1000, 2)))
        self.log(
            "dispatch",
            {
                "key": job.key,
                "at": time(),
                "tick": latest.tick,
                "status": "checking",
                **({"piece": part + 1} if job.plan.pieces else {}),
                "queue_ms": round((started - job.queued) * 1000, 2),
            },
        )
        try:
            ttl = job.request.get("expiresMs")
            def remaining():
                with self.cv:
                    if self.end.is_set() or self.interruption(job):
                        return 0
                return None if ttl is None else ttl - (self.clock() - job.queued) * 1000

            # A direct order can see a roster break while the first grant
            # is still being prepared. Record that edge even with no leases.
            auto_pan = job.key.startswith("view/")
            if self.delegation or auto_pan or self.guard_for:
                def check_sample(current):
                    with self.cv:
                        if self.end.is_set() or self.active is not job or current.session != job.origin.session:
                            return "inactive operation"
                        self._check_pending(current)
                        if "delegated" in request and not job.clearance:
                            return "missing delegation review"
                        # A read can contain a real termination edge even
                        # after the sampler advanced or a direct order won.
                        superseded = current.tick < self.latest.tick
                        end = None
                        if self.delegation:
                            end = self.delegation.preflight(job, latest if superseded else self.latest, current)
                        if job.observation_guard:
                            return (end or job.withdrawn or job.invalidated_by(current)
                                    or ("preflight observation superseded" if superseded else self.interruption(job)))
                        if auto_pan:
                            # This check is scoped by the internal job ID. It must
                            # never turn a manual camera command into an auto-pan.
                            return (end or self._camera_change(job, current)
                                    or ("preflight observation superseded" if superseded else self.interruption(job)))
                        if not job.clearance:
                            return job.withdrawn or end
                        return job.withdrawn or end or (
                            "preflight observation superseded" if superseded else self.interruption(job)
                        )
                remaining.check_sample = check_sample
                # Only an actual revocable writer job can carry an adapter-side
                # observation privilege. It cannot be supplied in an actor's steps.
                remaining.delegated = bool(job.clearance)

            if self.end.is_set():
                result = {"status": "not-sent", "reason": "session finished"}
            elif ttl is not None and (self.clock() - job.queued) * 1000 >= ttl:
                result = {"status": "not-sent", "reason": "expired"}
            elif reason := self.interruption(job):
                result = {"status": "not-sent", "reason": reason}
            elif hasattr(self.driver, "execute_until"):
                # An adapter with its own preflight or batch must recheck before each write.
                result = self.driver.execute_until(request, job.origin, latest, remaining)
            else:
                result = self.driver.execute(request, job.origin, latest)
        except Exception as exc:  # noqa: BLE001 - fail closed at the generic driver boundary
            # Even an I/O failure can occur after a successful write.
            result = {"status": "unknown", "reason": str(exc)[:300]}
        if result.get("status") == "not-sent" and result.get("reason") in {"expired","controller stopped","request withdrawn"}:
            result["reason"] = self.interruption(job) or result["reason"]
        job.acknowledged = self.clock()
        result["elapsed_ms"] = round((job.acknowledged - started) * 1000, 2)
        with self.cv:
            self.active = None
            if job.plan.pieces:
                self.log("pieces", {"key": job.key, "piece": part + 1, "at": time(), "receipt": result})
                if result.get("status") in ("confirmed", "submitted") and part + 1 < len(job.plan.pieces):
                    job.execution.results.append(result)
                    reason = self.interruption(job) or ("session finished" if self.end.is_set() else None)
                    if not reason:
                        # Retain the original deadline and the order within the
                        # lane. Ready work on other objects gets a turn first.
                        self.pending.appendleft(job)
                        self.cv.notify_all()
                        return True
                    result = {"status": "not-sent", "reason": reason}
            self._complete(job, result)
            if result.get("status") == "unknown":
                self.finish(error=f"Uncertain receipt for {job.key}. Inspect before writing again.")
        return True

    def _writer_loop(self):
        while not self.end.is_set():
            if not self.execute_one():
                with self.cv:
                    self.cv.wait(0.05)

    def _watch(self, f):
        try:
            f()
        except Exception as exc:
            self.finish(error=f"{type(exc).__name__}: {exc}")
            raise

    def start(self):
        if self.threads:
            raise RuntimeError("already started")
        for target in (self._sample_loop, self._writer_loop):
            t = Thread(target=self._watch, args=(target,), name=target.__name__, daemon=True)
            self.threads.append(t)
            t.start()

    def snapshot(self):
        with self.cv:
            return self.latest, len(self.events)

    def wait(self, cursor, seconds, kinds=None):
        until = self.clock() + max(0, seconds)
        with self.cv:
            while not self.end.is_set():
                if any(kinds is None or e["kind"] in kinds for e in self.events[cursor:]):
                    break
                left = until - self.clock()
                if left <= 0:
                    break
                self.cv.wait(left)
            return self.latest, self.events[cursor:]

    def finish(self, result=None, error=None):
        with self.cv:
            # A native outcome and the final in-flight receipt can arrive in either order.
            # Never discard uncertainty just because the game has already ended.
            if result is not None and self.result is None:
                self.result = result
            if error and not self.fault:
                self.fault = error
            if not self.end.is_set():
                self.end.set()
                try:
                    stop_writing = getattr(self.driver, "stop_writing", None)
                    if stop_writing:
                        stop_writing()
                    self.cancel({job.key for job in self.pending}, "session finished")
                finally:
                    self.cv.notify_all()

    def close(self):
        self.finish()
        for worker in self.threads:
            worker.join(timeout=125)
        if any(t.is_alive() for t in self.threads):
            raise RuntimeError("game I/O worker failed to stop")

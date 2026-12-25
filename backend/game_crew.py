"""Parallel decisions over one visible game, with one durable command queue.

The game adapter owns the mapping from a *complete* step to its authority
(including nested orders), the prompts and any projections. The scheduler
owns no game tactics. Passive roles can only put observations or speech on
their respective channels. None of the participants gets a native writer.
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass

from game_admission import Admission, parse_pacing
import game_attention
import game_operations
import game_cooperation
from game_contingency import StrategyWatch
from game_loop import CONTINUATION_TOOLS, Loop, SceneSignals, fatal_turn
from game_turn import Turn
from game_realtime import atomic
from game_session_log import read_stream, restore_context, settle_interrupted


@dataclass(frozen=True)
class Role:
    name: str
    prompt: str
    controls: bool = False
    camera: bool = False
    speaks: bool = False
    wake: frozenset[str] = frozenset()
    pictures: bool = False
    scope: str = ""


class Roles:
    """Local ownership is a capability check, never a rule for what to do next."""

    def __init__(self, roles, primary, owner, *, project=None):
        roles = tuple(roles)
        self.members = {r.name: r for r in roles}
        self.primary, self.owner, self.project = primary, owner, project
        if (
            len(self.members) != len(roles)
            or any(not re.fullmatch("[a-z][a-z0-9_]*", n) or n == "strategy" for n in self.members)
            or primary not in self.members
            or not self.members[primary].controls
            or sum(r.camera for r in roles) > 1
            or sum(r.speaks for r in roles) > 1
            or any((r.camera and not r.controls) or (r.speaks and r.controls) for r in roles)
        ):
            raise ValueError("Ambiguous or unsafe role assignment")

    def check(self, role, answer, assigned):
        """Reject mixed requests atomically, before cancelling or moving a camera."""
        if answer.keys() & {"delegate", "revoke", "tasks"} and role.name != self.primary:
            raise ValueError("Only the designated controller may delegate")
        if "follow" in answer and not role.camera:
            raise ValueError("Camera owned by a different role")
        if not role.speaks and answer.get("say"):
            raise ValueError("Only the voice role can speak")
        if not role.controls:
            if answer.get("cancel") or answer.get("steps") or answer.get("method"):
                raise ValueError("This role is read-only")
            return
        if any(not assigned(k) for k in answer.get("cancel") or ()):
            raise ValueError("Cannot cancel another role's order")
        for step in answer.get("steps") or ():
            dep = step.get("after")
            if "membersFrom" in step and (not isinstance(step["membersFrom"], str)
                                          or not assigned(step["membersFrom"])):
                raise ValueError("Cannot bind another role's receipt")
            if dep and dep not in ("previous", "arrived", "observed") and not assigned(dep):
                raise ValueError("Cannot couple to another role's order")
            method = step["method"]
            if method in {
                "guide",
                "consult",
                "history",
                "recall",
                "screen",
                "map",
                "manual",
                "wait",
                "monitor",
            }:
                continue
            expected = self.owner(step)
            if expected != role.name:
                raise ValueError(f"Wrong action scope for {role.name}: {method} belongs to {expected!r}")


def validate_threads(root, models, session, lead, guide, *, require=False):
    """Validate every saved role before starting the first one, including a partial startup.

    The separate binding file makes a missing role on recovery a hard error:
    resuming the other roles with an empty, unrelated conversation is unsafe.
    """
    marker = root / "crew-threads.json"
    saved = json.loads(marker.read_text("utf8")) if marker.exists() else None
    if require and not saved:
        raise RuntimeError("Missing saved crew threads")
    table = {}
    for name, model in models.items():
        folder = root if name == lead else root / name
        path = folder / "model-binding.json"
        ckpt = folder / "Codex会话.json"
        if not path.exists():
            if saved or require or ckpt.exists():
                raise RuntimeError(f"Missing {name} binding")
            continue
        b = json.loads(path.read_text("utf8"))
        checkpoint = json.loads(ckpt.read_text("utf8")) if ckpt.exists() else {}
        if (
            not b.get("thread")
            or b.get("session") != session
            or b.get("requested") != model
            or b.get("resolved") != model
            or b.get("guideEnabled") != (name == "strategy" and guide)
            or checkpoint.get("key") != session
            or checkpoint.get("thread") != b["thread"]
            or b["thread"] in table.values()
        ):
            raise RuntimeError(f"Different or reused crew binding for {name}")
        table[name] = b["thread"]
    if saved is not None and saved != {"session": session, "threads": table}:
        raise RuntimeError("Different team for the same match")
    if not saved and len(table) == len(models):
        atomic(marker, {"session": session, "threads": table})
    return table


class Board:
    """One identity per observation, even when answers arrive out of order."""

    def __init__(self, rt, roles, root, log, lifetime):
        self.rt, self.roles, self.log = rt, roles, log
        self.session = rt.latest.session
        self.lifetime = lifetime
        self.lock = threading.Lock()
        self.delegation = None
        self.notes = {}
        self.owners = {}
        for row in read_stream(root, "crew-cycles"):
            n, owner = row["step"], row["role"]
            if (
                row["session"] != self.session
                or owner not in roles.members
                or type(n) is not int
                or n != len(self.owners) + 1
            ):
                raise RuntimeError("Conflicting saved step ownership")
            self.owners[n] = owner
        self.step = max(self.owners, default=0)
        self._verify(root)

    def _verify(self, root):
        # Never calculate a fresh id from one potentially truncated file.
        for prefix in ["", *(r.name + "-" for r in self.roles.members.values() if not r.controls)]:
            for stream in ("cycles", "choices", "decisions", "inputs"):
                for row in read_stream(root, prefix + stream):
                    n = (row["input"] if stream == "inputs" else row)["step"]
                    member = self.roles.members.get(self.owners.get(n))
                    if (
                        not member
                        or row.get("role") != member.name
                        or prefix != ("" if member.controls else member.name + "-")
                    ):
                        raise RuntimeError(f"Missing or conflicting crew owner for {prefix}{stream} {n}")
        queued = set()
        for row in read_stream(root, "dispatch"):
            key = row["key"]
            if key.startswith("view/"):
                continue
            prefix, dot, number = key.partition(".")
            name = self.owners.get(int(prefix)) if prefix.isdecimal() else None
            if not name or not dot or not number.isdecimal() or not self.roles.members[name].controls:
                raise RuntimeError(f"Missing crew owner for dispatch {key}")
            if row["status"] == "queued":
                if key in queued or self.roles.owner(row["request"]) != name:
                    raise RuntimeError(f"Conflicting saved dispatch {key}")
                queued.add(key)
            elif key not in queued:
                raise RuntimeError(f"No queued action for dispatch {key}")

    def allocate(self, role, sample, phase="play"):
        with self.lock:
            if sample.session != self.session or role not in self.roles.members:
                raise ValueError("Foreign session or unknown role")
            n = self.step + 1
            row = {
                "step": n,
                "role": role,
                "phase": phase,
                "frame": sample.tick,
                "session": self.session,
                "at": time.time(),
            }
            self.log("crew-cycles", row)
            self.step = n
            self.owners[n] = role
            return n

    def owner_of(self, step):
        with self.lock:
            return self.owners.get(step)

    def post(self, name, sample, step, plan, note):
        if sample.session != self.session or self.rt.end.is_set():
            return
        if not plan and not note:
            return
        with self.lock:
            entry = self.notes.get(name)
            if self.owners.get(step) != name or (entry and entry[1]["step"] >= step):
                return
            value = {"step": step, "frame": sample.tick}
            if plan:
                value["plan"] = plan
            if note:
                value["note"] = note
            self.log("crew-notes", dict(role=name, at=time.time(), **value))
            self.notes[name] = (sample.clock, value)

    def view(self, sample, exclude=None):
        if sample.session != self.session:
            return {}
        now = max(self.rt.clock(), sample.clock)
        with self.lock:
            return {
                name: {**row, "ageSec": round(now - stamp, 2)}
                for name, (stamp, row) in self.notes.items()
                if name != exclude
                and row["frame"] <= sample.tick
                and stamp <= sample.clock
                and 0 <= now - stamp < self.lifetime
            }


class AdviceView:
    """Share the board without allowing a reader to consume someone else's answer."""

    def __init__(self, advisor, board, role):
        self.advisor, self.board, self.name = advisor, board, role.name

    @property
    def evidence(self):
        return getattr(self.advisor, "evidence", None) if self.name == self.board.roles.primary else None

    def observe(self, sample, step, state, images=(), *, supplement=False):
        if self.name == self.board.roles.primary:
            if supplement:
                self.advisor.observe(sample, step, state, images, supplement=True)
            else:
                self.advisor.observe(sample, step, state, images)

    def ask(self, request, step):
        return self.advisor.ask(request, step)

    def current(self, sample):
        return self.advisor.current(sample)

    def responses(self, sample):
        return [
            item
            for item in self.advisor.responses(sample)
            if self.board.owner_of(item["requestedBy"]) == self.name
        ]

    def acknowledge(self, keys):
        self.advisor.acknowledge(keys)


def tagged_log(log, role, cooperation=None):
    """Passive readings never enter action-latency denominators."""

    def write(name, row):
        if cooperation and name == "decisions":
            cooperation.decision(role.name, row)
        channel = name if role.controls or name == "现场原话" else role.name + "-" + name
        log(channel, {**row, "role": role.name})

    if hasattr(log, "later"):
        write.later = log.later
    return write


def interruption_content(idea):
    """Only bare damage readings can vary without changing the justification."""
    proposal = {k: v for k, v in idea.items() if k not in ("id", "sourceFrame", "ageMs")}
    reason = proposal.get("because")
    if (proposal.get("signal") == "damage" and isinstance(reason, str)
            and re.fullmatch(r"(?:生命\s+|HP\s+)?\d+\s*→\s*\d+", reason)):
        proposal["because"] = ("health-delta",)
    return proposal


class MemberLoop(Loop):
    def __init__(self, board, role, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.board, self.role = board, role
        self.admission = self.slot = None
        self.watch = None
        self.withdrawal_step = None
        self.shown_advice = set()
        self.last_proposals = {}
        self.delivered = game_attention.DeliveredFacts()
        self.last_team_feedback = None
        self.offered_team_feedback = None

    def validate_binding(self, item):
        self.board.roles.check(self.role, {"steps": [item]}, self.mine)

    def validate_binding_list(self, steps):
        self.board.roles.check(self.role, {"steps": steps}, self.mine)

    def withdraw(self, answer, sample):
        # A valid withdrawal cannot be held hostage by a malformed new
        # plan or a failing continuation. Do not replay after early commit.
        if ("revoke" in answer and self.board.delegation and self.withdrawal_step != self.step):
            self.validate_answer(answer, sample)
            self.board.delegation.update(self.role, {"revoke":answer["revoke"]},
                                         sample, self.step, self.observed_cursor)
            self.withdrawal_step = self.step

    def issue(self, answer, sample):
        self.withdraw(answer, sample)
        return super().issue(answer, sample)

    def queue_steps(self, answer, steps, sample, viewer):
        # Single entry point shared by early commit and the ordinary single record.
        if answer.keys() & {"delegate", "tasks"}:
            self.board.delegation.update(self.role, {k:answer[k] for k in ("delegate","tasks") if k in answer},
                                         sample, self.step, self.observed_cursor)
        return super().queue_steps(answer, steps, sample, viewer)

    def before_observation(self):
        if self.admission:
            self.slot = self.admission.admit(self.role, self.cursor, ready=self.fresh)

    def _ask(self, payload, paths=(), effort="low", phase="play", emit=None, updates=None):
        # Post-match reflection runs after all players and the action writer
        # have joined. It must not wait on a closed match's admission queue.
        if self.admission and phase not in {"play", "reflection"}:
            slot = self.admission.admit(self.role, len(self.rt.events))
            if not slot:
                raise RuntimeError("Game session is closing")
            self.log("admission", dict(slot, step=self.step, phase=phase))
        try:
            return super()._ask(payload, paths, effort, phase, emit, updates)
        finally:
            if self.admission:
                self.admission.done(self.role.name)

    def begin_cycle(self, sample):
        self.step = self.board.allocate(self.role.name, sample)
        self.shown_advice.clear()
        self.last_proposals.clear()
        self.delivered = game_attention.DeliveredFacts()
        if self.slot:
            self.log("admission", dict(self.slot, step=self.step, frame=sample.tick))
            self.slot = None
        self.log("cycles", {"step": self.step, "at": time.time(), "frame": sample.tick})

    def reply_format(self):
        if not self.role.controls:
            return ""
        hint = super().reply_format() + self.role.scope
        if self.board.delegation and self.role.name == self.board.roles.primary:
            hint += "\n" + self.board.delegation.menu
        if self.watch:
            hint += "\n已想好条件和动作可在 steps 中加 react:true 和 when，命中即执行一次，不用等模型。" \
                    "有待再判断的变化可用 wait.stopOn 或 wait.until。已有动作仍有效时无需重发。"
        return hint

    def prepare_packet(self, packet, sample, *, supplement=False):
        packet["team"] = self.board.view(sample, self.role.name)
        packet["role"] = self.role.name
        if self.rt.operations and self.role.controls:
            with self.rt.cv:
                if desk := self.rt.operations.read(sample):
                    packet["operations"] = desk
        if self.board.delegation and self.role.name == self.board.roles.primary:
            control = self.board.delegation.view()
            # Keep current speed and authority visible. Do not repeatedly inject a completed
            # before/after comparison every time a different actor or object changes.
            if control.get("feedback") == self.last_team_feedback:
                control.pop("feedback", None)
            if not supplement:
                self.offered_team_feedback = control.get("feedback")
            packet["localControl"] = control
        if self.watch:
            packet["wokeFor"] = self.watch.wake
            if self.role.name == self.board.roles.primary and self.rt.strategy_watch:
                packet["observedThrough"] = self.observed_cursor
            if self.role.controls and self.board.sidecar:
                if known := getattr(self.tools, "delivered_contacts", None):
                    self.delivered.replace(known(sample, packet.get("now", {})))
                detail = self._attention(sample)
                if detail:
                    packet["localAttention"] = detail
            if self.role.controls and hasattr(self.tools, "continuations"):
                self.tools.continuations(self, sample, packet)
        if not self.voice or not hasattr(self.voice, "context"):
            packet.pop("speechToAudience", None)
            packet.pop("playback", None)
        # Submitted work may still be waiting on an observation. Attribute
        # all phases, never relabel somebody else's action as this role's.
        progress = packet.get("progress", {})
        for group in (
            packet["outcomes"], packet["outstanding"], packet["waitingForObservation"],
            progress.get("movingOrders", ()), [progress["lastArrival"]] if progress.get("lastArrival") else (),
        ):
            for item in group:
                item["by"] = self.issuer(item["id"])
                if self.board.delegation:
                    self.board.delegation.attribute(item)
        if self.board.roles.project:
            return self.board.roles.project(self.role, packet, sample)
        return packet

    def need_image(self, suggested):
        return self.inspect or (self.role.pictures and suggested)

    def issuer(self, key):
        match = re.fullmatch(r"([1-9][0-9]{0,11})\.[1-9][0-9]*", str(key))
        return self.board.owner_of(int(match[1])) if match else None

    def mine(self, key):
        return self.issuer(key) == self.role.name

    def prepare_supplement(self, packet, sample):
        progress, outstanding, outcomes, waiting, _ = self.work_snapshot(sample)
        packet.update(progress=progress, outcomes=outcomes, outstanding=outstanding, waitingForObservation=waiting)
        return self.prepare_packet(packet, sample, supplement=True)

    def covered_signal(self, event):
        local = self.board.delegation
        return local is not None and local.covers(self.role.name, event)

    def _attention(self, sample, *, standalone=False):
        """Keep live facts independent of suggestions; attach each opinion once per turn."""
        detail = dict(self.board.sidecar.current(sample) or {})
        candidates = (detail.pop("opinionOnly", None), *detail.pop("otherOpinions", ()))
        if standalone:
            detail = {}
        fresh = []
        for idea in candidates:
            if not idea or idea["id"] in self.shown_advice:
                continue
            if standalone and not idea.get("urgent") and self.covered_signal({
                    "kind":idea.get("signal"), "ids":[idea.get("subject")], "tick":idea.get("sourceFrame",-1)}):
                continue
            # A nonurgent vote for no change can accompany the next observation.
            # Do not interrupt an in-flight answer solely to repeat its order.
            if standalone and not idea.get("urgent") and (
                idea.get("action") == "continue"
                or idea.get("signal") not in getattr(self.tools, "fast_signals", ())
            ):
                continue
            # Unique inference IDs and HP readings can change on every hit.
            # Merge only the interruption, keeping the latest view attachable
            # to a real observation and retaining all proposals in the journal.
            subject = idea.get("subject")
            contact = None
            if subject is not None and idea.get("signal") == "contact" and idea.get("action") == "inspect":
                contact_key = getattr(self.tools, "contact_key", None)
                key = str(subject)
                if contact_key:
                    contact = contact_key(sample, {"kind": "contact", "ids": [key]}).get(key)
                if standalone and self.delivered.redundant(idea, contact):
                    if idea["id"] not in self.delivered.deferred:
                        self.delivered.deferred.add(idea["id"])
                        self.defer(self.log, "attention-merged", dict(step=self.step, at=time.time(),
                                   frame=sample.tick, opinion=idea["id"], reason="already-in-view"))
                    continue
            if subject is not None and idea.get("action"):
                proposal = interruption_content(idea)
                if contact is not None:
                    proposal["contactFact"] = contact
                if standalone and self.last_proposals.get(str(subject)) == proposal:
                    continue
                self.last_proposals[str(subject)] = proposal
            fresh.append(idea)
            self.shown_advice.add(idea["id"])
            if len(fresh) == 4:
                break
        if fresh:
            detail["opinionOnly"] = fresh[0]
            if len(fresh) > 1:
                detail["otherOpinions"] = fresh[1:]
        return detail

    def new_advice(self, origin):
        """Supplement a busy owner without scheduling a new turn or granting write authority."""
        if not self.board.sidecar or self.role.name != self.board.roles.primary:
            return None
        sample, _ = self.rt.snapshot()
        if (not sample or self.rt.end.is_set() or sample.session != origin.session
                or sample.world.get("terminal")):
            return None
        detail = self._attention(sample, standalone=True)
        if not detail:
            return None
        return {"step": self.step, "now": {"frame": sample.tick}, "transitions": {},
                "updatedAt": sample.at, "adviceOnly": True,
                "localAttention": detail}

    def interrupts(self, wait):
        if wait.get("stopOn"):
            return getattr(self.tools, "live_signals", ())
        return super().interrupts(wait)

    def wait_for_change(self, cursor, seconds, kinds):
        # Repeated samples of the same continuous signal are still delivered
        # in compose(). A new subject or changed detail breaks the wait.
        signals = SceneSignals(self.seen_signals, kinds, getattr(self.tools, "continuous_signals", ()))
        deadline = self.rt.clock() + seconds
        while not self.rt.end.is_set():
            _, events = self.rt.wait(cursor, max(0, deadline-self.rt.clock()), kinds)
            for event in events:
                if event["kind"] in kinds and signals.changed(event):
                    return event["kind"]
            cursor += len(events)
            if self.rt.clock() >= deadline:
                return None

    def decide(self, sample, cursor, message, images):
        # The adapter nominates discrete changes, never continuous sensor noise.
        # The normal observation cursor still owns every event, even if the
        # server accepted the supplement too late to influence this reply.
        live = getattr(self.tools, "live_signals", {"hud"})
        fast = getattr(self.tools, "fast_signals", ()) if self.role.name == self.board.roles.primary else ()
        poll = self.updates(
            sample, cursor, kinds=live, owns_progress=self.mine, fast=fast
        ) if self.role.controls else None
        if poll is not None:
            if self.board.sidecar and self.role.name == self.board.roles.primary:
                signals = poll
                def poll():
                    return signals() or self.new_advice(sample)
            poll.discrete = True
        if not self.role.controls:
            answer = self.read_choice(self._ask(message, images, updates=poll))
            if "commit" in answer or "reaction" in answer:
                raise ValueError("This role uses a single untagged JSON object")
            return self.validate_answer(answer, sample), None, False, None

        released = None
        refused = None

        def early(kind, packet):
            nonlocal released, refused
            if self.rt.end.is_set():
                return
            try:
                self.withdraw(packet, sample)
                self.board.roles.check(self.role, packet, self.mine)
                self.log("commits", dict(step=self.step, at=time.time(), frame=sample.tick,
                                         decision=packet, kind=kind))
                released = self.issue(packet, sample)
            except (TypeError, ValueError, KeyError, AttributeError) as exc:
                # Drain this turn first. Never replay an invalid or stale record via act().
                refused = str(exc)
                self.log("denied", dict(step=self.step, at=time.time(), status="not-sent", reason=refused))

        turn = Turn(self.step, self.read_choice, early, control_only=True)
        try:
            text = self._ask(message, images, emit=turn.feed, updates=poll)
            answer = turn.finish(text)
        except (ValueError, TypeError, RuntimeError) as exc:
            if released is None or fatal_turn(exc):
                raise
            answer, turn.warning = turn.first, str(exc)
        if refused is not None:
            return {}, ([], {}, []), False, "本轮没有提交，重新看回执再决定。" + refused[:150]
        if turn.warning:
            self.log("errors", dict(step=self.step, at=time.time(), phase="tail", error=turn.warning[:200]))
        self.validate_answer(answer, sample)
        self.withdraw(answer, sample)
        if self.offered_team_feedback is not None:
            self.last_team_feedback = self.offered_team_feedback
        return answer, released, False, (
            "仅首行已提交，请以回执为准。" if turn.warning else None
        )

    def validate_answer(self, answer, sample):
        if "step" in answer and (type(answer["step"]) is not int or answer["step"] != self.step):
            raise ValueError("Answer identifies a different step")
        if "role" in answer and answer["role"] != self.role.name:
            raise ValueError("Answer identifies a different role")
        if "session" in answer and answer["session"] != sample.session:
            raise ValueError("Answer identifies a different match")
        if not isinstance(answer.get("note", ""), str):
            raise TypeError("Expected a textual note")
        return answer

    def act(self, answer, sample, cursor, **kwargs):
        if self.rt.end.is_set():
            return
        try:
            self.withdraw(answer, sample)
            self.board.roles.check(self.role, answer, self.mine)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            warning = {
                "status": "not-sent",
                "reason": str(exc)[:200],
                "step": self.step,
            }
            self.log("denied", dict(warning, at=time.time()))
            self.extras.append(warning)
            return
        recipients = answer.get("notify", [])
        if recipients and (not self.watch or not isinstance(recipients, list) or not answer.get("note")
                           or not all(isinstance(n, str) and n in self.board.roles.members
                                      and n != self.role.name for n in recipients)):
            self.extras.append({"notify": "handoff requires note and other active role names"})
            recipients = []
        self.board.post(self.role.name, sample, self.step, answer.get("plan"), answer.get("note"))
        if recipients:
            self.rt.emit("handoff", tick=sample.tick, sender=self.role.name,
                         step=self.step, to=sorted(set(recipients)))
        if self.role.controls:
            return super().act(answer, sample, cursor, **kwargs)
        if self.role.speaks:
            self.speak(answer, sample, cursor=cursor)
        self.plan = answer.get("plan", self.plan)
        self.inspect = answer.get("screen") is True
        if self.watch:
            self.watch.sleep(answer.get("wait") or {}, cursor, [])
            return
        if self.inspect or self.rt.end.is_set():
            return
        # A new event or the actor's own next observation request, never
        # an instruction to say something after a fixed number of seconds.
        wait = answer.get("wait") or {}
        kinds = set(wait.get("stopOn") or self.role.wake)
        known = getattr(self.tools, "supported_events", None)
        if known and (unknown := kinds - known):
            self.extras.append({"unsupportedWaitEvents": sorted(unknown), "available": sorted(known)})
            return
        self.rt.wait(
            cursor,
            wait.get("durationMs", 86400000) / 1000,
            kinds | {"result", "read-error", "viewer-command"},
        )

    def recover(self):
        if not self.role.controls:
            self.extras = [{"resume": "继续刚才这局，已播内容以播报回执为准。"}]
            return
        restore_context(self, [], role=self.role.name)
        for item in self.extras[0]["recoveredReceipts"]:
            item["by"] = self.board.owner_of(int(item["id"].partition(".")[0]))


class Crew:
    """Start all participants together. No joins in the control loop."""

    def __init__(self, board, loops, log):
        self.board, self.loops, self.log = board, loops, log
        if set(loops) != set(board.roles.members):
            raise ValueError("Incomplete team")
        self.workers = []

    def _run(self, name, loop):
        try:
            loop.play()
        except Exception as exc:  # noqa: BLE001 - isolate a controller fault at the thread boundary
            if not self.board.rt.end.is_set():
                message = f"{name}: {type(exc).__name__}: {str(exc)[:240]}"
                try:
                    self.log("crew-errors", {"role": name, "error": message, "at": time.time()})
                finally:
                    if loop.role.controls:
                        self.board.rt.finish(error=message)

    def play(self):
        if self.workers:
            raise RuntimeError("Crew already started")
        if self.board.delegation:
            self.board.delegation.start()
        if getattr(self.board, "sidecar", None):
            self.board.sidecar.start()
        for name, loop in self.loops.items():
            worker = threading.Thread(
                target=self._run, args=(name, loop), name="player-" + name, daemon=True
            )
            self.workers.append((worker, loop.actor))
            worker.start()
        self.board.rt.end.wait()

    def join(self):
        if self.board.delegation:
            self.board.delegation.close()
        if getattr(self.board, "sidecar", None):
            self.board.sidecar.close()
        # Let a final answer be logged as unapplied. Slow calls are local to
        # their role, and must not outlive the journal when the match closes.
        until = time.monotonic() + 30
        for worker, _ in self.workers:
            worker.join(max(0, until - time.monotonic()))
        for worker, actor in self.workers:
            if worker.is_alive():
                actor.interrupt()
        for worker, _ in self.workers:
            worker.join(12)
            if worker.is_alive():
                raise RuntimeError("A team member did not stop")


def assemble(
    rt,
    roles,
    actors,
    tools,
    root,
    context,
    log,
    *,
    eyes=None,
    focus=None,
    voice=None,
    advisor=None,
    journal=(),
    lifetime=90,
    resume=False,
    request_pacing=None,
    event_driven=False,
    sidecar=None,
    local_control=None,
):
    """Bind any adapter's roles to the common Loop and Runtime interfaces."""
    board = Board(rt, roles, root, log, lifetime)
    board.sidecar = sidecar
    if event_driven and callable(getattr(tools, "operation_facts", None)):
        with rt.cv:
            rt.operations = game_operations.Operations(tools.operation_facts)
            rt.operations.observe(rt.latest)
        if advisor is not None and hasattr(advisor, "context"):
            advisor.context += game_operations.BRIEF
    if local_control is not None:
        if not event_driven:
            raise ValueError("Local control requires event-driven observation")
        local_control.bind(board)
        # Never restore capabilities or present a resumed segment as an entire match.
        local_control.cooperation.partial = resume
    if sidecar and not event_driven:
        raise ValueError("Local suggestions require event-driven observation")
    if sidecar:
        if local_control and hasattr(sidecar, "on_opinion"):
            sidecar.on_opinion = local_control.cooperation.advice
        def read(previous, cursor):
            with rt.cv:
                if rt.latest is previous and len(rt.events) == cursor and not rt.end.is_set():
                    rt.cv.wait(.25)
                return rt.latest, len(rt.events), rt.events[cursor:]

        def intentions(sample):
            return {n: str(row["plan"])[:96] for n, row in board.view(sample).items()
                    if roles.members[n].controls and row.get("plan")}

        sidecar.connect(read, intentions, rt.end.is_set)
        if hasattr(getattr(sidecar, "adapter", None), "claim"):
            def order(sample, item):
                with rt.cv:
                    job = rt.last_change.get(sidecar.adapter.claim(item))
                    if (not job or job.completed_tick > sample.tick or job.origin.session != sample.session
                            or job.receipt.get("status") not in ("submitted", "confirmed")):
                        return None
                    return sidecar.adapter.describe_order(job.request, job.completed_tick, job.key,
                                                         job.receipt["status"])
            sidecar.order = order
    threads = {a.thread for a in actors.values()}
    if not all(threads) or len(threads) != len(roles.members) or set(actors) != set(roles.members):
        raise ValueError("Each role needs its own thread")
    if not resume and (board.step or journal):
        raise RuntimeError("Existing match requires explicit recovery")
    if resume:
        saved = read_stream(root, "dispatch")
        if list(journal) != saved:
            raise RuntimeError("Incomplete recovery journal")
        settle_interrupted(saved, log)
    members, pools = {}, {}
    pacing = parse_pacing(request_pacing if request_pacing is not None else {})

    def bind(actor, name):
        model = getattr(actor, "opts", {}).get("model")
        if not model:
            return None
        if model not in pools:
            pools[model] = Admission(
                rt, model, pacing.get(model), getattr(tools, "live_signals", {"hud"}),
                primary=roles.primary, fast_signals=getattr(tools, "fast_signals", ()),
                urgent_for=getattr(tools, "urgent_for", None),
            )
        pool = pools[model]
        if hasattr(actor, "on_throttle"):
            actor.on_throttle = lambda: pool.retry(name)
        return pool

    if advisor is not None and hasattr(advisor, "admission"):
        advisor.admission = bind(advisor.actor, "strategy")
    if event_driven and advisor is not None and hasattr(advisor, "watch"):
        advisor.watch = rt.strategy_watch = StrategyWatch(
            rt, roles, tools, advisor.lifetime, local_control,
            group_seconds=getattr(advisor, "interval", 0) if getattr(tools, "merge_briefings", False) else 0)
        advisor.context += advisor.watch.brief
        if local_control:
            advisor.context += "\n" + game_cooperation.STRATEGY
    for name, role in roles.members.items():
        study = getattr(tools, "study", None)
        loop = MemberLoop(
            board,
            role,
            rt,
            actors[name],
            root,
            context + (study.opening(name) if study else "") + "\n" + role.prompt + (
                "\n" + CONTINUATION_TOOLS + "\n" + getattr(tools, "reaction_tools", "")
                if role.controls else ""
            ),
            tools,
            tagged_log(log, role, local_control.cooperation if local_control else None),
            eyes,
            focus if role.camera else None,
            voice if role.speaks else None,
            evidence=getattr(tools, "evidence", None),
            wire_state=getattr(tools, "wire_state", None),
            advisor=AdviceView(advisor, board, role) if advisor is not None else None,
        )
        if resume:
            loop.recover()
        if event_driven:
            loop.watch = game_attention.Watch(loop)
            loop.intro += "\n" + game_attention.PROTOCOL
            if role.controls:
                loop.intro += "\n" + game_attention.CONTROL + getattr(tools, "branch_help", "")
                if rt.operations:
                    loop.intro += game_operations.BRIEF
            if local_control and role.name == roles.primary:
                loop.intro += "\n" + local_control.instructions
            if advisor is not None and role.name == roles.primary:
                advisor.strategy_due = loop.watch.strategy_due
        loop.admission = bind(actors[name], name)
        members[name] = loop
    return Crew(board, members, log)

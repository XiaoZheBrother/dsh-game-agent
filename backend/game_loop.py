"""Orchestrate an actor, observations, conditional actions and optional presentation."""

import json
import time
from threading import Thread

import game_conditions
import game_dispatch
import game_updates
from game_realtime import atomic, compact
from game_framing import manual_pan, operational_views
from game_turn import COMMAND_FIELDS, VOICE_FIELDS, InvalidEnvelope, Turn, unique
from game_world import EventWindow, attribution, passive_roster_event, repeated_notice


CONTINUATION_TOOLS = """plan 仅记录你的想法，不会自动执行。已决定的后续动作可以和第一步一起放进 steps，不必一段一轮。是否继续、何时停、去哪里都由你选择。
各动作独立，after:"previous" 等上一项被接受。after:"observed" 配合 when 等上一项提交后出现符合条件的新观察；能观测到移动终点时，after:"arrived" 等上一项实际到达并仍在原处。对未发出的动作可各设 stopOn 事件数组、expiresMs。待办有独立编号，条件失效或取消后查回执，不要重发仍在等待的动作。
wait.stopOn 只选择何时再判断，不会替你取消已授权的动作。若同一步收到现场补充，以新事实为准，仍只交一个答复。"""


# The same actor can play for an hour after its initial message has been compressed.
# Treat off-schema action proposals as unsubmitted, never as a pass or a live order.
PLAY_FIELDS = COMMAND_FIELDS | VOICE_FIELDS | {"step", "session", "role", "note", "commit", "reaction", "notify", "screen"}
STEP_FIELDS = {"method", "params", "after", "when", "stopOn", "expiresMs", "expectation", "react", "branch", "membersFrom", "locate"}
PLAY_FORMAT = '操作用 steps:[{method,params}]，即时条件在步骤内加 react:true 和 when。不操作可用 {}。'


def check_play_fields(choice):
    if not isinstance(choice, dict):
        raise InvalidEnvelope("Expected an object with steps, or {}")
    unknown = choice.keys() - PLAY_FIELDS
    if "params" in choice and "method" not in choice:
        unknown.add("params")
    if "method" in choice and (not isinstance(choice["method"], str) or not choice["method"].strip()):
        unknown.add("method")
    if "steps" in choice and ("method" in choice or not isinstance(choice["steps"], list)):
        raise InvalidEnvelope("Use either a steps array or one method")
    for item in choice.get("steps", ()):
        if not isinstance(item, dict) or not isinstance(item.get("method"), str) or not item["method"].strip():
            raise InvalidEnvelope("Each item in steps needs a method and optional params")
        unknown.update(item.keys() - STEP_FIELDS)
    if unknown:
        # Only field names are diagnostics. Never put an untrusted payload back on the wire.
        keys = ", ".join(key if key.isidentifier() else "?" for key in sorted(unknown))[:72]
        raise InvalidEnvelope(f"字段不符合操作格式（{keys}）。使用 steps 数组，每项含 method 和 params。")


class SceneSignals:
    """Only interrupt on a change. Repeated readings still reach the normal input.

    An adapter may mark continuous event kinds whose sole value is a list
    of IDs. A new ID, a new event kind or any extra detail still wakes the
    actor. Keep this scope local to the observation already in this turn.
    """

    def __init__(self, seen, kinds, continuous=()):
        self.kinds = kinds
        self.continuous = continuous
        self.known = {
            (e["kind"], str(i)) for e in seen if e["kind"] in continuous for i in e.get("ids", ())
        }
        self.pending = []
        self.last_notice = next((e for e in reversed(seen) if e["kind"] == "hud"), None)

    def changed(self, e):
        if e["kind"] == "hud":
            previous, self.last_notice = self.last_notice, e
            return not repeated_notice(previous, e)
        if e["kind"] not in self.continuous or not e.get("ids"):
            return True
        if e.keys() - {"kind", "index", "tick", "at", "ids", "kinds"}:
            return True
        return any((e["kind"], str(i)) not in self.known for i in e["ids"])

    def feed(self, events):
        added = [e for e in events if e["kind"] in self.kinds]
        self.pending.extend(added)
        changed = False
        for event in added:
            changed |= self.changed(event)
        if changed:
            batch, self.pending = self.pending, []
            return batch
        return []


def fatal_turn(exc):
    message = str(exc).casefold()
    return any(
        flag in message
        for flag in (
            "rerouted",
            "usage limit",
            "model mismatch",
            "different resumed conversation",
            "could not resume original thread",
            "cannot replace this game",
            "missing original model/thread binding",
            "game session is closing",
            "another match",
        )
    )


def parse_choice(text, *, play=False):
    def reject_constant(value):
        raise ValueError("Expected finite JSON data")

    clean = text.strip()
    if clean.startswith(("~~~", chr(96) * 3)):
        clean = clean.partition("\n")[-1].rsplit("\n", 1)[0]
    value = json.loads(clean, parse_constant=reject_constant, object_pairs_hook=unique)
    if not play:
        return normalize_choice(value)
    # Check the raw object before a single method can replace a malformed steps field.
    check_play_fields(value)
    try:
        return normalize_choice(value)
    except (TypeError, ValueError) as exc:
        raise InvalidEnvelope(str(exc)) from exc


def normalize_choice(value):
    if not isinstance(value, dict):
        raise TypeError("Expected an object")
    if "screen" in value and type(value["screen"]) is not bool:
        raise ValueError("screen must be a boolean")
    if "milestone" in value and not isinstance(value["milestone"], str):
        raise TypeError("milestone must be a string")
    if "say" in value and value["say"] is not None and not isinstance(value["say"], str):
        raise ValueError("say must be speech text")
    if "validForMs" in value and (
        type(value["validForMs"]) is not int or not 0 < value["validForMs"] <= 86400000
    ):
        raise ValueError("validForMs must be a positive duration in milliseconds")
    if value.keys() & {"subject", "subjects", "test", "afterMs", "event"}:
        raise ValueError("place the predicate inside the action's when")
    misplaced = value.keys() & {"stopOn", "react", "when", "expiresMs", "after", "cancelOn"}
    if misplaced and not value.get("method"):
        raise ValueError(f"place {sorted(misplaced)} on each guarded action, not outside steps")
    if "cancelOn" in value:
        raise ValueError("use stopOn on the guarded action")
    if value.get("method"):
        if value.get("steps"):
            raise ValueError("Use either steps or a single method")
        value["steps"] = [
            {
                k: value[k]
                for k in ("method", "params", "when", "react", "after", "stopOn", "expiresMs", "expectation")
                if k in value
            }
        ]
    steps = value.get("steps") or []
    if not isinstance(steps, list):
        raise TypeError("steps must be a list")
    if steps:
        # Flatten before crew ownership and dependency checks, including
        # streamed first-line commits. No second writer or nested privilege.
        steps = value["steps"] = game_dispatch.expand_parallel(steps)
    for item in steps:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("method"), str)
            or not isinstance(item.get("params", {}), dict)
            or not isinstance(item.get("when", {}), dict)
        ):
            raise TypeError("Invalid step")
        for key in ("expiresMs",):
            if key in item and (type(item[key]) not in (float, int) or not 0 <= item[key] < float("inf")):
                raise ValueError("Invalid time")
        if "after" in item and not isinstance(item["after"], str):
            raise ValueError("after must be a step ID")
    for name in ("cancel", "follow", "whileVisible", "focusIds"):
        if name in value and value[name] is not None and not isinstance(value[name], list):
            raise ValueError("Expected an array for " + name)
    focus = value.get("focusIds") or ()
    if len(focus) > 8 or any(type(uid) not in (str, int) or not str(uid).strip() for uid in focus):
        raise ValueError("focusIds expects up to eight object IDs")
    wait = value.get("wait") or {}
    if not isinstance(wait, dict) or not isinstance(wait.get("stopOn", []), list):
        raise TypeError("Invalid wait")
    if any(not isinstance(name, str) for name in wait.get("stopOn", [])):
        raise ValueError("Each wait event must be a name")
    if "durationMs" in wait and (
        type(wait["durationMs"]) not in (int, float) or not 0 <= wait["durationMs"] < float("inf")
    ):
        raise ValueError("Invalid observation time")
    return value


def brief_receipt(receipt):
    """One logical step ID is sufficient to find the exact engine receipt in history."""
    if not isinstance(receipt, dict) or receipt.get("status") not in ("submitted", "confirmed"):
        return receipt
    short = {k: v for k, v in receipt.items() if k not in ("elapsed_ms", "commandId")}
    if short.get("status") and short.get("state") == short["status"]:
        del short["state"]
    if short.get("events") == []:
        del short["events"]
    if isinstance(short.get("settled"), list):
        short["settled"] = [
            {k: v for k, v in row.items() if k != "id" or v != receipt.get("commandId")}
            if isinstance(row, dict)
            else row
            for row in short["settled"]
        ]
    return short


def for_actor(packet, wire_state=None):
    """Keep full evidence on disk. Deduplicate cross-channel text and empty fields on the wire."""
    out = {
        k: v for k, v in packet.items() if k in ("now", "step", "following") or v not in (None, [], {})
    }
    if wire_state is not None:
        out["now"] = wire_state(packet["now"])
    for group, key in (("outcomes", "result"), ("waitingForObservation", "receipt")):
        if group in out:
            out[group] = [
                {
                    k: (brief_receipt(v) if k == key else v)
                    for k, v in row.items()
                    if not (k == "expectation" and v is None)
                }
                for row in out[group]
            ]
    # Use the recent lines verbatim, but avoid 4 sets of epoch values and a second
    # copy of the same speech via the player's audio receipt.
    recent = packet.get("speechToAudience", [])
    if recent:
        now = packet.get("sampledAt")
        out["speechToAudience"] = [
            dict(
                step=r["step"],
                text=r["text"],
                **({"ageMs": round(1000 * (now - r["at"]))} if now and r.get("at") else {}),
            )
            for r in recent
        ]
        player = packet.get("playback")
        if player and any(
            player.get("step") == s["step"] and player.get("text") == s["text"] for s in recent
        ):
            out["playback"] = {k: v for k, v in player.items() if k != "text"}
    # The unabridged HUD list is already in the same packet.
    if packet.get("hud") and "hud" in packet.get("transitions", {}):
        out["transitions"] = {k: v for k, v in packet["transitions"].items() if k != "hud"}
    return out


class Loop:
    def __init__(
        self,
        rt,
        actor,
        root,
        intro,
        tools,
        log,
        eyes=None,
        camera=None,
        voice=None,
        *,
        evidence=None,
        transition=attribution,
        wire_state=None,
        advisor=None,
    ):
        self.rt, self.actor, self.root, self.intro = rt, actor, root, intro
        self.tools, self.log, self.eyes, self.camera, self.voice = tools, log, eyes, camera, voice
        self.previous, self.step, self.cursor, self.plan = None, 0, 0, None
        self.evidence, self.transition = evidence, transition
        self.wire_state = wire_state
        self.advisor = advisor
        self.additional_events = set()
        self.said, self.receipts, self.extras = [], set(), []
        self.inspect = True
        self.errors = 0
        self.milestone = None
        self.follow_version = 0
        self.last_decision_sec = self.last_wait_sec = None
        self.plan_since = None
        self.observed_cursor = None
        self.seen_signals = ()
        self.full_observation = False

    def defer(self, function, *args):
        if hasattr(self.log, "later"):
            self.log.later(function, *args)
        else:
            function(*args)

    def received(self, sample, completed=None):
        landed = []
        if completed is None:
            with self.rt.cv:
                completed = [j for j in self.rt.by_id.values() if j.finished.is_set()]
        for job in completed:
            if job.key in self.receipts or job.key.startswith("view/"):
                continue
            if sample.tick <= job.last_known_tick:
                continue
            obs = self.transition(job.origin.world, sample.world, job.receipt)
            landed.append(
                {
                    "id": job.key,
                    "method": job.request["method"],
                    "result": job.receipt,
                    "expectation": job.request.get("expectation"),
                    "laterObservation": obs,
                }
            )
        return landed

    def source(self):
        path = self.root / "播报状态.json"
        try:
            return json.loads(path.read_text("utf8"))
        except (ValueError, OSError):
            return None

    def pending(self):
        with self.rt.cv:
            jobs = list(self.rt.pending) + ([self.rt.active] if self.rt.active else [])
            return [
                {"id": j.key, "request": j.request, "active": j == self.rt.active,
                 **({"accepted": len(j.execution.results), "requested": len(j.plan.pieces)}
                    if j.execution.results else {})}
                for j in jobs
                if not j.key.startswith("view/")
            ]

    def begin_cycle(self, sample):
        self.step += 1
        self.log("cycles", {"step": self.step, "at": time.time(), "frame": sample.tick})

    def prepare_packet(self, packet, sample):
        """Optional scoped view of the same evidence, before wire encoding."""
        return packet

    def need_image(self, suggested):
        return suggested

    def work_snapshot(self, sample):
        """Read work state without acknowledging it, including on a mid-turn update."""
        # Capture membership once, without holding up the writer during a screenshot
        # or attribution. A work item cannot fall between the two snapshots.
        with self.rt.cv:
            completed = [
                j for j in self.rt.by_id.values() if j.finished.is_set() and j.key not in self.receipts
            ]
            outstanding = self.pending()
            progress = self.rt.progress.snapshot(sample)
            if self.rt.latest and self.rt.latest.tick != sample.tick:
                progress["workFrame"] = self.rt.latest.tick
        msgs = self.received(sample, completed)
        presented = self.receipts.union(row["id"] for row in msgs)
        waiting = [
            {"id": j.key, "receipt": j.receipt}
            for j in completed
            if j.key not in presented and not j.key.startswith("view/")
        ]
        return progress, outstanding, msgs, waiting, presented

    def compose(self, sample, cursor):
        self.observed_cursor = cursor
        events = self.rt.events[self.cursor : cursor]
        self.seen_signals = events
        data = self.tools.state(sample, None if self.full_observation else self.previous)
        if self.evidence:
            data.update(self.evidence(events))
        progress, outstanding, msgs, waiting, presented = self.work_snapshot(sample)
        if self.milestone:
            name, start = self.milestone
            progress["milestone"] = {"name": name, "ageSec": round(max(0, sample.clock - start), 2)}
        if self.previous:
            progress["sinceObservationSec"] = round(max(0, sample.clock - self.previous.clock), 2)
        if self.plan_since is not None:
            progress["samePlanSec"] = round(max(0, sample.clock - self.plan_since), 2)
        if self.last_decision_sec is not None:
            progress["previousDecisionSec"] = self.last_decision_sec
        if self.last_wait_sec is not None:
            progress["previousWaitSec"] = self.last_wait_sec
        self.inflight = (cursor, presented)
        notices = [e for e in events if e["kind"] == "hud"]
        change = EventWindow().add(events)
        vision = (
            self.inspect
            or notices
            or (not self.advisor and any(x["kind"] == "contact" for x in events))
            or any(
                x["method"] == "look" or x["result"]["status"] in ("not-sent", "rejected", "partial")
                for x in msgs
            )
        )
        vision = self.need_image(vision)
        picture = self.eyes.save(self.step, sample) if self.eyes and vision else None
        broadcast = self.voice.context() if self.voice and hasattr(self.voice, "context") else None
        packet = {
            "step": self.step,
            "sampledAt": round(sample.at, 3),
            "progress": progress,
            "plan": self.plan,
            "now": data,
            "transitions": change,
            "hud": notices,
            "outcomes": msgs,
            "outstanding": outstanding,
            "waitingForObservation": waiting,
            "toolsReturned": list(self.extras),
            "speechToAudience": self.said[-4:] if broadcast is None else broadcast["heard"],
            "playback": self.source() if broadcast is None else broadcast["current"],
        }
        if broadcast is not None:
            packet["unspoken"] = broadcast["pending"]
            packet["speechReview"] = broadcast["review"]
            self.reviewed = [v["step"] for v in broadcast["review"]]
        if picture:
            packet["pictureFrame"] = picture["frame"]
        commands = [e["message"] for e in events if e["kind"]=="viewer-command"]
        if commands:
            packet["viewerCommands"] = commands
        if self.camera:
            packet["following"] = self.camera.ids
        paths = [picture["path"]] if picture else []
        packet = self.prepare_packet(packet, sample)
        if campaign := getattr(self.tools, "campaign_memory", None):
            campaign.attach(packet.get("role","front"),sample,packet)
        if principles := getattr(self.tools, "principles", None):
            principles.attach(packet.get("role", "solo") if getattr(principles, "study", None)
                              else packet.get("role", "front"), sample, packet)
        if self.advisor:
            # The advisory thread must see a self-contained snapshot even if
            # a sidebar or other fact was omitted from the incremental update.
            summary = for_actor({**packet, "now": self.tools.state(sample, None)}, self.wire_state)
            self.advisor.observe(sample, self.step, summary, paths)
            report = self.advisor.current(sample)
            responses = self.advisor.responses(sample)
            self.advice_ids = [v["requestId"] for v in responses]
            other = [v for v in responses if not report or v["requestId"] != report["requestId"]]
            if other:
                packet["strategyReplies"] = other
            if report:
                packet["strategy"] = report
        self.mission_delta(packet)
        hint = self.reply_format()
        if hint:
            packet["replyFormat"] = hint
        self.defer(self.log, "inputs", {"at": time.time(), "input": packet, "image": picture})
        self.inspect = bool(vision and not picture)
        wire = compact(for_actor(packet, self.wire_state))
        # Freeze exactly what was sent. The engine and advisors keep their full state.
        self.anchor = json.loads(wire) if getattr(self.rt, "incremental_updates", False) else None
        return wire, paths

    def mission_delta(self, packet):
        """Actor conversations persist. Only send unchanged detail once per conversation.

        The advisor has already received the complete immutable snapshot.
        A new conversation or resumed controller always starts with full detail.
        """
        data = packet.get("mission")
        if not data:
            return
        last = getattr(self, "mission_before", {})
        brief = dict(data)
        for field in ("stage", "unresolved", "offscreen", "totals", "last", "change",
                      "sites", "objective", "objectiveObserved", "reconsider"):
            if field in data and last.get(field) == data[field]:
                brief.pop(field)
            elif field in ("sites", "objective", "objectiveObserved", "reconsider") and field in last and field not in data:
                brief[field] = [] if field == "sites" else None
        if "resources" in data:
            now, old = data["resources"], last.get("resources", {})
            # now.cash and now.production already carry cash and current queues.
            delta = {k: now[k] for k in ("offered","roster") if now[k] != old.get(k)}
            if delta:
                brief["resources"] = delta
            else:
                brief.pop("resources")
        self.mission_before = data
        packet["mission"] = brief

    def updates(self, origin, cursor, *, kinds=None, owns_progress=None, fast=()):
        """Fresh facts only. Normal delivery still owns the acknowledged cursor."""
        if kinds is None:
            kinds = getattr(self.tools, "interrupts", ())
        progress_kinds = {"arrived", "progress-changed"} if owns_progress else set()
        kinds = set(kinds) | progress_kinds
        signals = SceneSignals(
            self.rt.events[self.cursor : cursor], kinds, getattr(self.tools, "continuous_signals", ())
        )
        # Coalesce repeated hits on the same subject, not a new kind or subject.
        fast = set(fast) - kinds
        covered = getattr(self, "covered_signal", None)
        sent = set()
        step = self.step
        self.additional_events = set()

        def poll():
            nonlocal cursor
            latest, stop = self.rt.snapshot()
            if self.rt.end.is_set() or not latest or latest.session != origin.session:
                return None
            # A second event may wake the actor before its own action finishes.
            # Do not interrupt a different actor's decision or start an extra turn.
            delta = signals.feed(
                e for e in self.rt.events[cursor:stop]
                if e["kind"] not in progress_kinds or owns_progress(e.get("key"))
            )
            urgent = []
            for event in self.rt.events[cursor:stop] if fast else ():
                if event["kind"] in fast and not passive_roster_event(event) and not (covered and covered(event)):
                    keys = {(event["kind"], str(uid)) for uid in event.get("ids") or (None,)}
                    if keys - sent:
                        urgent.append(event)
                        sent.update(keys)
            if urgent:
                delta = sorted([*delta, *urgent], key=lambda e: e["index"])
            cursor = stop
            if not delta or latest.world.get("terminal"):
                return None
            # Delivery is not proof the model saw or retained the update.
            # Do not delta-encode future observations against a stale base.
            self.full_observation = True
            self.additional_events.update(e["index"] for e in delta)
            packet = {
                "step": step,
                "now": self.tools.state(latest, None),
                "transitions": EventWindow().add(delta),
                "updatedAt": latest.at,
            }
            hud = [e for e in delta if e["kind"] == "hud"]
            if hud:
                packet["hud"] = hud
            progress = [e for e in delta if e["kind"] in progress_kinds]
            if progress:
                packet["progressEvents"] = progress
            packet = self.prepare_supplement(packet, latest)
            if campaign := getattr(self.tools, "campaign_memory", None):
                campaign.attach(packet.get("role","front"),latest,packet)
            if "observedThrough" in packet:
                # A supplemental report supersedes the advisor's snapshot.
                # It cannot advance the controller's own write authority.
                packet["observedThrough"] = stop
            if getattr(self.advisor, "evidence", None):
                # Same step, newer facts. Use a complete snapshot and never
                # attach the previous camera's screenshot or start a new turn.
                report = for_actor({**packet, "now": self.tools.state(latest, None)}, self.wire_state)
                self.advisor.observe(latest, step, report, supplement=True)
            hint = self.reply_format()
            if hint:
                packet["replyFormat"] = hint
            wire = for_actor(packet, self.wire_state)
            if anchor := getattr(self, "anchor", None):
                brief = game_updates.update(anchor, wire, getattr(self.tools, "wire_tables", ()))
                self.defer(self.log, "wire-updates", dict(step=step, frame=latest.tick,
                           base=anchor["now"].get("frame"), fullChars=len(compact(wire)),
                           sentChars=len(compact(brief)), incremental=brief is not wire))
                return brief
            return wire

        return poll

    def prepare_supplement(self, packet, sample):
        if getattr(self, "anchor", None):
            progress, outstanding, outcomes, waiting, _ = self.work_snapshot(sample)
            packet.update(progress=progress, outcomes=outcomes, outstanding=outstanding, waitingForObservation=waiting)
        return packet

    def wait_for_change(self, cursor, seconds, kinds):
        _, signals = self.rt.wait(cursor, seconds, kinds)
        return next((e["kind"] for e in signals if e["kind"] in kinds), None)

    def interrupts(self, wait):
        return getattr(self.tools, "interrupts", ()) if self.advisor else ()

    def _ask(self, payload, paths=(), effort="low", phase="play", emit=None, updates=None):
        start = time.monotonic()
        ok = False
        try:
            if updates is not None and hasattr(self.actor, "stream_updates"):
                response = self.actor.stream_updates(payload, paths, effort, emit, updates)
            elif emit is not None and hasattr(self.actor, "stream"):
                response = self.actor.stream(payload, paths, effort, emit)
            else:
                response = self.actor.run(payload, paths, effort)
            ok = True
            return response
        finally:
            elapsed = time.monotonic() - start
            self.log(
                "decisions",
                {
                    "at": time.time(),
                    "step": self.step,
                    "phase": phase,
                    "elapsed": round(elapsed, 3),
                    "effort": effort,
                    "ok": ok,
                    "thread": self.actor.thread,
                    "tokens": getattr(getattr(self.actor, "actor", self.actor), "last_tokens", None),
                },
            )

    def speak(self, answer, sample, jobs=(), cursor=None, *, closing=False):
        line = answer.get("say")
        if not isinstance(line, str) or not line.strip():
            return
        event = answer.get("eventIndex")
        anchor = sample.at
        if (
            type(event) is int
            and cursor is not None
            and (0 < event <= cursor or event in self.additional_events)
        ):
            signal = self.rt.events[event - 1]
            anchor = signal.get("seen", signal["at"])
        else:
            event = None
        data = {
            "step": self.step,
            "at": time.time(),
            "frame": sample.tick,
            "text": line.strip(),
            "session": sample.session,
            "sampleAt": sample.at,
            "eventAt": anchor,
            "eventIndex": event,
            "scope": "reflection" if closing or answer.get("speechMode") == "reflection" else "scene",
            "urgent": answer.get("urgent") is True,
            "validForMs": answer.get("validForMs"),
            "closing": closing,
            "whileVisible": list(map(str, answer.get("whileVisible") or [])),
        }
        if "focusIds" in answer:
            data["focusIds"] = list(map(str, answer.get("focusIds") or []))
        if event is not None and isinstance(signal.get("ids"), (list, tuple)) and signal["ids"]:
            data["eventIds"] = list(map(str, signal["ids"][:8]))
        self.defer(self.log, "现场原话", data)
        self.said.append(data)
        if self.voice and hasattr(self.voice, "offer"):
            self.voice.offer(data, sample, jobs)
        elif self.voice:
            self.voice.submit(self.step, line.strip(), sample.session, answer.get("whileVisible") or [])

    def executable_steps(self, steps):
        """Compile only explicit work. A prose plan never produces a command."""
        supported = getattr(self.tools, "supported_events", None)
        for item in steps:
            if "branch" in item and (not isinstance(item["branch"], str) or not item["branch"].strip()
                                     or not item.get("when") or not item.get("react")):
                raise ValueError("branch needs a name and a guarded reaction")
            if item.keys() & {"membersFrom", "locate"}:
                validate = getattr(self.rt.driver, "validate_extensions", None)
                if not validate:
                    raise ValueError("adapter does not support action extensions")
                validate(item)
            if item.keys() & {"subject", "subjects", "test", "afterMs", "event"}:
                raise ValueError("predicate outside when")
            if item.keys() & {"afterArrival", "afterObservation", "cancelOn", "arrivalRadius", "routeTail"}:
                raise ValueError("reserved continuation fields")
            if "react" in item and (type(item["react"]) is not bool or (
                    item["react"] and not item.get("membersFrom") and not (item.get("when") or {}).keys() - {"afterMs"})):
                raise ValueError("react requires a state or event condition in when")
            stop = item.get("stopOn", [])
            if not isinstance(stop, list) or not all(
                isinstance(k, str) and k and (not supported or k in supported) for k in stop
            ):
                raise ValueError("unknown stopOn event")
        expand = getattr(self.tools, "expand_steps", None)
        if expand:
            steps = expand(steps)
        result = []
        previous = None
        for raw in steps:
            item = dict(raw)
            if "branch" in item and (not isinstance(item["branch"], str) or not item["branch"].strip()
                                     or not item.get("react") or not item.get("when")):
                raise ValueError("invalid expanded branch")
            after = item.get("after")
            if item["method"] in {
                "monitor", "wait", "speak", "observe", "screen", "consult", "guide",
                "recall", "map", "history", "manual",
            }:
                if item.get("react") or item.get("when", {}).keys() & {"test", "subject", "subjects"}:
                    raise ValueError("reaction can only guard a queued operation")
                if after in {"arrived", "observed"} or item.get("stopOn"):
                    raise ValueError("only queued actions have continuation conditions")
                result.append(item)
                continue
            if "stopOn" in item:
                item["cancelOn"] = list(dict.fromkeys([*item.get("cancelOn", ()), *item.pop("stopOn")]))
            if after in {"observed", "arrived"}:
                if not previous:
                    raise ValueError("continuation requires a previous action")
                if after == "observed":
                    rule = item.get("when") or {}
                    if not rule.keys() - {"afterMs"} and not item.get("membersFrom"):
                        raise ValueError("observed needs a state or event condition")
                    item["afterObservation"] = True
                else:
                    travel = getattr(self.rt.driver, "travel", None)
                    movement = travel(previous)[1] if travel else None
                    if movement is None:
                        raise ValueError("previous action has no observable arrival")
                    # Native adapters can check the same predicate in their final
                    # fresh preflight, after the runtime hands off the job.
                    condition = getattr(self.rt.driver, "arrival_condition", None)
                    if condition:
                        item["when"] = condition(movement, item.get("when", {}))
                    item["afterArrival"] = True
                item["after"] = "previous"
            rule = item.get("when") or {}
            game_conditions.check_write_events(item)
            if "event" in rule:
                event = rule["event"]
                if not isinstance(event, str) or not event.strip() or (supported and event not in supported):
                    raise ValueError("unknown condition event")
            if "afterMs" in rule:
                delay = rule["afterMs"]
                if type(delay) not in (int, float) or not 0 <= delay < float("inf"):
                    raise ValueError("invalid condition delay")
            game_conditions.validate_rule(rule, self.rt.driver)
            validate = getattr(self.rt.driver, "validate_condition", None)
            if rule and validate:
                legacy = game_conditions.adapter_rule(rule)
                if legacy:
                    validate(legacy)
            result.append(item)
            previous = item
        return result

    def issue(self, answer, sample):
        if answer.keys() & {"delegate", "revoke", "tasks"} and not getattr(getattr(self, "board", None), "delegation", None):
            raise ValueError("Local delegation is unavailable")
        steps = self.executable_steps(answer.get("steps") or [])
        with self.rt.cv:
            self.rt.check_current(sample, self.observed_cursor)
            for pos, item in enumerate(steps):
                if "membersFrom" in item:
                    if not pos or item.get("after") != "previous" or not item.get("afterObservation"):
                        raise ValueError("membersFrom needs an observed predecessor")
                    source = self.rt.by_id.get(item["membersFrom"])
                    if not source or not source.receipt or source.receipt.get("status") not in ("submitted", "confirmed"):
                        raise ValueError("membersFrom requires a submitted receipt")
                    eligible = getattr(self.rt.driver, "current_member_source", None)
                    if eligible and not eligible(source, self.rt.by_id.values()):
                        raise ValueError("membersFrom is no longer current")
                    steps[pos] = self.rt.driver.bind_members(item, steps[pos-1], source, sample)
                    self.validate_binding(steps[pos])
                if item["method"] in ("wait", "monitor") and getattr(self, "watch", None):
                    self.watch.validate(item.get("params", {}))
            if getattr(self, "watch", None):
                self.watch.validate(answer.get("wait") or {})
                self.validate_binding_list(steps)
            viewer = None
            if answer.get("respondTo") is not None:
                seen = self.rt.viewer_messages.get(answer["respondTo"])
                if not seen or self.observed_cursor is None or seen[0] > self.observed_cursor:
                    raise ValueError("Unknown viewer command")
                viewer = seen[1]
            return self.queue_steps(answer, steps, sample, viewer)

    def validate_binding(self, item):
        """A team rechecks the complete scope after substituting public member IDs."""

    def validate_binding_list(self, steps):
        """Complete expanded list, before any cancellation, camera change or enqueue."""

    def queue_steps(self, answer, steps, sample, viewer):
        if "milestone" in answer:
            name = answer["milestone"].strip()
            if not name:
                self.milestone = None
            elif not self.milestone or self.milestone[0] != name:
                self.milestone = name, sample.clock
        if answer.get("cancel"):
            self.rt.cancel(set(map(str, answer["cancel"])))
        if answer.get("plan") is not None:
            if answer["plan"] != self.plan or self.plan_since is None:
                self.plan_since = sample.clock if answer["plan"] else None
            self.plan = answer["plan"]
        order = []
        wait = answer.get("wait") or {}
        queries = []

        locators = set()
        if self.camera:
            if not viewer and getattr(self.camera, "projection", None):
                writes = getattr(self.camera.projection, "LOCATED_WRITES", ())
                locators = operational_views(steps, self.step, writes=writes)
            manual = any(n not in locators and manual_pan(x) and not x.get("when") and not x.get("after")
                         for n, x in enumerate(steps, 1))
            if "follow" in answer:
                self.follow_version += 1
                self.camera.change(answer["follow"] or [])
                if manual and answer["follow"] and getattr(self.camera, "projection", None):
                    self.camera.keep_manual()
            elif manual:
                self.follow_version += 1
                self.camera.change([])
        prior = None
        for n, step in enumerate(steps, 1):
            method, params = step["method"], step.get("params", {})
            if method in ("monitor", "wait"):
                wait = params
                continue
            if method in ("speak", "observe"):
                continue
            if method == "screen":
                self.inspect = True
                continue
            if method in ("consult", "guide", "recall", "map", "history", "manual"):
                queries.append(step)
                continue
            item = dict(step)
            if prior and item.get("after") == "previous":
                item["after"] = prior
            key = f"{self.step}.{n}"
            job = self.rt.enqueue(key, item, sample, observed_cursor=self.observed_cursor, viewer=viewer)
            if self.camera and n not in locators and manual_pan(item):
                deferred = item.get("when") or item.get("after")
                renew = getattr(self.camera, "projection", None)

                def release(version=self.follow_version, keep="follow" in answer or not deferred):
                    # A newer follow request may arrive while the driver is writing.
                    if version == self.follow_version:
                        if keep:
                            self.camera.keep_manual()
                        else:
                            # Only a new actor intention invalidates callbacks.
                            # Later shots in this batch still own their hold.
                            self.camera.change([])
                if renew or (deferred and "follow" not in answer):
                    job.release_follow = release
            order.append(job)
            prior = key
        return order, wait, queries

    def align_observation(self, order):
        """Let an explicit, immediate view request reach the next model input.

        A receipt with a visible game tick is a lower bound on the frame
        requested by the actor. It is not itself an observation. Never
        serialize unrelated moves, poll a future condition, or hold the writer.
        """
        wants_view = getattr(self.tools, "observe_result", None)
        if not self.advisor or not wants_view or self.rt.end.is_set():
            return
        job = next(
            (
                j
                for j in reversed(order)
                if not j.request.get("when") and not j.request.get("after") and wants_view(j.request)
            ),
            None,
        )
        if job is None:
            return
        urgent = getattr(self.tools, "break_observation", ())
        rt = self.rt
        budget = min(1.0, 3 * rt.interval)
        with rt.cv:
            while not rt.end.is_set() and rt.latest.session == job.origin.session:
                left = budget - (rt.clock() - job.queued)
                if left <= 0 or any(e["kind"] in urgent for e in rt.events[job.cursor :]):
                    break
                if job.finished.is_set():
                    receipt = job.receipt or {}
                    tick = receipt.get("frame")
                    if (
                        receipt.get("status") != "confirmed"
                        or not isinstance(tick, int)
                        or rt.latest.tick >= tick
                    ):
                        break
                if not rt.cv.wait(timeout=left):
                    break

    def act(self, answer, sample, cursor, *, released=None, spoken=False):
        if self.rt.end.is_set():
            return
        order, wait, queries = released if released is not None else self.issue(answer, sample)
        if not spoken:
            self.speak(answer, sample, order, cursor)
        for question in queries:
            if self.rt.end.is_set():
                break
            tool = question["method"]
            params = question.get("params", {})
            if tool in ("consult", "guide") and (tool == "consult" or self.tools.guide):
                if self.advisor:
                    state = self.advisor.ask(question, self.step)
                    self.extras.append({"tool": tool, "request": params, "status": state})
                    continue
                query = str(params.get("question", ""))
                task = (
                    "你刚选择查攻略。自行搜索可核对的公开游戏资料，给简短依据和来源。"
                    if tool == "guide"
                    else "你刚选择复查局势。根据这局已经看到的事实、地图和行动回执，给自己一条可核对的简短建议。"
                )
                report = self._ask(
                    task
                    + "这是只读查询，不下令、不播报。问题为 "
                    + query
                    + "\n当前现场 "
                    + compact(self.tools.state(self.rt.latest, None)),
                    effort="medium" if tool == "guide" else "high",
                    phase=tool,
                )
            else:
                report = self.tools.query(tool, params, self.rt.latest)
                if tool == "recall" and params.get("topic") == "study":
                    tracker = getattr(getattr(self.tools, "principles", None), "note_reading", None)
                    if tracker:
                        tracker(getattr(getattr(self, "role", None), "name", "solo"), report)
            item = {"tool": tool, "request": params, "answer": report}
            self.log("queries", dict(at=time.time(), step=self.step, **item))
            self.extras.append(item)
        if self.rt.end.is_set():
            return
        # Never wait for individual acknowledgements here. The writer's dependency
        # checks remain mandatory. Outstanding commands stay visible to the next turn.
        fresh = self.rt.latest
        actual = [{"id": j.key, "receipt": j.receipt or {"status": "pending"}} for j in order]
        entry = {
            "step": self.step,
            "at": time.time(),
            "thread": self.actor.thread,
            "before": sample.world,
            "choice": answer,
            "receipt": actual,
            "after": fresh.world,
        }
        self.defer(self.log, "本局回执", entry)
        self.defer(self.tools.record, self.step, answer, actual, sample, fresh)
        print(
            f"{self.step} f{sample.tick}->{fresh.tick}",
            [s["method"] for s in answer.get("steps") or []],
            [a["receipt"]["status"] for a in actual],
            answer.get("say", ""),
            flush=True,
        )
        self.align_observation(order)
        if self.extras or self.rt.end.is_set():
            return
        self.last_wait_sec = None
        if getattr(self, "watch", None):
            # A missed frame or screen:true asks for an image on the *next*
            # observation. Only the explicit query tool requests one now.
            if answer.get("screen") is True:
                self.inspect = True
            if not any(step["method"] == "screen" for step in answer.get("steps", [])):
                self.watch.sleep(wait, cursor, order)
            return
        if wait:
            events = wait.get("stopOn") or list(self.tools.wake)
            known = getattr(self.tools, "supported_events", None)
            if known and (unknown := set(events) - known):
                self.extras.append({"unsupportedWaitEvents": sorted(unknown), "available": sorted(known)})
                return
            urgent = set(events) | {"result", "read-error", "hud", "advice", "viewer-command"}
            urgent.update(self.interrupts(wait))
            seconds = float(wait.get("durationMs", 6000)) / 1000
            started = self.rt.clock()
            wake = self.wait_for_change(cursor, seconds, urgent)
            self.last_wait_sec = round(self.rt.clock() - started, 3)
            self.defer(self.log,"waits",dict(step=self.step, requestedSec=seconds,
                                           actualSec=self.last_wait_sec, at=time.time(),
                                           wake=wake or ("end" if self.rt.end.is_set() else "timeout")))
        elif not order and not self.inspect:
            self.rt.wait(cursor, 2.5, set(self.tools.wake) | {"advice","viewer-command"})
        elif order and fresh.tick == sample.tick:
            # No busy-loop on games with a faster actor than the observation feed.
            with self.rt.cv:
                self.rt.cv.wait_for(
                    lambda: (
                        self.rt.latest.tick > fresh.tick
                        or self.rt.end.is_set()
                        or any(e["kind"] in self.tools.wake for e in self.rt.events[cursor:])
                    ),
                    timeout=self.rt.interval,
                )

    def reply_format(self):
        return PLAY_FORMAT

    def read_choice(self, text):
        choice = parse_choice(text, play=bool(self.reply_format()))
        if not getattr(self.tools, "camera_follow_step", False):
            return choice
        # An explicitly independent trailing camera setting has no command ID.
        # Do not renumber other steps, strip a condition, or change permissions.
        steps = choice.get("steps") or []
        for i, item in enumerate(steps):
            if item["method"] != "follow":
                continue
            params = item.get("params", {})
            ids = params.get("units")
            if (
                "follow" in choice or i != len(steps) - 1
                or set(item) != {"method", "params"} or set(params) != {"units"}
                or not isinstance(ids, list)
                or not all(type(uid) is int or (isinstance(uid, str) and uid.strip()) for uid in ids)
            ):
                raise ValueError("Ambiguous follow step. Use a single top-level follow array.")
            if choice.get("method") == "follow":
                choice.pop("method")
                choice.pop("params")
            choice.update(steps=steps[:-1], follow=ids)
        return choice

    def decide(self, sample, cursor, message, images):
        released = None
        spoken = False

        def commit(kind, packet):
            nonlocal released, spoken
            if self.rt.end.is_set():
                return
            row = {
                "step": self.step,
                "at": time.time(),
                "frame": sample.tick,
                "decision": packet,
                "kind": kind,
            }
            # Persist prior to any side effects. A late or missing tail is never retried.
            self.log("commits", row)
            if kind == "commit":
                released = self.issue(packet, sample)
            else:
                self.speak(packet, sample, cursor=cursor)
                spoken = True

        turn = Turn(self.step, self.read_choice, commit)
        try:
            updates = self.updates(sample, cursor) if self.advisor else None
            text = self._ask(message, images, emit=turn.feed, updates=updates)
            choice = turn.finish(text)
        except (ValueError, RuntimeError, TypeError) as exc:
            if fatal_turn(exc) or (released is None and not spoken):
                raise
            choice = turn.first
            turn.warning = str(exc)
        if turn.warning:
            self.log(
                "errors",
                {"at": time.time(), "step": self.step, "phase": "tail", "error": turn.warning[:200]},
            )
        return choice, released, spoken, ("仅首行有效，已提交部分不要重发。" if turn.warning else None)

    def _visible(self):
        while not self.rt.end.is_set():
            s, _ = self.rt.snapshot()
            if s and not s.world.get("terminal"):
                atomic(
                    self.root / "播放现场.json",
                    {"session": s.session, "frame": s.tick, "visible": self.tools.visibility(s)},
                )
            self.rt.end.wait(0.35)

    def before_observation(self):
        """Subclasses can wait for capacity before freezing the next input."""

    def fresh(self):
        return self.rt.latest is not None and self.rt.clock() - self.rt.latest.clock <= 1.6

    def play(self):
        if self.voice and not hasattr(self.voice, "offer"):
            Thread(target=self._visible, daemon=True).start()
        while not self.rt.end.is_set():
            if not self.fresh():
                self.rt.end.wait(0.05)
                continue
            self.before_observation()
            if self.rt.end.is_set():
                break
            s, cursor = self.rt.snapshot()
            if s.world.get("terminal"):
                break
            if self.rt.clock() - s.clock > 1.6:
                self.rt.end.wait(0.1)
                continue
            self.begin_cycle(s)
            if self.rt.end.is_set():
                break
            if getattr(self, "watch", None):
                self.watch.mark(s, cursor)
            message, images = self.compose(s, cursor)
            if self.step == 1 or self.previous is None:
                message = self.intro + "\n" + message
            try:
                started = self.rt.clock()
                self.full_observation = False
                choice, released, spoken, warning = self.decide(s, cursor, message, images)
                self.last_decision_sec = round(self.rt.clock() - started, 3)
                self.cursor, self.receipts = self.inflight
                if self.advisor:
                    self.advisor.acknowledge(self.advice_ids)
                self.extras = [{"stream": warning}] if warning else []
                if self.voice and hasattr(self.voice, "ack_review"):
                    self.voice.ack_review(self.reviewed)
                self.previous = s
            except InvalidEnvelope as exc:
                # No command crossed the boundary. Keep unacknowledged observations and
                # take another fresh sample rather than sleeping on the invalid reply.
                self.full_observation = True
                warning = dict(step=self.step, status="not-sent", error="invalid-envelope", reason=str(exc))
                self.log("denied", dict(warning, at=time.time()))
                self.extras = [x for x in self.extras if x.get("error") != "invalid-envelope"]
                self.extras.append(warning)
                continue
            except (ValueError, RuntimeError, TypeError) as e:
                self.full_observation = True
                self.errors += 1
                self.log(
                    "errors",
                    {"at": time.time(), "phase": "model", "step": self.step, "error": str(e)[:360]},
                )
                if self.errors >= 3 or fatal_turn(e):
                    raise
                self.extras.append(
                    {
                        "error": "本轮未收到有效完整答复。已发操作以待办和回执为准，不要重发。",
                        "details": str(e)[:130],
                    }
                )
                continue
            self.errors = 0
            if self.rt.end.is_set():
                self.log(
                    "unapplied",
                    {"step": self.step, "at": time.time(), "answer": choice, "reason": "finished"},
                )
                break
            self.log(
                "choices", {"step": self.step, "at": time.time(), "frame": s.tick, "decision": choice}
            )
            try:
                self.act(choice, s, cursor, released=released, spoken=spoken)
            except (ValueError, TypeError, KeyError, IndexError) as exc:
                self.log(
                    "errors",
                    {"at": time.time(), "step": self.step, "phase": "dispatch", "error": str(exc)},
                )
                self.extras.append({"error": str(exc), "note": "以每条回执为准，未提交的动作不算失败。"})

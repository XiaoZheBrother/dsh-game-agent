"""Loopback constrained inference and a read-only attention worker, neither with access to the game."""

from __future__ import annotations

import http.client
import json
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

from game_attention import Edges
from game_local_ballot import attention, authorization
import game_proposal
import game_shadow

OPTIONS = {
    "1": "当前意图可能仍适用",
    "2": "建议复核正在执行的动作或预案",
    "3": "建议先核实对象或视野",
    "4": "无法判断",
}


class LocalChoice:
    """Fixed loopback path, no redirects, no tool-calls or free-form text returned to players."""

    def __init__(self, port, key, timeout=2.5, *, present=None, memory=None):
        if type(port) is not int or not 0 < port < 65536 or not key:
            raise ValueError("expected private local advisory endpoint")
        self.port, self.key, self.timeout = port, key, timeout
        self.present, self.memory = present, memory
        self._ready = threading.Condition()
        self._busy = False
        self._priority = 0

    @contextmanager
    def _slot(self, control, deadline):
        # This lock is private to the model. No game writer or observer takes it.
        # A pending delegation waits for at most the current read-only vote,
        # never for that ballot's remaining rotations.
        with self._ready:
            if control:
                self._priority += 1
            try:
                ok = self._ready.wait_for(
                    lambda: not self._busy and (control or not self._priority),
                    timeout=max(0.0, deadline - time.monotonic()),
                )
                if not ok:
                    raise TimeoutError("local inference slot expired")
                self._busy = True
            finally:
                if control:
                    self._priority -= 1
                    self._ready.notify_all()
        try:
            yield
        finally:
            with self._ready:
                self._busy = False
                self._ready.notify_all()

    def _vote(self, ballot, packet, *, control):
        recalls = self.memory.recall(packet, control=control) if self.memory is not None else ()
        deadline = time.monotonic() + self.timeout

        def pick(*args):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("ballot deadline")
            return self._pick(*args, timeout=remaining)

        def readonly(*args):
            with self._slot(False, deadline):
                return pick(*args)

        if control:
            with self._slot(True, deadline):
                value = ballot.balanced(pick, recalls)
        else:
            value = ballot.balanced(readonly, recalls)
        if time.monotonic() > deadline:
            raise TimeoutError("ballot deadline")
        return value

    def __call__(self, packet):
        if not packet["candidates"]:
            return "X"
        if "brief" in packet:
            deadline = time.monotonic() + self.timeout
            recalls = self.memory.recall(packet, control=False) if self.memory is not None else ()
            with self._slot(False, deadline):
                def pick(*args):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("advice expired")
                    return self._pick(*args, timeout=remaining)
                value = game_proposal.ask(packet, pick, recalls)
                if time.monotonic() > deadline:
                    raise TimeoutError("advice expired")
                return value
        return self._vote(attention(packet), packet, control=False)

    def choose_authorized(self, packet):
        """A separate closed vocabulary. Neither attention scores nor prose constitute an order."""
        return self._vote(authorization(packet, self.present), packet, control=True)

    def _pick(self, packet, instruction, grammar, allowed, *, timeout=None):
        body = {
            "messages": [
                {"role": "system", "content": instruction},
                {"role": "user", "content": json.dumps(packet, ensure_ascii=False, separators=(",", ":"))},
            ],
            "temperature": 0,
            "stream": False,
            "seed": 1447,
            "max_tokens": 56,
            "cache_prompt": True,
            "chat_template_kwargs": {"enable_thinking": False},
            "grammar": grammar,
        }
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout or self.timeout)
        try:
            conn.request(
                "POST",
                "/v1/chat/completions",
                json.dumps(body, ensure_ascii=False).encode(),
                {"Content-Type": "application/json", "Authorization": "Bearer " + self.key},
            )
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError("advisory endpoint status " + str(response.status))
            value = json.loads(response.read(16384))["choices"][0]["message"]["content"].strip()
            if value in allowed:
                return value
            raise ValueError("invalid attention selection")
        finally:
            conn.close()


@dataclass(frozen=True)
class Question:
    serial: int
    session: str
    frame: int
    at: float
    clock: float
    packet: dict
    topic: str = ""
    urgent: bool = False


class Advisory:
    """One latest question per subject, with bounded lifetimes and a separate inference worker."""

    def __init__(self, choose, adapter, log, ttl=4.0):
        self.choose, self.adapter, self.log = choose, adapter, log
        self.ttl = ttl
        self.cv = threading.Condition()
        self.ranked = None
        self.pending, self.answers, self.versions = {}, {}, {}
        self.considering = None
        self.stop = threading.Event()
        self.serial = 0
        self.workers = []
        self.on_opinion = None
        self.last_observation = None

    def connect(self, read, intentions, ended):
        self.read, self.intentions, self.ended = read, intentions, ended

    def start(self):
        for target in (self.observe, self.model):
            worker = threading.Thread(target=target, daemon=True, name="advisory-" + target.__name__)
            self.workers.append(worker)
            worker.start()

    def close(self):
        self.stop.set()
        with self.cv:
            self.cv.notify_all()
        for worker in self.workers:
            worker.join(4)

    def offer(self, sample, packet, topic="", urgent=False):
        with self.cv:
            self.serial += 1
            replaced = self.pending.pop(topic, None)
            self.answers.pop(topic, None)
            self.versions[topic] = self.serial
            self.pending[topic] = Question(
                self.serial, sample.session, sample.tick, sample.at, sample.clock, packet, topic, urgent
            )
            self.cv.notify()
        if replaced:
            self.log("local-advice", {"id": replaced.serial, "frame": replaced.frame, "status": "coalesced"})

    def invalidate(self, sample):
        with self.cv:
            self.last_observation = sample
            def invalid(job):
                if sample.clock - job.clock > self.ttl or job.session != sample.session:
                    return True
                if brief := job.packet.get("brief"):
                    return (not self.adapter.valid(job.packet["candidates"][brief["for"]], sample)
                            or not self._references_valid(job, sample))
                return False
            if (job := self.considering) and invalid(job) and self.versions.get(job.topic) == job.serial:
                self.versions.pop(job.topic)
            for topic, (job, entry, _) in list(self.answers.items()):
                if invalid(job) or not self.adapter.valid(entry, sample):
                    self.answers.pop(topic)
            for topic, job in list(self.pending.items()):
                if invalid(job):
                    self.pending.pop(topic)
                    self.versions.pop(topic, None)
                    self.log("local-advice", {"id": job.serial, "frame": job.frame, "status": "expired"})

    def _references_valid(self, job, sample):
        return (not hasattr(self.adapter, "references_valid")
                or self.adapter.references_valid(job.packet.get("brief", {}), sample))

    def observe(self):
        cursor = 0
        sample = None
        edges = Edges({"damage"})
        while not self.stop.is_set() and not self.ended():
            latest, end, events = self.read(sample, cursor)
            if latest is None or self.ended() or latest.world.get("terminal"):
                return
            if latest is sample and end == cursor:
                continue
            sample, cursor = latest, end
            try:
                updates = [e for e in events if edges.new(e)]
                ranking, candidates = self.adapter.observe(sample, updates)
                self.invalidate(sample)
                if ranking is not None:
                    with self.cv:
                        self.ranked = sample.session, sample.tick, sample.clock, ranking
                if not candidates:
                    continue
                # Only observations, never the executor or its request objects, cross the model boundary.
                plan = self.intentions(sample)
                if not hasattr(self.adapter, "brief"):
                    self.offer(sample, {"candidates": dict(zip("ABC", candidates)), "plan": plan})
                    continue
                for item in candidates:
                    if item["signal"] == "statistical-priority":
                        continue
                    brief = self.adapter.brief(sample, "A", item)
                    if hasattr(self, "order") and (prior := self.order(sample, item)):
                        brief["scene"]["近令回执_不代表达成"] = prior
                        brief["because"]["order"] = "上次已提交 " + prior["action"] + " #" + prior["key"]
                    packet = {"candidates": {"A": item}, "plan": plan, "brief": brief}
                    self.offer(sample, packet, str(item["id"]), bool(item.get("urgent")))
            except Exception as exc:  # noqa: BLE001 - a failed optional worker cannot stop the game
                self.log(
                    "local-advice",
                    {"status": "observation-error", "frame": sample.tick, "error": type(exc).__name__},
                )

    def model(self):
        while True:
            with self.cv:
                self.cv.wait_for(lambda: self.pending or self.stop.is_set() or self.ended(), timeout=1)
                if self.stop.is_set() or self.ended():
                    return
                if not self.pending:
                    continue
                key = max(self.pending, key=lambda k: (self.pending[k].urgent, self.pending[k].serial))
                self.considering = job = self.pending.pop(key)
            start = time.monotonic()
            row = {
                "id": job.serial,
                "session": job.session,
                "frame": job.frame,
                "sampleAt": job.at,
                "packet": job.packet,
            }
            try:
                if start - job.clock > self.ttl:
                    row.update(status="expired")
                else:
                    answer = self.choose(job.packet)
                    with self.cv:
                        row.update(selected=answer)
                        if hasattr(answer, "audit"):
                            row.update(ballot=answer.audit)
                        if job.serial != self.versions.get(job.topic) or self.stop.is_set() or self.ended():
                            row.update(status="superseded")
                        elif time.monotonic() - job.clock > self.ttl:
                            row.update(status="expired")
                        elif answer == "X":
                            row.update(status="abstain")
                        else:
                            entry = job.packet["candidates"][answer[0]]
                            detail = getattr(answer, "audit", {}).get("proposal")
                            if detail:
                                suggestion = detail["suggest"]
                                row["proposal"] = detail
                            else:
                                suggestion = OPTIONS[answer[1]]
                            self.answers[job.topic] = job, entry, detail or suggestion
                            row.update(status="suggestion", subject=entry["id"], suggestion=suggestion)
            except Exception as exc:  # noqa: BLE001 - a failed optional worker cannot stop the game
                row.update(status="failed", error=type(exc).__name__)
            finally:
                with self.cv:
                    view = self.last_observation
                    self.considering = None
                    if self.versions.get(job.topic) == job.serial:
                        self.versions.pop(job.topic)
            finished = time.monotonic()
            timing = dict(row, at=time.time(), elapsedMs=round(1000 * (finished - start), 2),
                          fromSampleMs=round(1000 * (finished - job.clock), 2))
            if timing["status"] == "suggestion" and timing.get("proposal"):
                timing["shadow"] = game_shadow.simulation(timing, view, self.adapter)
            self.log("local-advice", timing)
            if self.on_opinion:
                self.on_opinion(timing)

    def current(self, sample):
        with self.cv:
            ranking, replies = self.ranked, list(self.answers.values())
        result = {}
        if ranking:
            session, frame, clock, candidates = ranking
            if session == sample.session and frame <= sample.tick and 0 <= sample.clock - clock <= 1.5:
                result["rankOnly"] = [c["id"] for c in candidates if self.adapter.valid(c, sample)]
        live = []
        for job, entry, suggestion in sorted(replies, key=lambda v:(v[0].urgent, v[0].serial), reverse=True):
            age = time.monotonic() - job.clock
            if (
                job.session == sample.session
                and job.frame <= sample.tick
                and job.clock <= sample.clock
                and 0 <= age <= self.ttl
                and self.adapter.valid(entry, sample)
                and self._references_valid(job, sample)
            ):
                if isinstance(suggestion, dict) and hasattr(self, "order"):
                    recorded = job.packet["brief"]["scene"].get("近令回执_不代表达成")
                    if self.order(sample, entry) != recorded:
                        continue
                opinion = {
                    "id": job.serial,
                    "subject": entry["id"],
                    "sourceFrame": job.frame,
                    "ageMs": round(age * 1000),
                    "suggestion": suggestion,
                }
                if isinstance(suggestion, dict):
                    if not self.adapter.proposal_valid(entry, sample, suggestion):
                        continue
                    opinion.update(suggestion, suggestion=suggestion["suggest"])
                live.append(opinion)
        if live:
            result["opinionOnly"] = live[0]
            if len(live) > 1:
                # The consumer bounds its payload *after* checking which
                # live opinions were already delivered to this role.
                result["otherOpinions"] = live[1:]
        return {k: v for k, v in result.items() if v}

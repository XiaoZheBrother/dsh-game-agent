"""Optional presentation worker. No game command, strategy or model call lives here."""

import asyncio
import json
import queue
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from game_realtime import atomic, compact
from game_session_log import read_stream

FAILED = {"not-sent", "rejected", "unknown", "partial", "failed", "cancelled"}
# A last-resort age check, not a cadence. Visible targets and operation
# receipts invalidate a stale line immediately, even inside this grace window.
DEFAULT_SCENE_MS = 12000


def audible(item):
    return {"step": item["step"], "at": item["started"], "text": item["text"]}


@dataclass
class Take:
    data: dict
    jobs: tuple
    subjects: set[str]
    state: str = "queued"
    audio: bool = False
    started: float | None = None
    rendered: threading.Event = field(default_factory=threading.Event)
    sample: object = None

    def valid_until(self, scene_ms=DEFAULT_SCENE_MS):
        if self.data["closing"] or self.data["scope"] != "scene":
            return float("inf")
        return self.data["eventAt"] + (self.data.get("validForMs") or scene_ms) / 1000

    def issue(self, sample, visible, ended, *, now=None, scene_ms=DEFAULT_SCENE_MS):
        """Describe a loss of support. A missing subject is not a death notice."""
        row = self.data
        if sample.session != row["session"]:
            return {"reason": "different-session"}
        if row["closing"]:
            return None if ended and sample.world.get("terminal") else {"reason": "unconfirmed-result"}
        if ended or sample.world.get("terminal"):
            return {"reason": "ended"}
        required = set(row["whileVisible"])
        if row["scope"] == "scene":
            required.update(self.subjects)
        missing = sorted(required - visible)
        receipts = [
            {"id": j.key, "status": j.receipt.get("status"), "reason": j.receipt.get("reason")}
            for j in self.jobs
            if j.finished.is_set()
        ]
        failed = [r for r in receipts if r["status"] in FAILED]
        # One irrelevant miss in a batch does not by itself disprove the whole scene.
        if missing or (row["scope"] == "scene" and failed and len(failed) == len(self.jobs)):
            return {
                "reason": "left-view" if missing else "operation-changed",
                "missing": missing,
                "receipts": receipts,
            }
        observed = max(sample.at, now if now is not None else sample.at)
        if observed >= self.valid_until(scene_ms):
            return {
                "reason": "scene-aged",
                "ageMs": round(1000 * (observed - row["eventAt"])),
                "receipts": receipts,
            }
        return None


def synthesize(text):
    # LiveChat's TTS is independent of the actor, and never writes to its session.
    from live_pilot_chat import LiveChat

    voice = LiveChat(None, None)
    response = asyncio.run(voice.render_text(text))
    if not response.get("audio"):
        raise RuntimeError(response.get("warning", "TTS unavailable"))
    return voice.audio.pop(Path(response["audio"]).name)


class Narration:
    """One scheduler owns the playlist. Game threads only push or read immutable snapshots.

    Bounded ordinary and priority lanes plus an independent closing line. A blocked synthesizer
    never owns the observation/command lock, a recorder, or a file in the game folder.
    """

    def __init__(self, root, rt, tools, render=synthesize, *, scene_ms=DEFAULT_SCENE_MS):
        self.root, self.rt, self.tools, self.render = root, rt, tools, render
        if type(scene_ms) is not int or scene_ms <= 0:
            raise ValueError("scene_ms must be positive")
        self.scene_ms = scene_ms
        self.media = root / "现场配音"
        self.media.mkdir(exist_ok=True)
        trace = self.root / "解说轨迹.jsonl"
        if trace.exists() and trace.stat().st_size:
            with trace.open("rb+") as stream:
                stream.seek(-1, 2)
                if stream.read(1) != b"\n":
                    stream.write(b"\n")
        self.run = uuid.uuid4().hex
        self.inbox = queue.SimpleQueue()
        self.pending = {}
        self.active = {}
        self.review = {}
        self.fault = None
        self.receipt = None
        self.current = None
        self.heard = deque(maxlen=4)
        for item in read_stream(self.root, "播报回执"):
            if (
                item.get("status") in ("played", "subtitle-only")
                and type(item.get("started")) in (int, float)
                and isinstance(item.get("text"), str)
                and type(item.get("step")) is int
            ):
                self.heard.append(audible(item))
        self.snapshot = {"heard": list(self.heard), "review": [], "pending": [], "current": None}
        self.last_render = None
        self.has_player = threading.Event()
        self.closing_done = threading.Event()
        self.closing = False
        self.done = threading.Event()
        self.worker = threading.Thread(target=self._loop, daemon=True, name="game-presentation")
        self.worker.start()

    def context(self):
        return self.snapshot

    def offer(self, data, sample, jobs):
        done = threading.Event()
        self.last_render = done
        self.closing = data["closing"]
        self.inbox.put(("add", (data, sample, tuple(jobs), done)))

    def ack_review(self, steps):
        if steps:
            self.inbox.put(("seen", steps))

    def finish_recording(self, timeout):
        # Called after the native outcome only. Never delay the next observation.
        if self.last_render:
            until = time.monotonic() + timeout
            while not self.done.is_set() and not self.last_render.wait(0.1):
                if time.monotonic() >= until:
                    break
            if self.closing and self.has_player.is_set():
                while (
                    not self.done.is_set() and time.monotonic() < until and not self.closing_done.wait(0.1)
                ):
                    pass

    def close(self):
        self.inbox.put(("stop", None))
        self.worker.join(3)
        if self.worker.is_alive():
            raise RuntimeError("Presentation scheduler did not stop")
        if self.fault:
            raise RuntimeError("Presentation stopped") from self.fault

    def _log(self, take, event, **fields):
        row = {**take.data, "run": self.run, "recordedAt": time.time(), "stage": event, **fields}
        with (self.root / "解说轨迹.jsonl").open("a", encoding="utf8") as f:
            f.write(compact(row) + "\n")

    def _render(self, take, priority):
        try:
            result = self.render(take.data["text"])
            message = None
        except Exception as exc:  # noqa: BLE001 - isolate provider errors from gameplay
            result = None
            message = type(exc).__name__
        self.inbox.put(("audio", (take, priority, result, message)))

    def _hold(self, take, reason, sample):
        row = take.data
        n = row["step"]
        note = {
            "step": n,
            "text": row["text"],
            "eventIndex": row["eventIndex"],
            "frame": row["frame"],
            "checkedFrame": sample.tick,
            **reason,
        }
        self._log(take, "held", check=note)
        if reason["reason"] not in ("ended", "different-session", "unconfirmed-result"):
            self.review[n] = note
        self.pending.pop(n, None)
        take.rendered.set()
        if row["closing"]:
            self.closing_done.set()

    def _camera(self, take, status):
        # Only an actual playback acknowledgement owns an on-air cue. A
        # synthesized, held or subtitle-only line never commandeers a shot.
        callback = getattr(self.rt, "camera_cue", None)
        if callback and status != "starting" and (status != "playing" or take.audio):
            try:
                callback(take.data, take.sample, take.subjects, status)
            except Exception as exc:  # A bad projection must not interrupt playback.
                self._log(take, "camera-error", error=type(exc).__name__)

    def _read_player(self):
        try:
            ack = json.loads((self.root / "播报状态.json").read_text("utf8"))
        except (OSError, ValueError):
            return
        if ack.get("run") != self.run or ack == self.receipt:
            return
        self.receipt = ack
        n = ack.get("step")
        take = self.pending.get(n)
        if not take or ack.get("session") != take.data["session"]:
            return
        status = ack.get("status")
        self.has_player.set()
        self._log(take, "device", status=status, started=ack.get("started"))
        self._camera(take, status)
        if status in ("starting", "playing"):
            self.review.pop(n, None)
            take.state = "playing"
            take.started = ack.get("started")
            self.current = {
                "step": n,
                "text": take.data["text"],
                "status": status,
                "started": take.started,
                "at": time.time(),
            }
            return
        if status in ("played", "subtitle-only") and ack.get("started") is not None:
            self.heard.append(audible({**take.data, "started": ack["started"]}))
            self.pending.pop(n)
            take.rendered.set()
            if take.data["closing"]:
                self.closing_done.set()
        else:
            self._hold(take, {"reason": "playback-interrupted"}, self.rt.latest)
        if self.current and self.current["step"] == n:
            self.current = None

    def _receive(self, op, payload):
        if op == "seen":
            for step in payload:
                self.review.pop(step, None)
        elif op == "add":
            data, sample, jobs, done = payload
            subjects = getattr(self.tools, "speech_subjects", lambda *a: ())(sample, jobs)
            self.pending[data["step"]] = take = Take(data, jobs, set(map(str, subjects)), rendered=done,
                                                    sample=sample)
            self._log(take, "intent", subjects=sorted(take.subjects), linked=[j.key for j in jobs])
        elif op == "audio":
            take, priority, audio, message = payload
            self.active.pop(priority)
            n = take.data["step"]
            if self.pending.get(n) is not take:
                return
            if audio:
                (self.media / f"{n}.mp3").write_bytes(audio)
            take.state = "ready"
            take.audio = bool(audio)
            self._log(take, "rendered", audio=take.audio, error=message)

    def _refresh(self):
        # A decoder that has just prepared a line can request an immediate fresh lease.
        # Read the ticket *before* sampling, so a ticket never acknowledges an older check.
        request = None
        if self.showing:
            try:
                request = json.loads((self.root / "播报预检.json").read_text("utf8"))
            except (OSError, ValueError):
                pass
        self._read_player()
        sample = self.rt.latest
        if not sample:
            return
        visible = set(map(str, self.tools.visibility(sample)))
        ended = self.rt.end.is_set()
        for take in list(self.pending.values()):
            if take.state == "playing":
                continue
            issue = take.issue(sample, visible, ended, now=time.time(), scene_ms=self.scene_ms)
            if issue:
                self._hold(take, issue, sample)
        # Only a newer, still-valid priority reaction supersedes an unstarted scene.
        priority = max(
            (n for n, t in self.pending.items() if t.data["urgent"] or t.data["closing"]), default=-1
        )
        for n, take in list(self.pending.items()):
            if n < priority and take.state != "playing" and take.data["scope"] == "scene":
                self._hold(take, {"reason": "superseded", "by": priority}, sample)
        ordered = sorted(
            self.pending.values(),
            key=lambda t: (not (t.data["urgent"] or t.data["closing"]), t.data["step"]),
        )
        for take in ordered:
            options = (
                ("closing",)
                if take.data["closing"]
                else ("urgent", "urgent-spare")
                if take.data["urgent"]
                else ("normal", "normal-spare")
            )
            lane = next((slot for slot in options if slot not in self.active), None)
            # Keep the spare for work already superseded or held while the synthesizer drains.
            if any(
                s in self.active and self.pending.get(self.active[s].data["step"]) is self.active[s]
                for s in options
            ):
                continue
            if take.state == "queued" and lane:
                take.state = "rendering"
                self.active[lane] = take
                threading.Thread(
                    target=self._render, args=(take, lane), daemon=True, name="game-voice"
                ).start()
        offer = None
        if ordered and ordered[0].state == "ready" and not self.current:
            take = ordered[0]
            offer = {**take.data, "audio": take.audio}
        now = time.time()
        # The player also validates this generation and deadline immediately before play().
        until = now + 10 if ended else min(now + 0.65, sample.at + 1.6)
        ticket = None
        if offer:
            until = min(until, ordered[0].valid_until(self.scene_ms))
            if (
                isinstance(request, dict)
                and request.get("run") == self.run
                and request.get("session") == sample.session
                and request.get("step") == offer["step"]
            ):
                ticket = request.get("ticket")
        header = {
            "version": 2,
            "run": self.run,
            "session": sample.session,
            "frame": sample.tick,
            "sampledAt": sample.at,
            "validUntil": until,
            "terminal": ended,
            "recheck": not ended,
            "ticket": ticket,
            "offer": offer,
        }
        if self.showing or offer or self.initial:
            atomic(self.root / "播放现场.json", header)
            if offer and until > now and not ordered[0].rendered.is_set():
                self._log(ordered[0], "offered", frameNow=sample.tick)
                ordered[0].rendered.set()
            self.initial = False
        self.showing = bool(offer)
        self.snapshot = {
            "heard": list(self.heard),
            "review": list(self.review.values()),
            "pending": [
                {"step": t.data["step"], "text": t.data["text"]} for t in ordered if t.state != "playing"
            ],
            "current": self.current,
        }

    def _loop(self):
        self.showing = False
        self.initial = True
        try:
            while True:
                try:
                    op, payload = self.inbox.get(timeout=0.06 if self.pending or self.initial else 0.3)
                except queue.Empty:
                    if self.pending or self.initial or self.showing:
                        self._refresh()
                    continue
                if op == "stop":
                    break
                self._receive(op, payload)
                self._refresh()
        except Exception as exc:  # noqa: BLE001 - report thread failure to the owner at shutdown
            self.fault = exc
            self.snapshot = {**self.snapshot, "current": {"status": "offline", "error": type(exc).__name__}}
        finally:
            self.done.set()

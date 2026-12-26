"""Optional image/HUD and focus tracking. Neither blocks the observation loop."""

import io
import queue
import re
import threading
import time
import uuid
from collections import deque

from game_framing import Cue, Framing, speech_subjects


def new_reading(text, at, recent):
    """A number, negation or objective may differ by only one character."""
    key = "".join(text.split())
    return key not in recent or at - recent[key] >= 20


class PlayerEyes:
    def __init__(self, runtime, capture, folder, log, ocr=False, region=(0, 0, 0.83, 0.22)):
        self.runtime, self.capture, self.root, self.log = runtime, capture, folder, log
        self.root.mkdir(parents=True, exist_ok=True)
        self.images = deque(maxlen=12)
        self.jobs = queue.Queue(1)
        self.region = region
        self.ocr = ocr
        self.workers = []
        self.recent = {}
        self.latest = None
        self.lastfail = 0

    def start(self):
        for job in [self.scan, self.read] if self.ocr else [self.scan]:
            t = threading.Thread(target=job, daemon=True)
            t.start()
            self.workers.append(t)

    def stop(self):
        for t in self.workers:
            t.join(timeout=6)

    def scan(self):
        while not self.runtime.end.is_set():
            origin = self.runtime.latest
            if origin is None:
                self.runtime.end.wait(0.08)
                continue
            start = time.monotonic()
            try:
                data = self.capture()
                sample = self.runtime.latest
                if sample.session != origin.session or sample.world.get("terminal"):
                    return
                item = (sample.tick, time.time(), data, sample.world.get("viewport"))
                self.images.append(item)
                self.latest = item
                self.log(
                    "vision",
                    {
                        "at": item[1],
                        "frame": sample.tick,
                        "bytes": len(data),
                        "ms": round((time.monotonic() - start) * 1000),
                    },
                )
                if self.ocr:
                    if self.jobs.full():
                        try:
                            self.jobs.get_nowait()
                        except queue.Empty:
                            pass
                    self.jobs.put_nowait(item)
            except (OSError, ValueError, KeyError, RuntimeError, TypeError) as e:
                if start - self.lastfail > 8:
                    self.log("vision", {"at": time.time(), "error": str(e)[:200]})
                    self.lastfail = start
            self.runtime.end.wait(max(0.02, 0.48 - (time.monotonic() - start)))

    def save(self, step, sample):
        item = self.latest
        if not item or time.time() - item[1] > 2 or item[3] != sample.world.get("viewport"):
            return None
        tick, at, raw, _ = item
        suffix = "png" if raw.startswith(b"\x89PNG") else "jpg"
        fn = self.root / f"{step:04}-{tick}.{suffix}"
        fn.write_bytes(raw)
        return {"path": str(fn), "at": at, "frame": tick}

    def read(self):
        try:
            import numpy as np
            from PIL import Image
            from rapidocr_onnxruntime import RapidOCR

            engine = RapidOCR(intra_op_num_threads=1, inter_op_num_threads=1)
        except Exception as e:  # noqa: BLE001 - report optional third-party OCR load failures
            self.log("vision", {"at": time.time(), "ocrUnavailable": str(e)})
            return
        while not self.runtime.end.is_set():
            try:
                tick, at, data, _ = self.jobs.get(timeout=0.3)
            except queue.Empty:
                continue
            try:
                img = Image.open(io.BytesIO(data))
                w, h = img.size
                region = img.crop(tuple(round(k * v) for k, v in zip(self.region, (w, h, w, h)))).convert(
                    "RGB"
                )
                lines, _ = engine(np.asarray(region)[:, :, ::-1], use_cls=False)
                evidence = []
                for bbox, line, confidence in lines or []:
                    text = "".join(line.split())
                    if (
                        confidence < 0.73
                        or len(text) < 3
                        or not re.search(r"[\u3400-\u9fff]|[a-zA-Z]{4}", text)
                    ):
                        continue
                    if not new_reading(text, at, self.recent):
                        continue
                    self.recent[text] = at
                    evidence.append({"text": line, "confidence": round(confidence, 3)})
                if evidence:
                    f = self.root / f"hud-{tick}.png"
                    region.save(f)
                    self.runtime.emit("hud", tick=tick, seen=at, lines=evidence, source=f.name)
                self.recent = {s: t for s, t in self.recent.items() if at - t < 25}
            except Exception as e:  # noqa: BLE001 - the OCR engine can raise its own exception types
                self.log("vision", {"at": time.time(), "ocrError": str(e)[:120]})


class Follow:
    """The actor selects whom to follow. Camera commands share the single writer."""

    def __init__(self, runtime, focus, threshold=5, *, projection=None):
        self.projection = projection
        self.version = 0
        self.hold = 0.0
        self.track_after = 0.0
        self.group = self.processed = self.director = None
        self.cue = None
        if projection:
            runtime.camera_cue = self.heard
        self.runtime, self.focus, self.threshold = runtime, focus, threshold
        self.ids = []
        self.last = None
        self.count = 0
        self.run = uuid.uuid4().hex
        self.thread = threading.Thread(target=self._run, daemon=True)
        # A follow change and the rest of the actor's decision share one lock.
        self.lock = runtime.cv

    def change(self, ids):
        with self.lock:
            self.version += 1
            self.hold = self.runtime.clock() + 6.0
            self.ids = list(map(str, ids))
            self.track_after = 0.0
            self.last = None
            jobs = list(self.runtime.pending) + [self.runtime.active]
            self.runtime.cancel([j.key for j in jobs if j and j.key.startswith("view/")])

    def keep_manual(self):
        # In one answer the actor can request a shot and specify whom to
        # follow afterwards. Do not immediately override the manual shot.
        self.hold = self.track_after = self.runtime.clock() + 6.

    def heard(self, data, sample, subjects, status):
        """Resolve subjects outside the writer lock, then replace one audio cue."""
        rt = self.runtime
        new = None
        if status == "playing" and sample and sample.session == data["session"]:
            ids, source = speech_subjects(self.projection, data, sample.world, subjects)
            if ids:
                new = Cue(sample.session, data["step"], rt.clock(), ids, source)
        with self.lock:
            if status != "playing" and (not self.cue or
                    (self.cue.session, self.cue.step) != (data["session"], data["step"])):
                return
            if self.cue is new:
                return
            self.cue = new
            # The helper may already have registered its native cancellation
            # marker. An early cut must not yank the camera after the line.
            if rt.active and rt.active.key.startswith("view/auto/"):
                rt.cancel([rt.active.key], reason="camera cue changed")

    def _live(self, session):
        # Safety fuse for a disconnected audio device. Normal end/interruption
        # receipts terminate the hint, never the age of the original image.
        cue = self.cue
        if cue and cue.session == session and self.runtime.clock() - cue.start < 25:
            return cue

    def direct(self):
        rt = self.runtime
        with self.lock:
            state, _ = rt.snapshot()
            if (
                not state
                or self.ids
                or rt.end.is_set()
                or state.world.get("terminal")
                or rt.clock() < self.hold
                or rt.clock() - state.clock > max(0.8, rt.interval * 3)
            ):
                return
            version = self.version
            revision = rt.view_revision
        # Projection and scoring must not hold the reader/decision lock.
        key = state.session, version
        if self.group != key:
            self.group, self.director, self.processed = key, Framing(), None
            self.previous_pan = None
        cue = self._live(state.session)
        if (state.tick, cue) == self.processed:
            return
        self.processed = (state.tick, cue)
        scene = self.projection.scene(state.world)
        if not scene:
            return
        ids = cue.ids if cue else ()
        visible_points = getattr(self.projection, "visible_points", None)
        points = visible_points(state.world, ids) if ids and visible_points else {}
        hold = False
        if ids and cue.source == "on-screen":
            # A name match may stabilize an existing shot, never search the map.
            hold = bool(points)
            ids = ()
        if self.previous_pan:
            previous = self.previous_pan[2]
            if (previous.receipt or {}).get("status") in {"submitted", "confirmed"}:
                self.director.committed(previous.queued)
        shot = self.director.choose(scene, state.clock, ids, landmarks=points)
        if not shot or hold:
            return
        anchor = self.projection.anchor(shot.center)
        if not anchor:
            return
        # The map edge can clamp a pan. Do not keep sending the same
        # accepted destination if the actual viewport did not change.
        if self.previous_pan:
            old_anchor, old_center, previous, previous_revision = self.previous_pan
            if (
                old_anchor == anchor
                and old_center == scene.center
                and previous_revision == revision
                and (previous.receipt or {}).get("status") in {"submitted", "confirmed"}
            ):
                return
        with self.lock:
            if (
                self.version != version
                or self._live(state.session) is not cue
                or rt.clock() < self.hold
                or rt.end.is_set()
                or rt.active
                or rt.latest is not state
                or rt.camera_reserved()
            ):
                return
            self.count += 1
            job = rt.enqueue(
                f"view/auto/{self.run}/{self.count}",
                {"method": "look", "params": {"cell": anchor}, "expiresMs": 250},
                state,
            )
            job.view_valid = lambda: (version == self.version and self._live(state.session) is cue
                                      and rt.clock() >= self.hold)
            self.previous_pan = anchor, scene.center, job, revision
        rt.log(
            "framing",
            {
                "at": state.at,
                "tick": state.tick,
                "key": job.key,
                "reason": shot.reason,
                "subject": shot.subject,
                "center": scene.center,
                "aim": shot.center,
                **({"speechStep": cue.step, "source": cue.source, "ids": ids}
                   if cue and shot.reason == "commentary" else {}),
            },
        )

    def track(self):
        """A chosen subject owns framing, never priority over a player's order."""
        rt = self.runtime
        with self.lock:
            state = rt.latest
            if (not state or not self.ids or rt.end.is_set() or rt.clock() < self.track_after
                    or state.world.get("terminal") or rt.clock()-state.clock > max(.8, rt.interval*3)):
                return
            ids, version, last, revision = self.ids, self.version, self.last, rt.view_revision
        # Geometry can be adapter-dependent. Keep it off the writer lock.
        anchor = self.focus(ids, state.world)
        if anchor is None:
            return
        vp = state.world.get("viewport")
        if last:
            old, previous_view, job, previous_revision = last
            accepted = (job.receipt or {}).get("status") in {"submitted", "confirmed"}
            if accepted and max(abs(anchor[k] - old[k]) for k in anchor) < self.threshold:
                if not self.projection or (vp == previous_view and revision == previous_revision):
                    return
                displaced = getattr(self.projection, "displaced", None)
                if not displaced or not displaced(state.world, anchor):
                    return
        with self.lock:
            if (self.version != version or rt.end.is_set() or rt.latest is not state or rt.active
                    or rt.clock() < self.track_after or rt.camera_reserved()):
                return
            self.count += 1
            job = rt.enqueue(
                f"view/{self.run}/{self.count}",
                {"method": "look", "params": {"cell": anchor}, "expiresMs": 700},
                state,
            )
            job.view_valid = lambda: version == self.version and rt.clock() >= self.track_after
            self.last = anchor, vp, job, revision

    def _run(self):
        while not self.runtime.end.wait(0.2 if self.projection and not self.ids else 0.4):
            try:
                if self.ids:
                    self.track()
                elif self.projection:
                    self.direct()
            except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
                self.runtime.log("vision", {"at": time.time(), "framingError": str(exc)[:120]})

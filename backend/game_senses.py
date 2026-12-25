"""Optional image/HUD and focus tracking. Neither blocks the observation loop."""

import io
import queue
import re
import threading
import time
import uuid
from collections import deque

from game_framing import Framing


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
            self.last = None
            jobs = list(self.runtime.pending) + [self.runtime.active]
            self.runtime.cancel([j.key for j in jobs if j and j.key.startswith("view/")])

    def heard(self, sample, ids):
        # Immutable latest-only hint. No parsing the commentary for orders.
        self.cue = (sample.session, sample.clock, tuple(ids))

    def direct(self):
        rt = self.runtime
        with self.lock:
            state, _ = rt.snapshot()
            if (
                not state
                or self.ids
                or state.world.get("terminal")
                or rt.clock() < self.hold
                or rt.clock() - state.clock > max(0.8, rt.interval * 3)
            ):
                return
            version = self.version
        # Projection and scoring must not hold the reader/decision lock.
        key = state.session, version
        if self.group != key:
            self.group, self.director, self.processed = key, Framing(), None
            self.previous_pan = None
        if state.tick == self.processed:
            return
        self.processed = state.tick
        scene = self.projection.scene(state.world)
        if not scene:
            return
        cue = self.cue
        ids = cue[2] if cue and cue[0] == state.session and 0 <= state.clock - cue[1] < 3 else ()
        shot = self.director.choose(scene, state.clock, ids)
        if not shot:
            return
        anchor = self.projection.anchor(shot.center)
        if not anchor:
            return
        # The map edge can clamp a pan. Do not keep sending the same
        # accepted destination if the actual viewport did not change.
        if self.previous_pan:
            old_anchor, old_center, previous = self.previous_pan
            if (
                old_anchor == anchor
                and old_center == scene.center
                and (previous.receipt or {}).get("status") in {"submitted", "confirmed"}
            ):
                return
        with self.lock:
            if (
                self.version != version
                or rt.end.is_set()
                or rt.active
                or rt.latest is not state
                or any(j.key.startswith("view/") or not j.request.get("when") for j in rt.pending)
            ):
                return
            self.count += 1
            job = rt.enqueue(
                f"view/auto/{self.run}/{self.count}",
                {"method": "look", "params": {"cell": anchor}, "expiresMs": 250},
                state,
            )
            self.previous_pan = anchor, scene.center, job
            self.director.committed(state.clock)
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
            },
        )

    def _run(self):
        while not self.runtime.end.wait(0.2 if self.projection and not self.ids else 0.4):
            if self.projection and not self.ids:
                try:
                    self.direct()
                except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
                    self.runtime.log("vision", {"at": time.time(), "framingError": str(exc)[:120]})
                continue
            with self.lock:
                rt = self.runtime
                state, _ = rt.snapshot()
                if not state or not self.ids or state.world.get("terminal"):
                    continue
                anchor = self.focus(self.ids, state.world)
                if anchor is None or (
                    self.last and max(abs(anchor[k] - self.last[k]) for k in anchor) < self.threshold
                ):
                    continue
                with rt.cv:
                    if rt.active or any(job.key.startswith("view/") for job in rt.pending):
                        continue
                self.count += 1
                try:
                    rt.enqueue(
                        f"view/{self.run}/{self.count}",
                        {"method": "look", "params": {"cell": anchor}, "expiresMs": 700},
                        state,
                    )
                except ValueError:
                    return
                self.last = anchor

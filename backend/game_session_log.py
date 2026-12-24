"""Durable per-activity evidence, separate from everyday tasks."""

import gzip
import json
import queue
import threading
import time
import warnings
from collections import Counter
from contextlib import ExitStack
from itertools import pairwise

from game_realtime import check_journal, compact, patch, restore


class SessionLog:
    def __init__(self, root, index):
        self.root, self.index = root, index
        # A process can be lost before gzip writes its footer. Never append a
        # recovered playthrough to a potentially unreadable prior member.
        path = root / "observations.jsonl.gz"
        if path.exists():
            path = root / f"observations.resume-{time.time_ns()}.jsonl.gz"
        self.stack = ExitStack()
        self.raw = self.stack.enter_context(
            gzip.open(path, "xt", encoding="utf8", compresslevel=2)  # noqa: SIM115 - closed by ExitStack
        )
        self.lock = threading.Lock()
        self.count = 0
        self.prev = None
        self.files = {}
        self.stream_locks = {}
        self.deferred = queue.SimpleQueue()
        self.failure = None
        self.worker = threading.Thread(target=self._save, name="game-evidence", daemon=True)
        self.worker.start()

    def later(self, function, *args):
        """Only immutable presentation/evidence copies. Write-ahead action logs stay synchronous."""
        self.deferred.put((function, args))

    def drain(self):
        """Wait for already enqueued evidence before computing post-game statistics."""
        done = threading.Event()
        self.later(done.set)
        while not done.wait(0.5):
            if not self.worker.is_alive():
                raise RuntimeError("Evidence worker stopped before draining")

    def _save(self):
        while (task := self.deferred.get()) is not None:
            function, args = task
            try:
                function(*args)
            except Exception as exc:  # noqa: BLE001 - surface worker failures after safe session shutdown
                if self.failure is None:
                    self.failure = exc

    def __call__(self, stream, row):
        with self.lock:
            if stream not in self.files:
                path = self.root / (stream + ".jsonl")
                if path.exists() and path.stat().st_size:
                    with path.open("rb") as test:
                        test.seek(-1, 2)
                        has_newline = test.read(1) == b"\n"
                    if not has_newline:
                        # Only append after a complete record. Keep a torn write intact for review.
                        read_stream(self.root, stream)
                        with path.open("ab") as f:
                            f.write(b"\n")
                self.files[stream] = self.stack.enter_context(path.open("a", encoding="utf8"))
                self.stream_locks[stream] = threading.Lock()
            f = self.files[stream]
            stream_lock = self.stream_locks[stream]
        with stream_lock:
            f.write(compact(row) + "\n")
            f.flush()

    def sample(self, sample):
        current = self.index(sample.world)
        data = patch(self.prev if self.count % 200 else None, current)
        self.raw.write(compact({"at": sample.at, "frame": sample.tick, "delta": data}) + "\n")
        if self.count % 10 == 0:
            self.raw.flush()
        self.prev = current
        self.count += 1

    def seal_samples(self):
        """After the last observer stops, commit even a short gzip tail before in-process replay."""
        self.drain()
        self.raw.close()
        if self.failure:
            raise RuntimeError("Evidence archive incomplete") from self.failure

    def close(self):
        self.deferred.put(None)
        self.worker.join()
        self.stack.close()
        if self.failure:
            raise RuntimeError("Evidence archive incomplete") from self.failure


def read_samples(path, *, on_truncated=None, on_part=None):
    parts = [path]
    if path.name == "observations.jsonl.gz":
        parts += sorted(path.parent.glob("observations.resume-*.jsonl.gz"))
    for part in parts:
        if on_part:
            on_part(part)
        try:
            yield from _read_samples(part)
        except EOFError:
            if not on_truncated:
                raise
            on_truncated(part)
        except gzip.BadGzipFile:
            if not on_truncated or part.stat().st_size != 1 or part.read_bytes() != b"\x1f":
                raise
            on_truncated(part)


def _read_samples(path):
    previous = None
    with gzip.open(path, "rt", encoding="utf8") as f:
        for line in f:
            entry = json.loads(line)
            previous = restore(previous, entry.pop("delta"))
            yield entry, previous


_AUXILIARY = frozenset({"inputs", "现场原话", "解说轨迹", "播报回执", "本局回执", "vision"})


def read_stream(root, name):
    path = root / (name + ".jsonl")
    if not path.exists():
        return []
    rows = []
    with path.open("rb") as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line.decode("utf-8-sig"))
                if name in _AUXILIARY and not isinstance(row, dict):
                    raise ValueError("Expected an auxiliary record")
                rows.append(row)
            except (UnicodeError, ValueError):
                # An interrupted caption or screen archive never authorizes a
                # retry. Preserve its bytes; be strict for action journals.
                if name not in _AUXILIARY:
                    raise
                warnings.warn(
                    f"Skipping incomplete presentation evidence {path.name}:{n}",
                    RuntimeWarning,
                    stacklevel=2,
                )
    return rows


def settle_interrupted(journal, log):
    """Only retire actions we know never reached preflight. Never re-execute."""
    check_journal(journal)
    last = {row["key"]: row for row in journal}
    for key, row in last.items():
        if row["status"] == "queued":
            log(
                "dispatch",
                {
                    "key": key,
                    "at": time.time(),
                    "status": "closed",
                    "receipt": {"status": "not-sent", "reason": "interrupted before preflight"},
                },
            )


def past_actions(root):
    actions = {}
    for entry in read_stream(root, "dispatch"):
        key = entry["key"]
        if key.startswith("view/"):
            continue
        if entry["status"] == "queued":
            actions[key] = {"id": key, "request": entry["request"], "origin": entry["origin"]}
        elif entry["status"] == "closed":
            actions[key]["result"] = entry["receipt"]
    return list(actions.values())


def step_history(root, step):
    # A sealed first line may already have been acted on when a stream breaks.
    choice = next((v for v in read_stream(root, "choices") if v["step"] == step), None)
    if not choice:
        choice = next((v for v in read_stream(root, "commits") if v["step"] == step), None)
    original = next((v for v in read_stream(root, "本局回执") if v["step"] == step), None)
    if not original and not choice:
        return {"error": "no original receipt for this step"}
    return {
        "step": step,
        "choice": original["choice"] if original else choice["decision"],
        "outcomes": [
            v
            for v in read_stream(root, "dispatch")
            if v["key"].startswith(str(step) + ".") and v["status"] == "closed"
        ],
        "startFrame": original["before"]["frame"] if original else choice["frame"],
        "nextFrame": original["after"].get("frame") if original else None,
    }


def restore_context(loop, journal, *, role=None):
    """Return unconsumed evidence to the same actor, never to the writer."""
    root = loop.root
    settle_interrupted(journal, loop.log)
    by_step = {
        v["step"]: v for name in ("commits", "choices") for v in read_stream(root, name)
        if role is None or v.get("role") == role
    }
    choices = [by_step[k] for k in sorted(by_step)]
    accepted = {item["step"] for item in choices}
    loop.step = max([0, *accepted, *(row["step"] for row in read_stream(root, "cycles"))])
    # In a crew only the playback owner carries speech, through its own
    # acknowledged voice.context(). Intent is not evidence of playback.
    loop.said = [] if role is not None else read_stream(root, "现场原话")
    loop.plan = next(
        (
            item["decision"]["plan"]
            for item in reversed(choices)
            if item["decision"].get("plan") is not None
        ),
        None,
    )
    delivered = set()
    for entry in read_stream(root, "inputs"):
        if role is not None and entry.get("role") != role:
            continue
        packet = entry["input"]
        if packet["step"] not in accepted:
            continue
        delivered.update(outcome["id"] for outcome in packet.get("outcomes", []))
        for item in packet.get("toolsReturned", []):
            delivered.update(row["id"] for row in item.get("recoveredReceipts", []))
    loop.extras = [
        {
            "resume": "继续本局。恢复前未发出的待办已取消，已提交的操作不会自动重放。请按当前现场判断。",
            "recoveredReceipts": [item for item in past_actions(root) if item["id"] not in delivered],
        }
    ]


def quantiles(numbers):
    a = sorted(numbers)
    if not a:
        return None

    def interval(q):
        index = (len(a) - 1) * q
        k = int(index)
        return round(a[k] + (a[min(k + 1, len(a) - 1)] - a[k]) * (index - k), 3)

    return {"n": len(a), "median": interval(0.5), "p90": interval(0.90), "maximum": round(a[-1], 3)}


def spacing(group):
    return quantiles([b["at"] - a["at"] for a, b in pairwise(group)])


def request_timing(root):
    """Queueing, server wait and actual model completion have distinct clocks."""
    grouped = {}
    prefixes = {""}
    for suffix in ("admission.jsonl", "turn-signals.jsonl"):
        prefixes.update(p.name.removesuffix(suffix) for p in root.glob("*-" + suffix))
    for prefix in sorted(prefixes):
        for source in ("admission", "turn-signals"):
            for row in read_stream(root, prefix + source):
                role = row.get("role", prefix.rstrip("-") or "player")
                grouped.setdefault(role, []).append(row)
    return {
        role: {
            "localQueueSec": quantiles(r["queuedMs"]/1000 for r in rows if "queuedMs" in r),
            "priorityQueueSec": quantiles(r["queuedMs"]/1000 for r in rows if r.get("priority")),
            "answerStartSec": quantiles(
                r["elapsedMs"]/1000 for r in rows if r.get("event") == "answer-start"
            ),
            "providerNotices": dict(Counter(
                str(r.get("httpStatus") or "unknown") for r in rows if r.get("event") == "provider-error"
            )),
            "turnsReporting429": len({r["turn"] for r in rows if r.get("httpStatus") == 429}),
        }
        for role, rows in grouped.items()
    }


def summarize(root):
    timings = read_stream(root, "timing")
    decisions = read_stream(root, "decisions")
    cycles = read_stream(root, "cycles")
    ops = read_stream(root, "dispatch")
    sends = read_stream(root, "native")
    checks = [o for o in ops if o["status"] == "checking" and not o["key"].startswith("view/")]
    queued = {o["key"]: o["at"] for o in ops if o["status"] == "queued"}
    turns = read_stream(root, "turns")
    closed = [o for o in ops if o["status"] == "closed" and not o["key"].startswith("view/")]
    auto = [o for o in ops if o["status"] == "closed" and o["key"].startswith("view/")]
    ready = [e for e in read_stream(root, "events") if e.get("kind") == "hud"]
    wait = [v["elapsed"] for v in decisions if v.get("phase") == "play" and v.get("ok")]
    written = [v for v in sends if v["phase"] == "send"]
    active = [v for v in written if v["params"]["action"] != "camera"]
    receipts = {v["commandId"]: v["at"] for v in sends if v["phase"] == "settled"}
    # First queued action is an intent, not a native acknowledgement. Show the
    # clocks separately so faster thinking cannot be mistaken for faster execution.
    started = {v["step"]: v["at"] for v in cycles}
    finished = {v["step"]: v["at"] for v in decisions if v.get("phase") == "play" and v.get("ok")}
    first = {}
    for key, when in queued.items():
        prefix = key.partition(".")[0]
        if prefix.isdecimal():
            first.setdefault(int(prefix), when)
    commits = {row["step"] for row in read_stream(root, "commits") if row["kind"] == "commit"}
    voice = read_stream(root, "解说轨迹")
    onset = [row for row in voice if row.get("stage") == "offered" and not row.get("closing")]
    consulting = read_stream(root, "strategy")
    strategy_turns = read_stream(root, "strategy-turns")
    pauses = read_stream(root, "waits")
    arrivals = {row["key"]:row["at"] for row in read_stream(root, "events")
                if row.get("kind") == "arrived" and "key" in row}
    follows = {row["key"]:row["request"]["after"] for row in ops
               if row.get("status") == "queued" and row.get("request",{}).get("afterArrival")}
    return {
        "requestTiming": request_timing(root),
        "explicitWaitSec": quantiles([row["actualSec"] for row in pauses]),
        "wokenBy": dict(Counter(row["wake"] for row in pauses)),
        "observedArrivals": len(arrivals),
        "arrivalToNextCheckSec": quantiles([
            row["at"]-arrivals[follows[row["key"]]] for row in checks
            if follows.get(row["key"]) in arrivals
        ]),
        "strategyModelTurns": dict(Counter(r["model"] for r in strategy_turns)),
        "strategyThreads": sorted({r["thread"] for r in strategy_turns}),
        "strategyResults": dict(Counter(r["status"] for r in consulting)),
        "strategySec": quantiles([r["elapsed"] for r in consulting if r.get("status") == "available"]),
        "liveUpdates": dict(Counter(r["status"] for r in read_stream(root, "steering"))),
        "timedAt": time.time(),
        "threads": sorted({t["thread"] for t in turns}),
        "modelTurns": dict(Counter(t["model"] for t in turns)),
        "observationGapSec": spacing(timings),
        "readMs": quantiles([v["read_ms"] for v in timings]),
        "decisionSec": quantiles(wait),
        "decisionCycleSec": spacing(sorted(cycles, key=lambda row: row["at"])),
        "turnToQueueMs": quantiles([(t - started[k]) * 1000 for k, t in first.items() if k in started]),
        "queueBeforeAnswerMs": quantiles(
            [
                (finished[k] - t) * 1000
                for k, t in first.items()
                if k in commits and k in finished and finished[k] >= t
            ]
        ),
        "speechToOfferMs": quantiles([(r["recordedAt"] - r["at"]) * 1000 for r in onset]),
        "speechHeld": dict(Counter(r["check"]["reason"] for r in voice if r["stage"] == "held")),
        "startWritingMs": quantiles([v["queue_ms"] for v in checks]),
        "firstOperationReadyToEndMs": quantiles(
            [
                (v["at"] - queued[v["key"]]) * 1000
                for v in closed
                if v["key"].endswith(".1") and v["key"] in queued
            ]
        ),
        "nativeAckMs": quantiles(
            [
                (receipts[v["params"]["commandId"]] - v["at"]) * 1000
                for v in written
                if v["params"]["commandId"] in receipts
            ]
        ),
        "nativeNonCameraGapSec": spacing(active),
        "nativeCommands": len(written),
        "distinctIDs": len({v["params"]["commandId"] for v in written}),
        "automaticLooks": len(auto),
        "outcomes": dict(Counter(v["receipt"]["status"] for v in closed)),
        "hudEvents": len(ready),
        "speech": len(read_stream(root, "现场原话")),
        "webSearches": sum(
            v.get("kind") == "webSearch"
            for name in ("actor-tools", "strategy-actor-tools")
            for v in read_stream(root, name)
        ),
    }

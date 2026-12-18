"""Read-only timing audit for games recording SessionLog journals.

Link command IDs all the way to the native receipt. A decision, a queued
intent and a submitted order have different clocks. Never infer gameplay
success or an agent's motive from those timestamps.
"""

import argparse
import bisect
import json
from collections import Counter, defaultdict
from itertools import pairwise
from pathlib import Path

from game_session_log import quantiles, read_stream, request_timing


def first_actions(cycles, timing, operations, native, *, view_actions=("camera",)):
    """One first, unconditional, accepted input per decision. Ignore camera-only moves."""
    starts = {v["step"]: v for v in cycles}
    samples = defaultdict(list)
    for item in timing:
        samples[item["frame"]].append(item["at"])
    for group in samples.values():
        group.sort()
    requests = {v["key"]: v for v in operations if v["status"] == "queued"}
    sends = {v["params"]["commandId"]: v for v in native if v["phase"] == "send"}
    received = {}
    for row in native:
        if row["phase"] == "settled" and (row.get("result") or {}).get("state") == "submitted":
            received.setdefault(row["commandId"], row["at"])
    first = {}
    for row in operations:
        key = row["key"]
        prefix, dot, _ = key.partition(".")
        if row["status"] != "closed" or not dot or not prefix.isdecimal():
            continue
        step = int(prefix)
        origin = starts.get(step)
        queued = requests.get(key)
        if not origin or not queued or any(queued["request"].get(k) for k in ("when", "after")):
            continue
        available = samples[origin["frame"]]
        pos = bisect.bisect_right(available, origin["at"])
        if pos == 0:
            continue
        stamp = available[pos - 1]
        for entry in row["receipt"].get("settled", ()):
            command = entry.get("id")
            send = sends.get(command)
            ack = received.get(command)
            if not send or ack is None or entry.get("state") != "submitted":
                continue
            params = send["params"]
            action = params["action"]
            if action in view_actions or not (origin["at"] <= queued["at"] <= send["at"] <= ack):
                continue
            if step in first and first[step]["ackAt"] <= ack:
                continue
            check = params.get("observedFrame")
            ticks = check - origin["frame"] if check is not None and check >= origin["frame"] else None
            first[step] = {
                "step": step,
                "role": origin.get("role", "player"),
                "key": key,
                "action": action,
                "id": command,
                "sampleAt": stamp,
                "queuedAt": queued["at"],
                "sendAt": send["at"],
                "ackAt": ack,
                "sampleToAckSec": round(ack - stamp, 4),
                "decisionToAckSec": round(ack - origin["at"], 4),
                "ticksBeforeSend": ticks,
            }
    return [first[k] for k in sorted(first)]


def event_delays(events, inputs, updates):
    """Time from the recorded event to first inclusion, not response causality.

    A batched event window conveys a count and the latest payload of each
    kind. A steer is included only once positively acknowledged by the host.
    """
    by_kind = defaultdict(list)
    # Each restored Runtime restarts its local event index. Relate a packet
    # to the most recent segment on the same clock, never to its predecessor.
    starts = []
    previous = None
    for event in events:
        if previous is None or event["index"] <= previous:
            if starts and starts[-1] >= event["at"]:
                raise ValueError("Ambiguous session event clocks")
            starts.append(event["at"])
        previous = event["index"]
        by_kind[event["kind"]].append(((len(starts), previous), event["at"]))
    times = {kind: [idx for idx, _ in group] for kind, group in by_kind.items()}
    normal, extra = {}, {}

    def include(cols, transitions, stamp):
        segment = bisect.bisect_right(starts, stamp)
        for kind, window in transitions.items():
            if kind not in times:
                continue
            keys = times[kind]
            lo = bisect.bisect_left(keys, (segment, window["first"]))
            hi = bisect.bisect_right(keys, (segment, window["last"]))
            for index, at in by_kind[kind][lo:hi]:
                if stamp >= at:
                    cols[index] = min(cols.get(index, stamp), stamp)

    for row in inputs:
        include(normal, row["input"].get("transitions", {}), row["at"])
    for row in updates:
        if row["status"] == "accepted":
            # Role-local work can straddle another role's event of the same kind.
            exact = row.get("progressEvents", ())
            scoped = {e["kind"] for e in exact}
            include(extra, {k: v for k, v in row.get("transitions", {}).items() if k not in scoped}, row["at"])
            for event in exact:
                index = event["index"]
                include(extra, {event["kind"]: {"first": index, "last": index}}, row["at"])
            # HUD text travels outside the compact transitions map. Count
            # only acknowledged IDs, never all intervening notices.
            for index in row.get("hudEvents", ()):
                if type(index) is int:
                    include(extra, {"hud": {"first": index, "last": index}}, row["at"])
    result = {}
    for kind, group in by_kind.items():
        usual, earliest, advanced = [], [], []
        for index, at in group:
            later, mid = normal.get(index), extra.get(index)
            if later is not None:
                usual.append(later - at)
                if mid is not None and mid < later:
                    advanced.append(later - mid)
            known = [t for t in (later, mid) if t is not None]
            if known:
                earliest.append(min(known) - at)
        result[kind] = {
            "events": len(group),
            "inPacketSec": quantiles(usual),
            "firstIncludedSec": quantiles(earliest),
            "advancedSec": quantiles(advanced),
        }
    return result


def action_clock(rows):
    """Concurrent decisions can complete out of step order. Use native time."""
    times = sorted(r["ackAt"] for r in rows)
    return {
        "count": len(times),
        "sampleToAckSec": quantiles(r["sampleToAckSec"] for r in rows),
        "ackSpacingSec": quantiles(b - a for a, b in pairwise(times)),
        "ticksBeforeSend": quantiles(
            r["ticksBeforeSend"] for r in rows if r["ticksBeforeSend"] is not None
        ),
    }


def simultaneous_waits(decisions, roles, *, slow_sec=20):
    """Overlap of *slow calls*, not proof that the game or model host froze.

    Report only intersections where every controller had an outstanding
    call. Speech, explicit waits, time between turns and rendering never
    count. Roles are supplied by the caller, independent of the game.
    """
    if len(roles) < 2:
        return []
    edges = []
    for d in decisions:
        if d.get("role") in roles and d.get("phase") == "play" and d["elapsed"] >= slow_sec:
            edges.append((d["at"] - d["elapsed"], 1, d["role"], d["step"]))
            edges.append((d["at"], 0, d["role"], d["step"]))
    pending, result, previous = {}, [], None
    for at, entering, role, step in sorted(edges):
        if len(pending) == len(roles) and previous is not None and at > previous:
            result.append(
                {"from": previous, "until": at, "seconds": round(at - previous, 4), "steps": dict(pending)}
            )
        if entering:
            pending[role] = step
        elif pending.get(role) == step:
            del pending[role]
        previous = at
    return result


def evaluate(root, details=False):
    def read(name):
        return read_stream(root, name)

    calls = read("decisions")
    decisions = [v for v in calls if v.get("phase") == "play" and v.get("ok")]
    cycles, timing, ops, native = [read(k) for k in ("cycles", "timing", "dispatch", "native")]
    first = first_actions(cycles, timing, ops, native)
    updates = read("steering")
    updated = {v["step"] for v in updates if v["status"] == "accepted"}
    packets = read("inputs")
    duration = timing[-1]["at"] - timing[0]["at"] if timing else 0
    report_ids = set()
    packets_with_reports = 0
    for entry in packets:
        p = entry["input"]
        reports = [p.get("strategy"), *p.get("strategyReplies", ())]
        if any(reports):
            packets_with_reports += 1
            report_ids.update(r["requestId"] for r in reports if r)
    events = read("events")
    roles = sorted({v.get("role", "player") for v in cycles})
    report = {
        "match": root.name,
        "sampleSpanSec": round(duration, 3),
        "gameTicksPerRealSec": round((timing[-1]["frame"] - timing[0]["frame"]) / duration, 3)
        if duration > 0
        else None,
        "modelResponseSec": quantiles(d["elapsed"] for d in decisions),
        "requestTiming": request_timing(root),
        "withLiveUpdateSec": quantiles(d["elapsed"] for d in decisions if d["step"] in updated),
        "withoutLiveUpdateSec": quantiles(d["elapsed"] for d in decisions if d["step"] not in updated),
        "immediate": {
            k: quantiles(r[k] for r in first if r[k] is not None)
            for k in ("sampleToAckSec", "decisionToAckSec", "ticksBeforeSend")
        },
        "firstActionTypes": dict(Counter(r["action"] for r in first)),
        "events": event_delays(events, packets, updates),
        "actionClock": action_clock(first),
        "controllers": {
            role: {
                "modelResponseSec": quantiles(
                    v["elapsed"] for v in decisions if v.get("role", "player") == role
                ),
                "actionClock": action_clock([v for v in first if v["role"] == role]),
                "events": event_delays(
                    events,
                    [v for v in packets if v.get("role", "player") == role],
                    [v for v in updates if v.get("role", "player") == role],
                ),
            }
            for role in roles
        },
        "strategy": {
            "distinctReportsInInputs": len(report_ids),
            "inputsWithReport": packets_with_reports,
        },
    }
    if len(roles) > 1:
        waits = simultaneous_waits(calls, roles)
        report["concurrentWaits"] = {
            "thresholdPerCallSec": 20,
            "overlapSec": round(sum(r["seconds"] for r in waits), 3),
            "intervals": quantiles(r["seconds"] for r in waits),
        }
        if details:
            report["concurrentWaits"]["rows"] = waits
    if details:
        report["firstActions"] = first
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folders", type=Path, nargs="+")
    parser.add_argument("--details", action="store_true")
    opts = parser.parse_args()
    print(json.dumps([evaluate(p, opts.details) for p in opts.folders], ensure_ascii=False, indent=2))

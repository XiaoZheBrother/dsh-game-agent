"""Offline links from a finished game to previous attempts and the recording.
Seeing a past observation, explicitly referring to it, submitting a command and
actually reaching its goal are different facts. Do not infer causation.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict

from game_campaign import _flag, _focus, _landmark, _status
from game_session_log import read_stream


def selected_point(note, item):
    """Only link a self-selected hypothesis to a real command from this episode."""
    mark = note.get("revisit")
    if not isinstance(mark, dict) or not isinstance(mark.get("idea"), str):
        return None
    idea = " ".join(mark["idea"].split())
    order = next((r for r in item["orders"] if r["step"] == mark.get("order")), None)
    if not order or not idea:
        return None
    return {"myIdea": idea[:160], "submission": dict(order)}


def _records(root, name, item):
    for row in read_stream(root, name):
        if item is not None:
            info = row.get("input")
            nested = (info, info.get("now")) if isinstance(info, dict) else ()
            if any(
                d[k] != item["session"]
                for d in (row, *nested)
                if isinstance(d, dict)
                for k in ("session", "sessionId")
                if k in d
            ):
                continue
            times = [
                d[k]
                for d in (row, *nested)
                if isinstance(d, dict)
                for k in ("at", "sampledAt", "started")
                if k in d
            ]
            if any(type(t) not in (int, float) or not item["started"] <= t <= item["ended"] for t in times):
                continue
        yield row


def _choices(root, item=None):
    choices = {row["step"]: row for row in _records(root, "commits", item)}
    choices.update({row["step"]: row for row in _records(root, "choices", item)})
    return (choices[i] for i in sorted(choices))


def reflection_context(old, root, item=None):
    """Small evidence window in the existing review turn, never a new call."""
    cites = []
    for v in _choices(root, item):
        plan = v.get("decision", {}).get("plan")
        if not isinstance(plan, str):
            continue
        refs = [k for k in old.by_ref if k in plan]
        if refs:
            cites.append({"step": v["step"], "fromPrevious": refs, "plan": plan[:180]})
    past = [
        {k: t[k] for k in ("attempt", "result", "myReview", "revisit") if k in t}
        for t in old.opening().get("attempts", [])
    ]
    return {"previousResults": past, "citedInMyPlans": cites[-3:]}


def _clock(root):
    try:
        start = json.loads((root / "录制时钟.json").read_text("utf-8-sig"))["startEpoch"]
        if isinstance(start, (float, int)) and math.isfinite(start):
            return start
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _position(at, base):
    if base and isinstance(at, (int, float)) and at >= base:
        return round(at - base, 3)
    return None


def _summary(a):
    return dict(
        **_flag(a),
        session=a["session"],
        source=a.get("source"),
        endingFrame=a["frame"],
        review=a["review"],
        revisit=a.get("revisit"),
        recoveryGaps=a.get("recoveryGaps", []),
    )


def _stages(item, prior):
    # Match identity at the same position only. No linkage by a recycled object id.
    important = {_landmark(o) for v in [item, prior] for o in _focus(v)}
    theirs = {_landmark(o): o for o in prior["landmarks"]}
    return [
        {"then": _status(theirs[k]), "now": _status(o)}
        for o in item["landmarks"]
        if (k := _landmark(o)) in important and k in theirs
    ]


def _same_notice(item, prior):
    prompts = {s["text"]: s for s in prior["signals"] if s.get("nearby")}
    return [
        {"then": prompts[s["text"]], "now": s}
        for s in item["signals"]
        if len(s["text"]) > 4
        and s.get("nearby")
        and s["text"] in prompts
        and _landmark(s["nearby"]) == _landmark(prompts[s["text"]]["nearby"])
    ]


def evidence(root, old, item):
    """Editing ledger. Keep citations optional and ground every time in the affected recording."""
    start = _clock(root)
    prior = [old.by_ref[p["attempt"]] for p in old.opening().get("attempts", [])]
    actions = {}
    for order in item["orders"]:
        parent, sep, _ = order["step"].partition("/")
        if sep:
            actions.setdefault(parent, {"submittedOrders": []})["submittedOrders"].append(order)
        else:
            actions[parent] = order
    actual = defaultdict(list)
    for record in _records(root, "dispatch", item):
        if record["status"] != "closed":
            continue
        key = record["key"]
        name = key.partition(".")[0]
        if not name.isdecimal():
            continue
        receipt = record["receipt"]
        actual[int(name)].append(
            {
                "order": key,
                "status": receipt.get("status"),
                "sec": _position(record.get("at"), start),
                "evidence": actions.get(key),
            }
        )
    shown = []
    for pfx in ("", "speaker-", "intel-"):
        for row in _records(root, pfx + "steering", item):
            if row.get("status") == "accepted" and row.get("previousAttempts"):
                shown.append(
                    {
                        "step": row["step"],
                        "role": row.get("role", "front"),
                        "supplement": True,
                        "sec": _position(row.get("at"), start),
                        "cue": row["previousAttempts"],
                    }
                )
        for row in _records(root, pfx + "inputs", item):
            data = row.get("input", {})
            if isinstance(data, dict) and data.get("previousAttempts"):
                shown.append(
                    {
                        "step": data.get("step"),
                        "role": row.get("role", "front"),
                        "sec": _position(data.get("sampledAt"), start),
                        "cue": data["previousAttempts"],
                    }
                )
    for row in _records(root, "strategy", item):
        if row.get("status") == "started" and row.get("previousAttempts"):
            shown.append(
                {
                    "step": row["sourceStep"],
                    "role": "strategy",
                    "sec": _position(row.get("at"), start),
                    "cue": row["previousAttempts"],
                }
            )
    lookups = [
        {"step": r["step"], "sec": _position(r.get("at"), start), "request": r["request"]}
        for r in _records(root, "queries", item)
        if r.get("tool") == "recall" and r["request"].get("topic") == "campaign"
    ]
    notes = []
    mentioned = {r["step"] for r in [*shown, *lookups] if r["step"] is not None}
    for row in _choices(root, item):
        choice = row["decision"]
        plan = choice.get("plan")
        refs = [k for k in old.by_ref if isinstance(plan, str) and k in plan]
        step = row["step"]
        if (
            not refs
            and step not in mentioned
            and not (
                item.get("revisit") and str(step) == item["revisit"]["submission"]["step"].partition(".")[0]
            )
        ):
            continue
        notes.append(
            {
                "step": step,
                "role": row.get("role", "front"),
                "frame": row["frame"],
                "sec": _position(row.get("at"), start),
                "plan": plan,
                "explicitReferences": refs,
                "receipts": actual.get(step, []),
            }
        )
    # Closing commentary may be played only after the native verdict.
    feedback = root / "结束反馈.json"
    audio_range = (
        dict(item, ended=json.loads(feedback.read_text("utf-8-sig"))["at"]) if feedback.is_file() else item
    )
    lines = [
        {
            "step": r["step"],
            "text": r.get("text"),
            "frame": r.get("frame"),
            "sec": _position(r.get("started"), start),
            "closing": bool(r.get("closing")),
        }
        for r in _records(root, "播报回执", audio_range)
        if r.get("session") == item["session"] and r.get("status") == "played" and r.get("audio") is True
    ]
    return {
        "current": _summary(item),
        "endSec": _position(item["ended"], start),
        "previous": [
            dict(_summary(a), samePlace=_stages(item, a), sameSignal=_same_notice(item, a)) for a in prior
        ],
        "sourceIndex": {
            k: {"session": v["session"], "source": v.get("source")} for k, v in old.by_ref.items()
        },
        "timeline": sorted(shown, key=lambda r: r["sec"] if r["sec"] is not None else -1),
        "requested": lookups,
        "plans": notes,
        "played": lines,
        "legend": "时间相对各自录制起点。曾呈现、明确提及、实际提交、后续观测分别记录。位置一致不证明原因。",
    }

"""Read-only counterfactuals. No queue, authority, native actions or hypothetical outcomes."""

from collections import defaultdict
from copy import deepcopy


def simulation(row, view, adapter):
    """Describe the decision against the latest *available* public snapshot only."""
    data = {"readOnly": True, "state": "unverified"}
    try:
        if (
            not callable(getattr(adapter, "simulate", None))
            or not row.get("proposal")
            or not view
            or row["session"] != view.session
            or view.tick < row["frame"]
            or not row["sampleAt"] <= view.at <= row["at"]
        ):
            return data
        facts = adapter.simulate(row["packet"], row["proposal"], view)
        data.update(checkFrame=view.tick, ageMs=round((row["at"] - view.at) * 1000))
        if facts["state"] in ("changed", "keep", "inspect", "candidate", "unverified"):
            data["state"] = facts["state"]
            if facts.get("intent"):
                data["intent"] = deepcopy(facts["intent"])
    except Exception as exc:  # Optional diagnostics must never stall inference.
        data["error"] = type(exc).__name__
    return data


def exposures(inputs, steering, recipient):
    # Resumed sessions may reuse serial numbers. Require identity on the full input,
    # and a contemporaneous frame on an accepted steer. Bound both by the next restart.
    by_id = defaultdict(list)
    for r in inputs:
        if r.get("role") != recipient or not isinstance(r.get("input"), dict):
            continue
        detail = r["input"].get("localAttention") or {}
        for item in (detail.get("opinionOnly"), *detail.get("otherOpinions", ())):
            if item:
                by_id[item["id"]].append(
                    (r["at"], item.get("sourceFrame"), str(item.get("subject")))
                )
    for r in steering:
        if r.get("status") == "accepted" and r.get("role") == recipient:
            for oid in r.get("localOpinions", ()):
                by_id[oid].append((r["at"], r.get("frame"), None))
    return by_id


def detail(row, event, departure, inputs, stop):
    """An input was recorded. This does not imply the actor used the advice."""
    t = event["at"]
    source = row.get("sampleAt", t)
    p = row.get("proposal") or {}
    if (
        not t <= row["at"] < stop
        or row["frame"] < event["tick"]
        or p.get("signal", event["kind"]) != event["kind"]
        or source > row["at"]
    ):
        return None
    # Sample acquisition can precede event logging by a few ms on the same frame.
    if source < t and row["frame"] != event["tick"]:
        return None
    result = dict(
        id=row["id"],
        ms=round((row["at"] - t) * 1000),
        opinion=p or row.get("suggestion"),
    )
    received = min(
        (
            at
            for at, frame, uid in inputs.get(row["id"], ())
            if row["at"] <= at < stop
            and frame is not None
            and (
                (uid is None and frame >= row["frame"])
                or (uid == str(row["subject"]) and frame == row["frame"])
            )
        ),
        default=None,
    )
    if received is not None:
        result["inputMs"] = round((received - t) * 1000)
    if departure is not None:
        result["beforeExitMs"] = round((departure - row["at"]) * 1000)
    if (row.get("shadow") or {}).get("readOnly") is True:
        result["shadow"] = row["shadow"]
    return result


def associate(case, advice, event, departure, inputs, stop):
    """Preserve the first decision and separately the first input and actionable suggestion."""
    found = [row for a in advice if (row := detail(a, event, departure, inputs, stop))]
    if not found:
        return
    case["qwen"] = min(found, key=lambda v: v["ms"])
    received = min(
        (v for v in found if "inputMs" in v), default=None, key=lambda v: v["inputMs"]
    )
    candidate = min(
        (v for v in found if v.get("shadow", {}).get("state") == "candidate"),
        default=None,
        key=lambda v: v["ms"],
    )
    if received:
        case["firstInput"] = {k: received[k] for k in ("id", "inputMs")}
    if candidate:
        case["firstCandidate"] = dict(
            id=candidate["id"],
            ms=candidate["ms"],
            intent=candidate["shadow"].get("intent"),
        )


def missed(c):
    return "leftMs" in c and c["leftMs"] <= c.get("order", {}).get("ms", float("inf"))


def earlier(c):
    return missed(c) and c.get("qwen", {}).get("beforeExitMs", 0) > 0


def windows(cases):
    opinions = [c for c in cases if earlier(c)]
    return dict(
        incidents=len(cases),
        leftWithoutOrder=sum(map(missed, cases)),
        earlierOpinion=len(opinions),
        earlierInput=sum(
            c.get("firstInput", {}).get("inputMs", float("inf")) < c["leftMs"]
            for c in opinions
        ),
        earlierCandidate=sum(
            c.get("firstCandidate", {}).get("ms", float("inf")) < c["leftMs"]
            for c in opinions
        ),
    )


LABELS = (
    "windows 按同对象事件分组。incidents 为情形数，leftWithoutOrder 为窗口内离开在册前未找到对应新令实发或提交凭据的情形数，"
    "其中 earlierOpinion 为离队前已有建议，earlierInput 是其中已送到操作者输入的数量，"
    "earlierCandidate 是其中只读模拟时仍见相关对象且有具体动作的数量。旧记录可能没有模拟数据。"
    "只供对照，不代表应该发令、能执行或能挽回。"
)

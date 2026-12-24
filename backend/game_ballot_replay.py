"""Read-only replay of recorded local choices, independent of any game driver.

The caller supplies a local chooser, never a runtime, command writer or a
shared experience store. Counterfactual choices are not execution results.
"""

from copy import deepcopy
from dataclasses import dataclass
import json
import re
from math import isfinite
from pathlib import Path
from time import perf_counter


MEASURES = {
    "priority": "对照原委托顺序",
    "primary": "其中首选明确且在场",
    "keep": "当前选项与已提交命令相同且无明确改令时维持",
    "choose": "另设任务指定对象",
    "retarget": "另设任务明确改令",
    "wait": "另设任务要求等待",
    "return": "另设任务要求交回",
    "approach": "文字给参照点时选到较近落点",
    "distance": "额外提供格距时选到较近落点",
    "away": "另设远离任务并给格距时选到较远落点",
}


def benchmark(path, *, game, mode, label, digest):
    """Allow just counts and latency for this profile. No hints, prose or executable data."""

    def distinct(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate evidence field")
        return obj

    path = Path(path)
    if not path.is_file() or path.stat().st_size > 16384:
        raise ValueError("expected a small local benchmark")
    data = json.loads(path.read_text("utf-8-sig"), object_pairs_hook=distinct)
    expected = dict(game=game, mode=mode, label=label, digest=digest)
    if (
        not all(expected.values())
        or not isinstance(label, str)
        or not re.fullmatch(r"[\w.:/+@-]{1,128}", label)
        or not isinstance(digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
        or not isinstance(data, dict)
        or data.keys() != expected.keys() | {"source", "samples", "p50", "p90", "scores", "extraDeviceLosses"}
        or any(data[k] != v for k, v in expected.items())
        or not isinstance(data["source"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", data["source"])
    ):
        raise ValueError("benchmark profile mismatch")
    if (
        any(
            type(data[k]) is not int or not 0 <= data[k] <= 10**8
            for k in ("samples", "p50", "p90", "extraDeviceLosses")
        )
        or not data["samples"]
        or data["p50"] > data["p90"]
    ):
        raise ValueError("invalid timing evidence")
    scores = data["scores"]
    if not scores or not isinstance(scores, dict) or scores.keys() - MEASURES.keys():
        raise ValueError("unknown measure")
    for pair in scores.values():
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or not all(type(n) is int for n in pair)
            or not 0 <= pair[0] <= pair[1] <= 10**8
            or pair[1] == 0
        ):
            raise ValueError("invalid evidence pair")
    return data


def brief(data):
    """Render validated evidence once. No source file text or historical orders enter the prompt."""
    if not data:
        return ""
    parts = [
        f"{name} {data['scores'][k][0]}/{data['scores'][k][1]}"
        for k, name in MEASURES.items()
        if k in data["scores"]
    ]
    return (
        f"\n本地副官离线记录 {data['source'][:12]}，仅适用于标签 {data['label']}、构建 {data['digest'][:12]}，"
        f"本次连接结束即失效。{data['samples']} 次历史现场选择，"
        f"计算耗时中位 {data['p50']}、P90 {data['p90']} 毫秒。"
        + "，".join(parts)
        + f"。另行压力测试设备丢失 {data['extraDeviceLosses']} 次。"
        "样例可能重复，只衡量选择，不表示已执行、到达或获益。是否授权及范围由你根据现场决定。"
    )


@dataclass(frozen=True)
class Capture:
    session: str
    question: int
    frame: int | None
    packet: dict
    recorded_choice: str | None
    recorded_status: str
    line: int

    @property
    def identity(self):
        return self.session, self.question


def captures(path):
    """One record per question, including timeouts. Never mix in subsequent receipts."""
    # Validate the complete file before the first inference. A late duplicate
    # or a legacy record mixed across sessions invalidates the entire input.
    yield from list(_records(path))


def _records(path):
    seen, sessions = set(), set()
    implicit = False
    with Path(path).open("r", encoding="utf-8-sig") as stream:
        for index, line in enumerate(stream, 1):
            if not line.strip():
                continue
            item = json.loads(line)
            if item.get("session") is not None:
                if not isinstance(item["session"], str) or not item["session"].strip():
                    raise ValueError(f"invalid session at line {index}")
                sessions.add(item["session"])
            # Older traces had a session on 'armed' but not on selections.
            # Never infer one across a mixed archive.
            if implicit and len(sessions) > 1:
                raise ValueError("mixed sessions in legacy capture")
            # Direct, pre-authorized operations write packet=null.
            if item.get("packet") is None:
                continue
            packet = item["packet"]
            # Only local-control packets, not attention or speech traces.
            if (
                not isinstance(packet, dict)
                or not isinstance(packet.get("options"), dict)
                or not packet["options"]
                or {"X", "Y"} & packet["options"].keys()
            ):
                raise ValueError(f"invalid choice packet at line {index}")
            session, serial = item.get("session"), item.get("question")
            if session is None and len(sessions) == 1:
                implicit = True
                session = next(iter(sessions))
            if not isinstance(session, str) or not session or type(serial) is not int:
                raise ValueError(f"missing session or question at line {index}")
            key = (session, serial)
            if key in seen:
                raise ValueError(f"ambiguous question at line {index}")
            seen.add(key)
            yield Capture(
                session,
                serial,
                item.get("sourceFrame", packet.get("event", {}).get("tick")),
                packet,
                item.get("choice"),
                item["status"],
                index,
            )


def _duration(value):
    return type(value) in (int, float) and isfinite(value) and value >= 0


def grade(case, token, elapsed_ms, *, agreement, deadline_ms=2500, expected=()):
    """Score stated intent only when there is an independently supplied label."""
    menu = set(case.packet["options"]) | {"X", "Y"}
    labels = set(expected)
    if not labels <= menu or not _duration(elapsed_ms) or not _duration(deadline_ms) or deadline_ms <= 0:
        raise ValueError("invalid evaluation scale or target")
    if not isinstance(token, str) or token not in menu or type(agreement) is not bool:
        outcome = "error"
    elif elapsed_ms > deadline_ms:
        outcome = "late"
    elif not agreement:
        outcome = "split"
    else:
        outcome = {"X": "keep", "Y": "return"}.get(token, "proposal")
    valid = outcome in ("keep", "return", "proposal")
    return dict(
        session=case.session,
        question=case.question,
        frame=case.frame,
        line=case.line,
        outcome=outcome,
        choice=token if valid else None,
        elapsedMs=elapsed_ms,
        aligned=(valid and token in labels) if labels else None,
        recordedChoice=case.recorded_choice,
        recordedStatus=case.recorded_status,
    )


def replay(records, choose, *, labels=None, deadline_ms=2500, timer=perf_counter):
    """Isolate the inputs. The chooser has to enforce its own inference deadline.

    Caller may pass LocalChoice.choose_authorized with an isolated service.
    No result is played forward; each subsequent scene uses its recorded state.
    """
    for case in records:
        packet = deepcopy(case.packet)
        begin = timer()
        try:
            selection = choose(packet)
        except Exception as exc:
            error = type(exc).__name__
            selection = None
        else:
            error = None
        elapsed = (timer() - begin) * 1000
        audit = getattr(selection, "audit", {})
        row = grade(
            case,
            selection,
            elapsed,
            agreement=audit.get("agreement"),
            deadline_ms=deadline_ms,
            expected=(labels or {}).get(case.identity, ()),
        )
        if error:
            row["errorType"] = error
        yield row

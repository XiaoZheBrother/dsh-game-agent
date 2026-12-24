"""Scope and delayed evidence for actor-owned rules. No default tactics or polling orders."""

import json
from copy import deepcopy
from time import time

import game_conditions

class AmbiguousScope(ValueError):
    """This one event exceeds the supported simultaneous decision size."""


def destinations(scope, decode, maximum):
    """Optional actor-specified allowed set. Never parse prose or invent a fallback."""
    if "destinations" not in scope:
        return None
    values = scope["destinations"]
    if not isinstance(values, list) or not 1 <= len(values) <= maximum:
        raise ValueError("expected an explicit list of permitted destinations within the ballot limit")
    points = []
    for value in values:
        point = decode(deepcopy(value))
        if point is None or point in points:
            raise ValueError("expected distinct valid destinations")
        points.append(point)
    return points


def menu(scope_help=None):
    modes = "scope 或 do 或 options" if scope_help else "do 或 options"
    return (
        "\n任务可选 tasks:[{id,intent,when,durationMs,uses," + modes
        + ",until?,interruptRoute?,expect?,checkMs?,trialOf?}]。"
        '每项都需独立的 intent，包括 do。限次预案可用 lifetime:"session" 替换 durationMs，保留 uses。'
        "无需定时续写，次数用完、收回或本局结束后失效，重连不继承。可与 steps 同交。"
        "针对当前任务自己决定是否提前安排应变、谁负责、何时调整。"
        "do 为你确定的单个动作参数，命中直接执行；options 数组只授权 Qwen 在这些动作中判断，亦可不动或交还。"
        "普通任务交还仅针对当次判断，按新事件或条件上升沿再触发。新直令优先，原任务仍在。"
        "until 为提前结束条件。同名替换成功才覆盖原授权。"
        "希望替换失败也终止原授权，可同时用 revoke 收回。"
        + ("\nscope 按任务委托。你给出 intent、when、期限和权限范围，"
           "Qwen 到时独立判断具体动作与参数，也可维持原令或交还。无需预填动作坐标。"
           + scope_help if scope_help else "")
    )

GUIDE = (
    "\n单次 react 可能被后续新指令覆盖。tasks 独立于一条路线，在指定授权内跨步骤有效。"
    "intent 是任务目的，when、do 和 options 的动作参数语法沿用下方授权工具。"
    "执行方式互斥。可选 until 用事件或事实，先满足则终止，"
    "也可填 expect（公开事实比较式）和 checkMs（提交后观测多少毫秒），核对效果。"
    "主动试验已召回的假设时，可写 trialOf（response-note- 编号），expect、checkMs 必须与记录的 probe 一致。"
    "观察不代表操作。只写 plan、wait 或收到建议都不会授权。没有需要可省略。"
)


def _portable(test):
    """Cross-match subset: scalar fields and counts, never a path into a prior roster."""
    if "path" in test:
        return (
            len(test["path"]) == 1 and isinstance(test["path"][0], str) and not test["path"][0].isdecimal()
        )
    if "count" in test:
        return "where" not in test or _portable(test["where"])
    return all(_portable(child) for child in test.get("any", test.get("all", ())))


def probe_of(entry):
    """A predeclared, reproducible test, including the observation horizon."""
    if not isinstance(entry, dict) or set(entry) != {"expect", "checkMs"}:
        return None
    if type(entry["checkMs"]) is not int or not 0 < entry["checkMs"] <= 86400000:
        return None
    try:
        game_conditions.validate_test(entry["expect"])
    except (ValueError, TypeError):
        return None
    if not _portable(entry["expect"]):
        return None
    return json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def freeze(spec, book):
    if "trialOf" not in spec:
        return None
    fingerprint = probe_of({k: spec[k] for k in ("expect", "checkMs")})
    for card in getattr(book, "cards", ()):
        if card.key == spec["trialOf"] and fingerprint and card.probe == fingerprint:
            return card.source
    raise ValueError("trial requires the recalled revision's exact probe and observation horizon")


def validate_end(rule, driver, events):
    if not isinstance(rule, dict) or set(rule) not in (
        {"event"},
        {"event", "subject"},
        {"event", "subjects"},
        {"test"},
    ):
        raise ValueError("until needs an event with optional ID filter or a test")
    game_conditions.validate_rule(rule, driver)
    if "event" in rule and (not isinstance(rule["event"], str) or rule["event"] not in events):
        raise ValueError("unsupported end event")


def task(raw, driver, events):
    if not isinstance(raw, dict) or not isinstance(raw.get("intent"), str) or not raw["intent"].strip():
        raise ValueError("task needs its own intent")
    if len(raw.keys() & {"do", "options", "scope"}) != 1:
        raise ValueError("choose one execution mode for a task")
    if "until" in raw:
        validate_end(raw["until"], driver, events)
    if raw.keys() & {"expect", "checkMs"}:
        if type(raw.get("checkMs")) is not int or not 0 < raw["checkMs"] <= 86400000:
            raise ValueError("expect requires a positive checkMs")
        game_conditions.validate_rule({"test": raw.get("expect")}, driver)
    if "trialOf" in raw and (
        "expect" not in raw
        or not isinstance(raw["trialOf"], str)
        or not raw["trialOf"].startswith("response-note-")
    ):
        raise ValueError("trialOf requires an existing response note and an observable expectation")
    normalized = {k: v for k, v in raw.items() if k not in ("until", "checkMs", "expect", "do", "trialOf")}
    if "do" in raw:
        normalized["options"] = [raw["do"]]
    return normalized


def ended(spec, driver, sample, events):
    end = spec.get("until")
    if not end:
        return False
    if "test" in end:
        return game_conditions.matches(end["test"], driver.facts(sample))
    return any(game_conditions.event_matches(e, end) for e in events)


class Checks:
    """Reports correspondence, never the cause. Missing data cannot be a negative example."""

    def __init__(self):
        self.pending = {}
        self.recent = []

    def arm(self, owner, p, job, source):
        if job.receipt.get("status") not in ("submitted", "confirmed"):
            if not owner.rt.end.is_set() and p.via in ("direct-task", "qwen-task", "qwen-mission"):
                owner.rt.emit(
                    "local-return",
                    to=p.owner,
                    grant=p.name,
                    key=job.key,
                    tick=owner.rt.latest.tick,
                    status=job.receipt.get("status"),
                    check={"members": sorted(job.plan.replaces)},
                )
            return
        if "expect" not in p.spec:
            return
        rt = owner.rt
        since = job.acknowledged if job.acknowledged is not None else rt.clock()
        self.pending[job.key] = {
            "key": job.key,
            "via": source["via"],
            "id": p.name,
            "role": p.owner,
            "step": p.step,
            "trialOf": p.spec.get("trialOf"),
            "lessonSource": source.get("lessonSource"),
            "checkMs": p.spec["checkMs"],
            "expect": deepcopy(p.spec["expect"]),
            "since": since,
            "deadline": since + p.spec["checkMs"] / 1000,
            "after": max(rt.latest.tick, job.last_known_tick or 0),
            "sawFalse": False,
        }

    def _report(self, owner, row, sample, result):
        rt = owner.rt
        self.pending.pop(row["key"])
        data = dict(row, result=result, at=time(), frame=sample.tick, session=sample.session)
        owner.board.log("game-checks", data)
        owner.cooperation.record(dict(via=row["via"], status=result))
        self.recent = (self.recent + [data])[-4:]
        if result in ("unknown", "not-observed") and not rt.end.is_set():
            rt.emit(
                "local-return",
                to=row["role"],
                grant=row["id"],
                key=row["key"],
                tick=sample.tick,
                status=result,
                check={"expect": row["expect"], "members": sorted(rt.by_id[row["key"]].plan.replaces)},
            )

    def observe(self, owner, sample, *, closing=False):
        rt = owner.rt
        for row in list(self.pending.values()):
            job = rt.by_id[row["key"]]
            if closing:
                self._report(owner, row, sample, "unfinished")
            elif any(rt.last_change.get(c) is not job for c in job.plan.replaces):
                self._report(owner, row, sample, "superseded")
            elif sample.clock > row["deadline"]:
                self._report(owner, row, sample, "not-observed" if row["sawFalse"] else "unknown")
            elif sample.tick > row["after"] and sample.clock >= row["since"]:
                try:
                    value = game_conditions.level(row["expect"], rt.driver.facts(sample))
                except (TypeError, ValueError, AttributeError, KeyError, IndexError, OverflowError):
                    value = None
                if value is True:
                    self._report(owner, row, sample, "observed")
                elif value is False:
                    row["sawFalse"] = True

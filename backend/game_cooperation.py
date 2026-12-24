"""Actor-owned division of work. All inputs here are observations, never capabilities."""

from collections import Counter, deque
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import re
from statistics import median
import sqlite3
from threading import Lock

from game_local_memory import _native, _text
import game_shadow


BRIEF = (
    "你可在职责内与本地副官分工。你思考时现场仍在变化，它可以并行工作。"
    "你可以自行动手、直接预设、提供备选，或在支持 scope 时按任务划定权限，由副官当场选择具体动作和参数。"
    "它也可以暂不行动或交还。你决定是否授权、对象、条件、范围、期限、次数和撤回时机。"
    "结合实际回执和新观察，自主决定保留、扩大、缩小或收回。"
    "localControl.paceMs 是本局最近最多31次实测 [中位毫秒,样本数]，缺项表示缺数据。"
    "turn 是本人整轮耗时，suggest 为副官建议计算，toAdvice 从观察到建议生成，choose 是受托选择计算，"
    "toReceipt 和 fixedReceipt 分别是取样到副官受托指令、本人直接预案的提交回执。各有不同起止，不能相互替代。"
    "feedback 给出近期回执和随后所见，sampled 只表明拿到后续样本。变化可能有别的原因，"
    "有意核对目标时可给 tasks 设置 expect 和 checkMs。"
    "旧局协作记录只供比较，不自动赋权，建议不等于动作。可用 recall 的 topic=cooperation 查旧记录。"
)

STRATEGY = (
    "现场在你思考期间继续变化。可结合 localControl 中实测耗时、有效范围和反馈，"
    "考虑任务分工并向操作者提议。paceMs 各项为 [中位毫秒,样本数]，turn 为操作者整轮，"
    "suggest 是建议计算，choose 是受托选择，后两项都不代表行动。建议、实测和历史记录都不会改变授权。"
)

SPEEDS = ("turn", "suggest", "toAdvice", "choose", "toReceipt", "fixedReceipt")
STATUSES = frozenset(
    (
        "armed",
        "revoked",
        "replaced",
        "expired",
        "until",
        "lost-control",
        "match-end",
        "offered",
        "selected",
        "consult",
        "ignored",
        "pass",
        "returned",
        "unavailable",
        "covered",
        "failed",
        "ambiguous",
        "scope-error",
        "submitted",
        "not-sent",
        "rejected",
        "uncertain",
        "observed",
        "not-observed",
        "unknown",
        "unfinished",
        "superseded",
    )
)


def valid_label(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[\w.:/+@-]{1,128}", value))


def _valid(value):
    return (
        type(value) in (int, float) and 0 <= value < 86_400_000 and math.isfinite(value)
    )


def _key(game, session):
    return (
        "cooperation-note-"
        + hashlib.sha256(json.dumps([game, session]).encode()).hexdigest()[:32]
    )


def clean_summary(data):
    """Only bounded numerical evidence can travel as statistics. No options, IDs or hooks."""
    if not isinstance(data, dict) or data.get("partial", False) is not False:
        return None
    profile = data.get("profile")
    if not (
        isinstance(profile, list)
        and len(profile) == 2
        and all(valid_label(x) for x in profile)
    ):
        return None
    clean = {"profile": list(profile)}
    for k in ("qwen", "fixed", "paceMs"):
        part = data.get(k)
        if not isinstance(part, dict):
            return None
        for name, val in part.items():
            if k == "paceMs":
                if (
                    name not in SPEEDS
                    or not isinstance(val, list)
                    or len(val) != 2
                    or not _valid(val[0])
                    or type(val[1]) is not int
                    or not 0 < val[1] <= 10_000_000
                ):
                    return None
            elif (
                name not in STATUSES
                or type(val) is not int
                or not 0 <= val <= 10_000_000
            ):
                return None
        clean[k] = deepcopy(part)
    if "windows" in data:
        windows = data["windows"]
        if (not isinstance(windows, dict) or windows.keys() != game_shadow.windows([]).keys()
                or not all(type(v) is int and 0 <= v <= 10_000_000 for v in windows.values())
                or not (max(windows["earlierInput"], windows["earlierCandidate"])
                        <= windows["earlierOpinion"] <= windows["leftWithoutOrder"] <= windows["incidents"])):
            return None
        clean["windows"] = dict(windows)
    return clean


def remember(database, game, mode, event_id, row):
    """Record a single attributed actor assessment with its own telemetry, even on a loss."""
    data = clean_summary(row.get("cooperation"))
    reflection = row.get("reflection")
    if not isinstance(reflection, dict):
        return None
    review = _text(reflection.get("teamwork"))
    if (
        not database
        or not Path(database).is_file()
        or not data
        or not event_id
        or not game
        or not row.get("thread")
        or not _native(dict(row, reflection={"review": review}))
    ):
        return None
    from game_experience import GameExperience

    session = row["session"]
    key, source = _key(game, session), "game-event:" + str(event_id)
    value = dict(
        claim=review,
        tags=[mode, "协作", "分工"],
        stats=data,
        origin=dict(
            type="cooperation-review",
            session=session,
            mode=mode,
            native=row["native"],
            event=event_id,
            thread=row["thread"],
        ),
    )
    added = GameExperience(database).record(
        game, key, source, "candidate", value, only_new=True
    )
    return dict(id=key, source=source, added=added, verdict="candidate")


def history(database, game, mode, session, profile):
    """Read once. Prefer the latest judgement and another session with an actual delegated choice."""
    if (
        not database
        or not Path(database).is_file()
        or not profile
        or len(profile) != 2
        or not all(valid_label(x) for x in profile)
    ):
        return []
    out = []
    with closing(
        sqlite3.connect(
            Path(database).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.35
        )
    ) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='game_experience_versions'"
        ).fetchone():
            return []
        rows = db.execute(
            """
            SELECT lesson,source,data FROM game_experience_versions
            WHERE rowid IN (SELECT MAX(rowid) FROM game_experience_versions
                           WHERE game=? AND lesson LIKE 'cooperation-note-%' GROUP BY lesson)
              AND verdict='candidate'
              AND CASE WHEN json_valid(data) THEN
                    json_extract(data,'$.origin.mode')=?
                AND json_extract(data,'$.stats.profile[0]')=?
                AND json_extract(data,'$.stats.profile[1]')=?
                  END
              ORDER BY rowid DESC LIMIT 64""",
            (game, mode, *profile),
        ).fetchall()
    for key, source, raw in rows:
        try:
            entry = json.loads(raw)
            origin = entry["origin"]
            old = origin["session"]
            stats = clean_summary(entry.get("stats"))
            note = _text(entry.get("claim"))
            if (
                not stats
                or stats["profile"] != profile
                or entry.get("retired")
                or entry.get("supersededBy")
                or not note
                or not isinstance(old, str)
                or not old
                or old == session
                or not origin.get("thread")
                or not origin.get("event")
                or origin.get("mode") != mode
                or key != _key(game, old)
                or source != "game-event:" + str(origin["event"])
                or origin.get("type") != "cooperation-review"
                or not _native(dict(origin, reflection={"review": note}))
            ):
                continue
            out.append(
                dict(
                    id=key,
                    source=source,
                    session=old,
                    reflection=note[:200],
                    verdict="candidate",
                    **stats,
                )
            )
        except (TypeError, KeyError, ValueError, AttributeError):
            continue
    if len(out) < 2:
        return out
    return [out[0], next((r for r in out[1:] if r["qwen"].get("submitted")), out[1])]


class Cooperation:
    """One in-memory ledger per session. No model calls, cues, timers or actions."""

    def __init__(self, profile=None, previous=(), *, benchmark=None):
        self.profile = list(profile or ())
        self.partial = False
        self.previous = list(previous)
        from game_ballot_replay import brief
        self.benchmark = brief(benchmark)
        self.lock = Lock()
        self.session = self.owner = None
        self.speeds = {k: [] for k in SPEEDS}
        self.counts = {"qwen": Counter(), "fixed": Counter()}
        self.recent = deque(maxlen=4)
        self.pending = {}
        self.effect_log_errors = 0

    def intro(self):
        label = self.profile[1] if len(self.profile) == 2 else None
        brief = BRIEF + (f"本地副官的配置标签为 {label}。" if valid_label(label) else "")
        brief += self.benchmark
        if not self.previous:
            return brief
        return (
            brief
            + "\n以往同配置协作记录。自身复盘为当时判断，未验证。qwen 是副官受托，"
            "fixed 为独立直接预案。armed 为登记次数，submitted 为有提交回执，缺项无样本。\n"
            + (game_shadow.LABELS if any("windows" in p for p in self.previous) else "")
            + json.dumps(self.previous, ensure_ascii=False, separators=(",", ":"))
        )

    def timing(self, kind, ms):
        if _valid(ms):
            with self.lock:
                self.speeds[kind].append(ms)

    def decision(self, name, row):
        if (
            name == self.owner
            and row.get("ok") is True
            and row.get("phase") == "play"
            and _valid(row.get("elapsed"))
        ):
            self.timing("turn", row["elapsed"] * 1000)

    def advice(self, row):
        if row.get("session") == self.session and row.get("status") == "suggestion":
            self.timing("suggest", row.get("elapsedMs"))
            self.timing("toAdvice", row.get("fromSampleMs"))

    def _times(self, live=False):
        with self.lock:
            rows = {k: v[-31:] if live else v[:] for k, v in self.speeds.items() if v}
        return {k: [round(median(v)), len(v)] for k, v in rows.items()}

    @staticmethod
    def group(via):
        return "fixed" if via == "direct-task" else "qwen"

    def record(self, row):
        """Under the observation lock. A pass or a superseded vote never counts as an order."""
        group = self.group(row["via"])
        status = row["status"]
        if status == "receipt":
            state = row["receipt"].get("status")
            status = "submitted" if state in ("submitted", "confirmed") else state
            if status == "submitted":
                self.timing(
                    "fixedReceipt" if group == "fixed" else "toReceipt",
                    row.get("fromSampleMs"),
                )
        elif group == "qwen" and status in ("selected", "pass", "returned", "ignored", "consult"):
            self.timing("choose", row.get("elapsedMs"))
        if status in STATUSES:
            self.counts[group][status] += 1
        if status in (
            "pass",
            "consult",
            "returned",
            "failed",
            "ignored",
            "covered",
            "unavailable",
            "ambiguous",
            "scope-error",
        ):
            self.recent.append(
                {
                    k: row[k]
                    for k in (
                        "id",
                        "grantStep",
                        "via",
                        "question",
                        "frame",
                        "status",
                        "reason",
                        "sourceFrame",
                        "suggestion",
                    )
                    if k in row
                }
            )

    def view(self):
        result = {"paceMs": self._times(live=True)}
        if self.recent:
            result["feedback"] = deepcopy(list(self.recent)[-2:])
        return result

    def summary(self):
        return dict(
            profile=self.profile,
            partial=self.partial,
            effectLogErrors=self.effect_log_errors,
            paceMs=self._times(),
            qwen=dict(self.counts["qwen"]),
            fixed=dict(self.counts["fixed"]),
            recent=deepcopy(list(self.recent)),
        )

    @staticmethod
    def _public(adapter, sample, job):
        if not hasattr(adapter, "effect"):
            return None
        try:
            return adapter.effect(sample, job.request)
        except (
            ValueError,
            IndexError,
            KeyError,
            TypeError,
            OverflowError,
            AttributeError,
        ):
            return None

    def receipt(self, owner, job, row):
        self.record(row)
        result = {
            k: row[k]
            for k in (
                "id",
                "grantStep",
                "via",
                "question",
                "option",
                "key",
                "frame",
                "fromSampleMs",
            )
        }
        result["receipt"] = row["receipt"]["status"]
        result["state"] = "unconfirmed"
        self.recent.append(result)
        if result["receipt"] not in ("submitted", "confirmed"):
            return
        before = self._public(owner.adapter, job.origin, job)
        if not before:
            result["state"] = "unknown"
            return
        result.update(before=before, state="waiting")
        self.pending[job.key] = (
            result,
            job,
            job.acknowledged if job.acknowledged is not None else owner.rt.clock(),
        )

    def _log_effect(self, sink, entry):
        try:
            sink("team-effects", entry)
        except (
            Exception
        ):  # Optional archive, distinct from the command and permission journals.
            self.effect_log_errors += 1

    def follow(self, owner, sample, closing=False):
        """Keep one current reading until replacement, loss of identity or end of the short evidence window."""
        for key, (row, job, since) in list(self.pending.items()):
            if closing or sample.session != job.origin.session:
                state = "ended"
            elif any(owner.rt.last_change.get(k) is not job for k in job.plan.replaces):
                state = "superseded"
            elif sample.tick <= job.last_known_tick or sample.clock < since:
                continue
            else:
                view = self._public(owner.adapter, sample, job)
                if view:
                    row.update(
                        later=view,
                        laterFrame=sample.tick,
                        afterMs=round((sample.clock - since) * 1000),
                    )
                if not view or view.get("incomplete"):
                    state = "unknown"
                elif sample.clock - since < 3.0:
                    row["state"] = "observing"
                    continue
                else:
                    state = "sampled"
            row["state"] = state
            del self.pending[key]
            entry = dict(deepcopy(row), session=sample.session, endFrame=sample.tick)
            log = owner.board.log
            if hasattr(log, "later"):
                log.later(self._log_effect, log, entry)
            else:
                self._log_effect(log, entry)

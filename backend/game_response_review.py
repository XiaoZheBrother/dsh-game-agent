"""Post-match evidence, linked to observed incidents rather than an assumed strategy."""

import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

import game_shadow

from game_conditions import event_matches
from game_session_log import read_stream
from game_task_rules import probe_of


def _changes(rec):
    latest = rec.get("latest") or {}
    return set(map(str, [*latest.get("ids", ()), *rec.get("otherIds", ())]))


def _question(row):
    return tuple(row.get(k) for k in ("grantStep", "id", "via", "question"))


def _aware(job, event, uid, steers, trigger, sent, offers):
    condition = trigger.get("when") or {}
    if trigger.get("event") == event["index"]:
        if (
            job["at"] <= event["at"]
            and event["tick"] <= trigger.get("tick", -1)
            and condition.get("event") == event["kind"]
            and event_matches(dict(event, ids=[uid]), condition)
        ):
            return "trigger"
        return None
    grant = job["request"].get("delegated") or {}
    if grant.get("trigger") is not None:
        # An event may involve several objects while this grant matched only
        # one. The offered event already carries the filtered object list.
        hit = offers.get(_question(grant)) or {}
        if (
            grant["trigger"] == event["index"] == hit.get("index")
            and job["origin"] == event["tick"] == hit.get("tick")
            and event["kind"] == hit.get("kind")
            and event["at"] == hit.get("at")
            and uid in map(str, hit.get("ids", ()))
        ):
            return "trigger"
        return None
    # A predicate can first become true on the incident frame without an event id.
    # Only link a registered condition on this very object. A delayed queue flush
    # or a predicate on another object is not evidence of a new response.
    path = (condition.get("test") or {}).get("path") or ()
    if (
        job["request"].get("react")
        and job["request"].get("when") == condition
        and trigger.get("event") is None
        and trigger.get("tick") == trigger.get("readyTick") == event["tick"]
        and job["at"] <= trigger.get("sampleAt", -1) <= event["at"] <= trigger.get("at", -1) <= sent
        and len(path) == 3 and str(path[1]) == uid
    ):
        return "same-frame-condition"
    if job["origin"] >= event["tick"] and job["at"] >= event["at"]:
        return "observation"
    for steer in steers.get(job["key"].partition(".")[0], ()):
        detail = steer.get("transitions", {}).get(event["kind"]) or {}
        if (
            event["at"] <= steer["at"] <= sent
            and detail.get("first", 0) <= event["index"] <= detail.get("last", -1)
            and uid in _changes(detail)
        ):
            return "supplement"
    return None


def _accepted(job, rec, sent):
    """Credit the actual sub-order only, never every subject of a partial receipt."""
    receipt, req = rec["receipt"], job["request"]
    successes = [v for v in receipt.get("settled", ()) if v.get("state") in ("submitted", "confirmed")
                 and v.get("id") in sent]
    if req["method"] == "batch":
        for v in successes:
            native = sent[v["id"]]
            part = dict(req, method="act", params=native["params"])
            yield (native["at"], dict(job,request=part),
                   dict(rec,receipt=dict(status=v["state"], commandId=v["id"])))
        return
    if receipt["status"] not in ("submitted", "confirmed"):
        return
    if receipt.get("via") == "player-ui":
        # The native journal describes the camera pan, not the subsequent click.
        yield rec["at"], job, rec
        return
    cid = receipt.get("commandId")
    if not cid and len(successes) == 1:
        cid = successes[0]["id"]
        rec = dict(rec,receipt=dict(receipt,commandId=cid))
    yield sent[cid]["at"] if cid in sent else rec["at"], job, rec


def collect(root, session, *, incidents, subjects, left, quiet=10.0, window=15.0, recipient=None, eligible=None):
    """Group repeats for analysis only. No clock or grouping here drives a live decision."""

    def stream(name):
        return read_stream(root, name)

    events = stream("events")
    dispatch = stream("dispatch")
    closed = {r["key"]: r for r in dispatch if r["status"] == "closed"}
    sent = {
        r["params"]["commandId"]: r
        for r in stream("native")
        if r.get("phase") == "send"
        and r.get("params", {}).get("commandId")
        and r["params"].get("sessionId") == session
    }
    decisions, steers, advice, exits, started = (defaultdict(list) for _ in range(5))
    triggers = {r["key"]: r for r in stream("triggers")}
    offers = {
        _question(r): r.get("event") for r in stream("local-control")
        if r.get("status") == "offered" and r.get("session", session) == session
    }
    checks = {r["key"]: r["result"] for r in stream("game-checks") if r["session"] == session}
    steering = stream("steering")
    exposures = game_shadow.exposures(stream("inputs"), steering, recipient) if recipient else {}
    for s in steering:
        if s["status"] == "accepted":
            steers[str(s["step"])].append(s)
    for a in stream("local-advice"):
        if a.get("status") == "suggestion" and a.get("session") == session:
            advice[str(a["subject"])].append(a)
    for r in dispatch:
        if r["status"] != "queued" or r["key"] not in closed:
            continue
        for at, job, rec in _accepted(r,closed[r["key"]],sent):
            for uid in subjects(job["request"]):
                decisions[str(uid)].append((at, job, rec))
    previous, cases, boundaries, groups = {}, [], [], {}
    for ordinal, e in enumerate(events, 1):
        if ordinal > 1 and (e["kind"] == "start" or e["index"] <= events[ordinal - 2]["index"]):
            boundaries.append(e["at"])
            previous.clear()
        if e["kind"] == left:
            for uid in map(str, e.get("ids", ())):
                exits[uid].append(e["at"])
                for kind in incidents:
                    previous.pop((kind,uid), None)
        if e["kind"] not in incidents:
            continue
        for i, uid in enumerate(map(str, e.get("ids", ()))):
            if eligible is not None and not eligible(e, uid):
                continue
            key = (e["kind"], uid)
            if e["at"] - previous.get(key, -float("inf")) >= quiet:
                started[uid].append(e["at"])
                groups[key] = []
                cases.append((e, uid, f"E{ordinal}.{i + 1}", groups[key]))
            groups[key].append(e)
            previous[key] = e["at"]
    out = []
    for e, uid, ref, group in cases:
        t = e["at"]
        stop = min([t + window, *(v for v in started[uid] if v > t), *(v for v in boundaries if v > t)])
        case = {"case": ref, "event": e["index"], "kind": e["kind"], "frame": e["tick"], "subject": uid}
        if (departure := next((x for x in exits[uid] if t <= x < stop), None)) is not None:
            case["leftMs"] = round((departure - t) * 1000)
        game_shadow.associate(case,advice[uid],e,departure,exposures,stop)
        for at, job, rec in sorted(decisions[uid], key=lambda v: v[0]):
            if not t <= at < stop:
                continue
            k = job["key"]
            evidence = next(((evt,why) for evt in group if evt["at"] <= at and
                             (why:=_aware(job, evt, uid, steers, triggers.get(k, {}), at, offers))), None)
            if evidence:
                source, basis = evidence
                req = job["request"]
                case["order"] = {
                    "key": k,
                    "ms": round((at - t) * 1000),
                    "basis": basis,
                    "sourceEvent": source["index"],
                    "timeKind": "send" if rec["receipt"].get("commandId") in sent else "receipt",
                    "via": (req.get("delegated") or {}).get("via", "react" if req.get("react") else "actor"),
                    "action": req.get("params", {}).get("action", req["method"]),
                    "receipt": rec["receipt"]["status"],
                    "check": checks.get(k),
                }
                break
        out.append(case)
    return {"session": session, "quietSec": quiet, "windowSec": window, "cases": out,
            "windows": game_shadow.windows(out)}


def examples(data, limit=8):
    """Keep both successes and missed windows; group near-simultaneous incidents for space."""
    rows = data["cases"]

    def local(c):
        return c.get("order", {}).get("via") in ("direct-task", "qwen-task", "qwen-mission", "qwen", "react")

    selected = []
    for group in (
        sorted((c for c in rows if game_shadow.missed(c)),
               key=lambda c: (not game_shadow.earlier(c), c["leftMs"])),
        [c for c in rows if local(c)],
        [c for c in rows if "qwen" in c and not c.get("order")],
        sorted(rows, key=lambda c: -c.get("order", {}).get("ms", -1)),
    ):
        used = set()
        for c in group:
            if len(used) >= max(1, limit // 4) or len(selected) == limit:
                break
            if c not in selected and c["event"] not in used:
                used.add(c["event"])
                selected.append(c)
    return selected


PROMPT = (
    "\n以下来自本局事件与同一对象后续回执。ms 从事件算，order 仅表示之后有相关命令，"
    "不保证由它触发或达到目的。same-frame-condition 表示同对象的预设条件在这一帧满足。"
    "leftMs 是离开在册，不能据此判死。事件中的 qwen 字段只是生成的建议，可能来不及看到。"
    "qwen 为首次建议，firstCandidate 为首个初核候选，firstInput 的 inputMs 为首次进入操作者输入的时间。"
    "beforeExitMs 正数表示建议比离队早多少毫秒，负数表示已晚。"
    "shadow 是副官当时只读试想的动作，candidate 仅通过可见性等初核，既未授权执行也没验证后果。"
    "没有列出命令只表示所查窗口内缺少对应证据。可自行评估哪些值得提前安排。想留下的新想法可另填"
    " lessons:[{case:这里的编号,when:适用情况,claim:你的想法,expect:下次看什么来检验}]。"
    "要让下次能实测，可附 probe:{expect:通用公开事实比较式,checkMs:观察窗口}，仅用单层字段或条件计数，排除局内编号。"
    "只作待验证经验，不自动授权。"
)


def trials(database, game, book, session, root):
    """A trial requires explicit adoption, an accepted order and an observation from a later tick."""
    if not database or not Path(database).is_file() or not book:
        return {}
    sources = {c.key: c.source for c in book.cards if c.key.startswith("response-note-")}
    candidates = [
        r
        for r in read_stream(root, "game-checks")
        if r.get("trialOf") in sources
        and r.get("lessonSource") == sources[r["trialOf"]]
        and r["session"] == session
        and r["result"] in ("observed", "not-observed")
        and r["frame"] > r["after"]
    ]
    if not candidates:
        return {}
    dispatch = read_stream(root, "dispatch")
    closed = {r["key"]: r["receipt"] for r in dispatch if r["status"] == "closed"}
    grants = {r["key"]: r["request"].get("delegated") or {} for r in dispatch if r["status"] == "queued"}
    result = {}
    with closing(
        sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.35)
    ) as db:
        for r in candidates:
            key, name = r["key"], r["trialOf"]
            grant = grants.get(key, {})
            observed = probe_of({"expect": r.get("expect"), "checkMs": r.get("checkMs")})
            if (
                closed.get(key, {}).get("status") not in ("submitted", "confirmed")
                or type(r["step"]) is not int
                or grant.get("grantStep") != r["step"]
                or not r.get("role")
                or grant.get("role") != r["role"]
                or not r.get("id")
                or grant.get("id") != r["id"]
                or r.get("via") not in ("qwen-task", "direct-task", "qwen-mission")
                or grant.get("via") != r["via"]
                or grant.get("lessonSource") != r["lessonSource"]
                or grant.get("trialOf") != name
                or not observed
                or probe_of(grant.get("probe")) != observed
            ):
                continue
            latest = db.execute(
                "SELECT source,data FROM game_experience_versions WHERE game=? AND lesson=? "
                "ORDER BY rowid DESC LIMIT 1",
                (game, name),
            ).fetchone()
            if not latest or latest[0] != sources[name]:
                continue
            card = json.loads(latest[1])
            if (
                not card.get("expect")
                or card.get("origin", {}).get("type") != "response-review"
                or observed != card.get("probe")
            ):
                continue
            item = result.setdefault(name, dict(id=name, source=latest[0], card=card, evidence=[]))
            item["evidence"].append(
                {k: r[k] for k in ("step", "key", "expect", "checkMs", "result", "frame", "lessonSource")}
            )
    return result


def review_previous(database, game, session, event, items, verdicts):
    """Only the same controller may review logged expectations. A revision remains untested."""
    from game_experience import GameExperience

    if not event or not items or not isinstance(verdicts, list):
        return []
    changes = []
    reviewed = set()
    for proposed in verdicts:
        if not isinstance(proposed, dict) or not isinstance(proposed.get("id"), str):
            continue
        name = proposed["id"]
        if name in reviewed or name not in items:
            continue
        item = items[name]
        verdict = proposed.get("verdict")
        if verdict not in ("keep", "revise", "retire", "inconclusive"):
            continue
        required = ("reason", "claim", "when", "expect") if verdict == "revise" else ("reason",)
        if not all(isinstance(proposed.get(k), str) and proposed[k].strip() for k in required):
            continue
        if verdict == "revise" and "probe" in proposed and not probe_of(proposed["probe"]):
            continue
        if item["card"]["origin"]["session"] == session:
            continue
        by_step = {e["step"]: e for e in item["evidence"]}
        refs = proposed.get("steps")
        if (
            not isinstance(refs, list)
            or not refs
            or any(type(x) is not int or x not in by_step for x in refs)
        ):
            continue
        if proposed.get("verdict") == "keep" and any(
            e["result"] != "observed" for e in item["evidence"] if e["step"] in refs
        ):
            continue
        evidence = [
            dict(e, probe=probe_of({"expect": e.get("expect"), "checkMs": e.get("checkMs")}), confirmed=True)
            for e in item["evidence"]
            if e["step"] in refs
        ]
        if not item["card"].get("probe") or any(
            e.get("lessonSource") != item["source"] or e["probe"] != item["card"]["probe"] for e in evidence
        ):
            continue
        reviewed.add(name)
        changes.append(
            GameExperience(database).review(
                game,
                item,
                evidence,
                lambda _: dict(proposed, probe=probe_of(proposed.get("probe")), tags=item["card"]["tags"]),
                "response-review:" + str(event),
            )
        )
    return changes


def reflect(controller, last, native, observations, tested, parse, compact, *, collaboration=None):
    """Reuse the task owner's session, after the writer and every worker have joined."""
    controller.actor.resume_for_review()
    controller.step = controller.board.allocate(controller.role.name, last, "reflection")
    body = "对局已结束。只读复盘，不操作、不播报。原生结算 " + compact(native)
    body += PROMPT + compact(observations)
    if collaboration:
        body += (
            "\n以下是协作记录。partial 为真仅覆盖最近一次恢复后的片段，不能外推整局。"
            "paceMs 为不同环节的[中位毫秒,样本数]，"
            "turn 为本人整轮，suggest 是建议计算，toAdvice 从观察到生成建议，choose 是受托判断，"
            "toReceipt 和 fixedReceipt 是从取样到受托、直接预案的提交回执。"
            "qwen 只计副官受托过程，fixed 只计独立直接预案，空项无记录。"
            "armed 是登记，selected 是选中，submitted 是提交，observed 仅表明曾观察到指定预期。"
            "recent 是部分明细。没有受托提交就无法验证执行效果，不从建议、回执或整局胜负推断成败。"
            "结合自身判断，可用 teamwork 字段留一句下次分工时值得回看的原话，也可不留。"
            + (game_shadow.LABELS if "windows" in collaboration else "")
            + compact(collaboration)
        )
    if tested:
        body += (
            "\n以下是你本局明确标注试验过的旧假设，以及执行回执后在新画面核对的情况。"
            "可填 checks:[{id,steps:[登记步骤],verdict:keep或revise或retire或inconclusive,reason}]。"
            "修改时再写 when、claim、expect，可附新的 probe。核对目标与原假设不符或证据不够就保留待定。"
            + compact(
                [
                    {k: x[k] for k in ("id", "evidence")}
                    | {k: x["card"][k] for k in ("when", "claim", "expect")}
                    for x in tested.values()
                ]
            )
        )
    body += "\n只交 JSON，review 为可公开的简短判断。是否留经验由你决定，没有结论可交空对象。"
    reply = controller.validate_answer(
        parse(controller._ask(body, effort="medium", phase="reflection")), last
    )
    result = {k: reply[k] for k in ("review", "lessons", "checks") if k in reply}
    if collaboration and isinstance(reply.get("teamwork"), str) and reply["teamwork"].strip():
        result["teamwork"] = reply["teamwork"]
    return result

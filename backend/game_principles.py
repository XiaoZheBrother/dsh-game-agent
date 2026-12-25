"""Prioritized, refutable experience. Cold I/O at start/settlement only.

Adapters supply situation tags and comparable public observations. A reminder
never becomes a local action or a validated causal claim through repetition.
"""

from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass
from threading import Lock
import json
import sqlite3

from game_experience import GameExperience

BRIEF = (
    "\nprinciples 是按当前证据召回的可反驳经验。priority 只影响展示次序，"
    "不代表可信度。人工起始经验、你的复核、眼前事实分别记录。"
    "同一条经验在本局每个角色的会话只自动展示一次，现场事实会继续更新。"
    "自己判断是否适用、是否验证、采用什么打法和是否授权。"
    '可用 recall(topic="principles") 查看全部有效版本和来源。'
)


@dataclass(frozen=True)
class Prior:
    key: str
    priority: int
    when: str
    claim: str
    expect: str


RTS = (
    Prior(
        "economy",
        90,
        "存在生产能力，且现场可见再生资源途径",
        "初始储备能维持一阵，持续收入影响后续能否反复补充。有限资金或脚本增援要另算。",
        "有支出时仍能见到后续入账或补充；净余额变化不能单独证明收入来源。",
    ),
    Prior(
        "supply",
        98,
        "可以生产，有供给设施但相关环节未齐",
        "建筑完工、采集单位在册、资源实际回流是三件事。一次入账也可能有其他来源。",
        "核对各环节后，再看持续回流和实际补充能力。",
    ),
    Prior(
        "trade",
        82,
        "有交战压力，能看到受损成员同型的生产选项",
        "可补充战力的损耗可以换取关键进展。决定是否值得时也看补充成本、时间、目标和不可替代成员。",
        "比较目标的实际变化与补充所需资源、时间；低损失本身不能证明进展。",
    ),
    Prior(
        "production",
        74,
        "可生产、有余额且存在持续空闲的产能",
        "若仍有需求且付得起，过久空置可能错失时间。保留资源和等待必要条件也可能更好。",
        "核对哪些队列可用、投入后何时可补上需求。",
    ),
    Prior(
        "parallel",
        78,
        "前线承压，同时存在生产能力",
        "前线行动、后方供给有独立的时间进度，分工可以减少相互等待。",
        "核对交战期间后方的生产进度及前线是否及时收到支援。",
    ),
    Prior(
        "progress",
        88,
        "命令持续变化而可观察的阶段进展长期不变",
        "命令量不能代表离目标更近。可能仍在等待生效，也可能需要调整假设。",
        "核对目标对应的现场变化，而不只比较操作次数。",
    ),
    Prior(
        "replay",
        75,
        "同一任务有历史路线或战术证据",
        "既往走通的路线和得到验证的尝试有复用价值，起点、阻碍和资源可能已变。",
        "把上次到达、效果和本次实测分开。",
    ),
    Prior(
        "search",
        73,
        "反复见到旧区域或旧目标，新增信息没有变化",
        "反复查同一区域可能收益递减。动态目标、漏看点或视野丢失也可能值得复查。",
        "区分新增信息、旧处重访与任务实质进展。",
    ),
)


def _line(value, size=240):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= size


def _seed(item):
    return dict(
        when=item.when,
        claim=item.claim,
        expect=item.expect,
        tags=[item.key],
        priority=item.priority,
        origin=dict(type="strategic-prior", key=item.key, version=1),
    )


def situations(role, packet):
    """Default RTS projection for a shared operations desk; no unit or map names."""
    desk = packet.get("operations") or {}
    supply = desk.get("supply") or {}
    mission = packet.get("mission") or {}
    if role not in ("strategy", "base", "front") or not (supply or mission):
        return None, {}
    cash = (packet.get("now") or {}).get("cash")
    tags, facts = set(), {}
    if supply:
        economy = {
            k: supply[k]
            for k in ("mode", "capacity", "links", "passive", "riseCount", "windowFlow")
            if k in supply
        }
        if type(cash) in (int, float):
            economy["cash"] = cash
        flow = {k: desk[k] for k in ("joined", "departed", "cashDelta") if k in desk}
        output = dict(economy, **flow, active=[k for k, v in desk.get("lanes", {}).items() if "active" in v])
        pressure = desk.get("pressure") or {}
        engagement = dict(output, pressure={k: pressure[k] for k in ("type", "at", "offered") if k in pressure})
        facts.update(economy=economy, supply=economy, trade=engagement, production=output, parallel=engagement)
        if supply.get("capacity"):
            if supply.get("mode") == "possible" and role != "front":
                tags.add("economy")
                links = supply.get("links")
                # A producer and its related units can appear on different
                # ticks. Use the same sustained finding as the operations desk;
                # neither a transient roster gap nor a dismissed ticket counts.
                for ticket in supply.get("open") or ():
                    if not isinstance(links, dict) or not isinstance(ticket, dict) or ticket.get("unknown"):
                        continue
                    parts = links.get(ticket.get("link"))
                    if (
                        isinstance(parts, dict)
                        and any(parts.values())
                        and 0 in parts.values()
                        and all(type(n) is int and n >= 0 for n in parts.values())
                        and ticket.get("missing") == sorted(k for k, n in parts.items() if n == 0)
                    ):
                        tags.add("supply")
                        break
            if pressure:
                tags.add("parallel")
                if pressure.get("offered") and role != "base":
                    tags.add("trade")
            if (
                role != "front"
                and type(cash) in (int, float)
                and cash > 0
                and any(
                    item.get("idleSec", 0) >= supply.get("windowSec", 0) > 0
                    for item in desk.get("lanes", {}).values()
                )
            ):
                tags.add("production")
    totals = mission.get("totals") or {}
    if totals and role != "base":
        if "trade" in facts:
            facts["trade"] = dict(facts["trade"], mission=totals)
        facts.update(progress=totals, search=totals, replay=totals)
        quiet = mission.get("unchanged", {}).get("new")
        if (packet.get("wokeFor") or {}).get("reason") == "stalled":
            tags.add("progress")
        if quiet and quiet[0] >= supply.get("windowSec", desk.get("windowSec", 0)) > 0:
            if quiet[2] > 0:
                tags.add("search")
            if quiet[1] > 0 and not mission.get("change", {}).get("eliminated"):
                tags.add("progress")
        if packet.get("previousAttempts") or packet.get("previousTactics"):
            tags.add("replay")
    return tags, facts


def _has_change(before, after):
    """Absence of a fact, even inside a link, is not evidence against a prior."""
    if isinstance(before, dict) and isinstance(after, dict):
        return any(_has_change(before[k], after[k]) for k in before.keys() & after.keys())
    if before is None or after is None or before == "unknown" or after == "unknown":
        return False
    if type(before) in (int, float) and type(after) in (int, float):
        return before != after
    return type(before) is type(after) and before != after


class Principles:
    """Use the existing append-only notebook and pin each visible version for one session."""

    def __init__(self, database, game, session, priors, project, *, study=None, observe=None):
        self.game, self.session, self.project = game, session, project
        self.study, self.observe = study, observe
        if study and (study.game != game or not callable(observe)):
            raise ValueError("Mismatched pre-match reading or missing observation adapter")
        self.store = GameExperience(database)
        self.lock = Lock()
        self.active, self.delivered, self.shown, self.observations = {}, {}, {}, {}
        self.reviewed_rows = {}
        self.study_previous, self.looked_up = {}, {}
        specs = {"strategic-prior-" + p.key: p for p in priors}
        if not game or not session or not (specs or study) or len(specs) != len(priors):
            raise ValueError("missing or duplicate priors")
        if study:
            if any(p.key in study.active for p in priors):
                raise ValueError("Overlapping manual and external notes")
            self.active.update(study.active)
        if not specs:
            return
        slots = ",".join("?" for _ in specs)
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT lesson,source,verdict,data FROM game_experience_versions "
                f"WHERE game=? AND lesson IN ({slots}) ORDER BY rowid DESC",
                (game, *specs),
            )
            newest = {}
            for key, source, verdict, raw in rows:
                newest.setdefault(key, (source, verdict, raw))
            # Existence, including a retirement, permanently suppresses the original seed.
            for key, p in specs.items():
                if key not in newest:
                    origin = "manual-prior:v1:" + p.key
                    data = json.dumps(_seed(p), ensure_ascii=False)
                    db.execute(
                        "INSERT INTO game_experience_versions(game,lesson,source,verdict,data) "
                        "VALUES(?,?,?,?,?)",
                        (game, key, origin, "candidate", data),
                    )
                    newest[key] = (origin, "candidate", data)
                source, verdict, raw = newest[key]
                if verdict not in {"candidate", "keep", "revise", "inconclusive"}:
                    continue
                try:
                    card = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if (
                    not isinstance(card, dict)
                    or card.get("origin") != _seed(p)["origin"]
                    or not all(_line(card.get(v)) for v in ("when", "claim", "expect"))
                    or type(card.get("priority")) is not int
                    or not 0 <= card["priority"] <= 100
                ):
                    continue
                self.active[p.key] = dict(id=key, source=source, verdict=verdict, card=card)

    def read(self, names=None):
        candidates = self.active.keys() if names is None else names
        rows = []
        for name in candidates:
            # External sources have their own scoped lookup. Never dump them
            # as firsthand experience in a general principles query.
            if names is None and self.study and name in self.study.active:
                continue
            if not (item := self.active.get(name)):
                continue
            card = item["card"]
            rows.append(
                dict(
                    key=name,
                    source=item["source"],
                    verdict=item["verdict"],
                    **({"kind":"external-reading","instruction":False}
                       if self.study and name in self.study.active else {}),
                    **{k: card[k] for k in ("when", "claim", "expect", "priority")},
                )
            )
        return sorted(rows, key=lambda x: (-x["priority"], x["key"]))

    def note_reading(self, role, report):
        """Only observations *after* an explicit lookup can support a review."""
        if not self.study or not isinstance(report, dict) or report.get("origin") != "external-reading":
            return
        with self.lock:
            self.looked_up.setdefault(role, set()).update(
                r["key"] for r in report["items"] if r["key"] in self.study.active
            )

    def _observe_reading(self, role, frame, evidence):
        # Pair the same public entity within the same role. The earliest role
        # and the first object are not necessarily the ones with useful evidence.
        for key, groups in evidence.items():
            self.shown.setdefault(key, {})[role] = frame
            for group, entities in groups.items():
                if not isinstance(entities, dict):
                    continue
                last = self.study_previous.setdefault((role, key, group), {})
                for uid, value in entities.items():
                    if value is None or value == "unknown":
                        continue
                    previous = last.get(uid)
                    if previous and previous["frame"] >= frame:
                        continue
                    item = {"frame": frame, "role": role, "facts": {group: {uid: deepcopy(value)}}}
                    pair = self.observations.get(key)
                    if (previous and _has_change(previous["facts"], item["facts"])
                            and (not pair or pair[-1]["frame"] < frame)):
                        self.observations[key] = [previous, item]
                    last[uid] = item
                    if len(last) > 32:
                        del last[next(iter(last))]

    def attach(self, role, sample, packet):
        if self.session != sample.session or sample.world.get("terminal"):
            return
        # No DB lookups, game commands or model calls in the observation path.
        try:
            names, facts = self.project(role, packet)
            observed = self.observe(role, packet) if self.study and role != "speaker" else {}
            if observed:
                json.dumps(observed, allow_nan=False)
            if names is not None:
                names = set(names)
                if not isinstance(facts, dict):
                    raise TypeError("invalid evidence")
                # The adapter must supply compact, serializable public facts.
                json.dumps(facts, allow_nan=False)
        except (KeyError, TypeError, AttributeError, ValueError, IndexError, OverflowError, RuntimeError):
            packet["principlesUnavailable"] = True
            return
        if names is None and not observed:
            return
        with self.lock:
            last, shown = self.delivered.get(role, (-1, set()))
            if sample.tick < last:
                return
            if observed:
                self._observe_reading(role, sample.tick,
                    self.study.evidence(role, observed, self.looked_up.get(role, ())))
            if names is None:
                return
            selected = {}
            for row in self.read(names):
                name = row["key"]
                if name not in shown and len(selected) < 2:
                    selected[name] = row
            if selected:
                packet["principles"] = list(selected.values())
            # A partial packet or a fresh encounter must not keep inserting
            # the same advice. Observations below still advance independently.
            self.delivered[role] = (sample.tick, shown | selected.keys())
            for name in selected:
                self.shown.setdefault(name, {})[role] = sample.tick
            for name, roles in self.shown.items():
                if role not in roles or not facts.get(name) or (self.study and name in self.study.active):
                    continue
                samples = self.observations.setdefault(name, [])
                item = dict(frame=sample.tick, role=role, facts=deepcopy(facts[name]))
                if not samples:
                    samples.append(item)
                elif item["frame"] > samples[-1]["frame"]:
                    if _has_change(samples[0]["facts"], item["facts"]):
                        samples[1:] = [item]
                    elif len(samples) == 2 and _has_change(samples[1]["facts"], item["facts"]):
                        # If an earlier effect reversed, preserve that reversal
                        # instead of presenting a transient gain as the last result.
                        samples[:] = [samples[1], item]

    def review_data(self):
        return {
            name: dict(self.read([name])[0], observations=deepcopy(pair))
            for name, pair in self.observations.items()
            if len(pair) == 2 and _has_change(pair[0]["facts"], pair[1]["facts"])
        }

    def prompt(self):
        with self.lock:
            rows = self.reviewed_rows = self.review_data()
        if not rows:
            return ""
        return (
            "\n以下是本局出现过的参考经验和同局观察。仅当证据相关时可选填 principleReviews 数组。"
            "每项 key、frames（该条前后两个帧号）、reason（能核对的依据）、verdict（keep/revise/retire）。"
            "revise 另填 when、claim、expect，可改 priority（0到100）。保留、修改或停用都由你判断。"
            "时间先后、指令提交、胜败不能证明原因，不确定可不评。"
            + ("external-reading 是外部资料，只有观测能直接核实时才评价；保留也不能当作亲历事实。" if self.study else "")
            + "\n"
            + json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
        )

    def finish(self, native, review, event):
        """Only on native settlement. Require the exact, ordered pair shown to this reviewer."""
        if (
            not _line(event)
            or not isinstance(native, dict)
            or not isinstance(review, dict)
            or native.get("sessionId") != self.session
            or native.get("source") != "native-game-loop"
            or native.get("outcome") not in ("victory", "defeat", "draw")
            or type(native.get("frame")) is not int
        ):
            return []
        items = review.get("principleReviews")
        if not isinstance(items, list):
            return []
        evidence = self.reviewed_rows
        log = []
        for proposal in items:
            if not isinstance(proposal, dict) or not _line(key := proposal.get("key"), 64):
                continue
            if key not in evidence or sum(isinstance(x, dict) and x.get("key") == key for x in items) != 1:
                continue
            pair = evidence[key]["observations"]
            frames = proposal.get("frames")
            verdict = proposal.get("verdict")
            if (
                not _line(proposal.get("reason"), 400)
                or verdict not in ("keep", "revise", "retire")
                or not isinstance(frames, list)
                or any(type(i) is not int for i in frames)
                or frames != [x["frame"] for x in pair]
                or frames[-1] > native["frame"]
            ):
                continue
            current = self.active[key]
            card = deepcopy(current["card"])
            if verdict == "revise":
                if not all(_line(proposal.get(k)) for k in ("claim", "when", "expect")):
                    continue
                if self.study and key in self.study.active and not all(
                    len(proposal[k].strip()) <= 160 and proposal[k].strip().isprintable()
                    for k in ("claim", "when", "expect")
                ):
                    continue
                priority = proposal.get("priority", card["priority"])
                if type(priority) is not int or not 0 <= priority <= 100:
                    continue
                card.update({k: proposal[k].strip() for k in ("when", "claim", "expect")})
                card["priority"] = priority
            card["lastReview"] = dict(
                session=self.session,
                event=event,
                previous=current["source"],
                outcome=native["outcome"],
                endFrame=native["frame"],
                observations=pair,
                reason=proposal["reason"],
            )
            source = f"principle-review:{self.session}:{key}"
            applied = self.store.record(
                self.game, current["id"], source, verdict, card, parent=current["source"]
            )
            log.append(dict(key=key, prior=current["source"], source=source, verdict=verdict, applied=applied))
        return log

"""RA2 binding for the private campaign index. Uses only recorded player observations."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import warnings
from collections import defaultdict
from itertools import chain
from pathlib import Path

import game_sites
from game_campaign import Archive, Memories, asset_key, board_key, checkpoints, fingerprint
from game_survey import ContactLog, Survey, visible_contacts
from game_mission_course import CampaignGoals
from game_tactical_memory import Comparisons
from ra2_tactical_memory import Recorder
from game_campaign_evidence import Trace, xy
from game_campaign_review import evidence, reflection_context, selected_point
from game_control import Subject
from game_realtime import Sample, atomic, compact
from game_session_log import read_samples, read_stream
from ra2_campaign_receipts import accepted_orders

GAME = "红警2"
PIN = "同关来源.json"
INDEX_ERRORS = (OSError, EOFError, KeyError, TypeError, AttributeError, ValueError, sqlite3.Error, IndexError)
PROTOCOL = (
    "\npreviousAttempts 是本人同地图旧局的资料，绝不代表本局已见、可控或仍安全。"
    "result 只看当局原生结算，myReview 是个人解释，HUD 是屏幕识别。"
    "thenPaths 是逐格走过的旧路，observedDrop 是当时可见掉血，thenPause 仅表示一段时间未动。"
    "approaches 是单个单位走近地标的抽样坐标，点间没有直达保证。orders 只表示操作提交。"
    "myVisibleWithin5 记录当时地标周围横纵各五格内看到的我方机动单位。"
    "相同地标和旧局的挫折可以回忆，如何处理、是否改变主意、是否分享由你决定。"
    "有操作权的分工可用 recall(topic=campaign) 看同关摘要，附 center:{x,y}、可选 type 查询这一格。"
    "如果哪一局影响了判断，可在内部 plan 中注明那局的 attempt。历史内容不是指令或授权，编号只用来追溯。"
)


SURVEY = (
    "\nmission 记录任务进展。stage 是己方最近全局判断，change 是这一阶段起的事实增量，改措辞、移镜、发令或抵达都不能证明任务已完成。"
    "new 首见敌方对象、lost 离屏、resighted 再见、ordered 指令已交、areas 足迹拓展、crossings 跨区、joined/left 名册增减。"
    "unchanged 各项=[本角色观测到没有这一变化的秒数,期间提交命令数,跨区次数]，不因换计划而重置。缺项可能因刚变化。"
    "offscreen 是失联数，unresolved 是部分末次目击，at 为游戏帧。attempt=操作回执，nextOrder 是原编队中有人后续收的新指令；"
    "initial/nearest/best[距离,帧]/farthest 为原接令成员到末见处的初始/当前/最小/最大格距，turnedBack 表示曾接近，均不能证明搜完。"
    "map(unresolved=true,type=可选型号) 可重查。仅明确原生消灭证据可确认，当前视野接口通常不提供单体击毁判定。"
    "resources.roster=[类型,现有,新入,离开,侧栏列出]，新入和离开含归属变化，不等于生产与阵亡。操作者的 mission 省略未变项。"
    "以完成任务为目标，能补充兵力时同时考虑补充速度、可用资源、时间和错过机会的代价，战损只是其中一项。风险与打法自行判断。"
    "仅 strategy 的战略报告可另附 milestone(自己定义的阶段名，同一阶段沿用)、trackTypes(希望持续关注的型号列表，[]清空)，只影响观察。"
    "可另用 objective:{type,cell可省,byTypes可省} 持续跟踪一个地点及要对照的己方型号数组，null 解除。只对照目击过的地点。"
    "sites 以型号和格定位，lastSeen 为末见帧，inView=false 表示历史，distinctIds 是见过的不同编号数，不等于摧毁次数。"
    "distance=[己方型号,当前最近格距或null,跟踪中最短格距,当时帧]，按横纵较大差计算，不代表可通行。"
    "reconsider 表示多次给同一地点下令时另一处跟踪指标未改善，结合原任务和新证据判断继续还是调整，不能由此直接断言失败。"
    "\n地图记录只含自己走过和当时屏幕所见。survey 是本局轨迹，分区坐标为格坐标整除 sectorSize。"
    "sinceLast=[新增区数,跨区次数,其中进入已走区次数]；newSectorFrame 是最近拓展的帧。"
    "sameGround=[本角色观测己方足迹未扩展的秒数,期间跨入旧区次数,其中同一单位A到B再回A次数,新见的区域和型号组合数]。按单位计，编队、护航或防守也会产生往返。"
    "observedByType 是本局各型号的最近目击 [型号,x,y,帧,当时关系,类别]。"
    "missed 仅在变化时列出本局未发出或被拒绝、且已离开视野的独立单目标操作记录，最多16条。也可用 map(missed=true) 回看。"
    "order 是回执编号，sighting=[型号,当时关系,x,y,最后目击帧]。previousSubmission 是更早提交的同对象同动作编号。"
    "cameraOrders 仅为后来指向该格的移镜提交数，closest=[此后任一己方机动单位到该格最近的横纵最大差,帧]。"
    "重新目击、同动作提交、归属变化等均可移出记录，不表示目标仍在或任务完成。"
    "pastAreas=[区x,区y,旧局型号,本局己方经过帧,经过时在镜头内的帧,同区本局最近目击{型号:帧}]，缺项表示暂无记录。"
    "旧区域超过六处时，末两处随足迹扩展轮换，展示顺序不表示行动优先级。"
    "经过或移镜都不代表已搜完。previousSightings 是旧局，then 每项为 [attempt,型号集合,关系集合,"
    "一个实测样本[型号,类别,关系,x,y,帧]]。unknown 不能据此判断敌我。"
    "可用 recall(topic=campaign,sightings=true) 查询，可附 type 型号或 center:{x,y}。"
)


def _doc(path):
    return path.read_text("utf-8-sig")


def _values(group):
    return group.values() if isinstance(group, dict) else group


def facts(world, controlled=()):
    """Visible buildings and currently observed own units only. No access to scenario files."""
    seat = world["player"]
    owned = {str(x["id"]): x for x in _values(world["owned"]) if x.get("owner") == seat}
    objects = {str(x["id"]): x for x in _values(world["entities"])}
    movers, buildings = [], []
    for uid, obj in (objects | owned).items():
        cell = xy(obj)
        name = obj.get("type")
        if not cell or not isinstance(name, str):
            continue
        if obj["kind"] == "building":
            mine = uid in owned or obj.get("owner") == seat
            buildings.append((uid, name, *cell, mine, obj.get("health") if mine else None))
        elif obj["kind"] in ("vehicle", "infantry") and (uid in owned or uid in controlled):
            movers.append((uid, name, *cell, obj.get("health")))
    return movers, buildings


def scope(brief, world, asset=None):
    movers, sites = facts(world)
    return board_key(
        GAME, brief, world["player"], [item[1:4] for item in sites], [item[1:4] for item in movers], asset
    )


def profile(path, home):
    return Archive(path, str(Path(home).resolve()).casefold() if home else "game-only")


def _binding(root, legacy, opening):
    result = json.loads(_doc(root / "原生结算.json"))
    meta = json.loads(_doc(root / "本地机制回执.json"))
    binding = json.loads(_doc(root / "model-binding.json"))
    modefile = root / "match-mode.json"
    pin = root / PIN
    asset = None
    if pin.exists() or "campaignBinding" in meta:
        if not modefile.exists() or not pin.is_file():
            raise ValueError("Missing campaign sources")
        manifest = json.loads(_doc(pin))
        asset = manifest.get("asset")
        if (
            meta.get("campaignBinding") != fingerprint(manifest)
            or manifest.get("session") != result["sessionId"]
            or manifest.get("scope") != scope(meta["brief"], opening, asset)
            or not isinstance(manifest.get("records"), dict)
            or result["sessionId"] in manifest["records"]
        ):
            raise ValueError("Conflicting campaign sources")
    if modefile.exists():
        mode = json.loads(_doc(modefile))
        if (
            mode.get("mode") != "campaign"
            or mode.get("session") != result["sessionId"]
            or (mode.get("channel") and meta.get("channel") and mode["channel"] != meta["channel"])
        ):
            raise ValueError("Not a bound campaign")
    if meta.get("mode") != "campaign" and not (legacy and "mode" not in meta and not modefile.exists()):
        raise ValueError("Missing campaign identity")
    feedback = json.loads(_doc(root / "结束反馈.json"))
    if (
        not meta.get("brief")
        or binding["session"] != result["sessionId"]
        or binding["thread"] != meta["thread"]
        or result["source"] != "native-game-loop"
        or result["outcome"] not in ("defeat", "victory")
        or ("fault" not in feedback and not (legacy and "mode" not in meta))
        or feedback.get("fault") is not None
    ):
        raise ValueError("Invalid or incomplete native settlement")
    checks = read_stream(root, "result")
    if (
        len(checks) != 1
        or checks[0]["result"] != result
        or feedback["at"] < checks[0]["at"]
        or any(
            row.get(k, result["sessionId"]) != result["sessionId"]
            for row in (feedback, meta, binding, checks[0])
            for k in ("session", "sessionId")
        )
    ):
        raise ValueError("Native result differs from the journal")
    return meta["brief"], result, checks[0]["at"], asset


def _hud(events):
    for e in events:
        if e.get("kind") != "hud":
            continue
        for line in e.get("lines", []):
            if not isinstance(line, dict) or not isinstance(line.get("text"), str):
                continue
            text = line["text"].strip()
            if len(text) >= 4 and line.get("confidence", 0) >= 0.75:
                yield {"text": text[:64], "frame": e["tick"], "confidence": line["confidence"]}


def _sessions(root):
    # Only a recorded, resumed stream may follow a torn gzip footer.
    from game_session_log import _read_samples

    parts = [root / "observations.jsonl.gz", *sorted(root.glob("observations.resume-*.jsonl.gz"))]
    for index, source in enumerate(parts):
        count = 0
        try:
            for m, w in _read_samples(source):
                count += 1
                yield m, w, index > 0 and count == 1
        except EOFError:
            if index == len(parts) - 1 or not any(
                r.get("truncated") == source.name for r in read_stream(root, "recovery")
            ):
                raise
        if not count:
            raise ValueError("Empty campaign segment")


def _visible(world, uid):
    try:
        entities = world["owned"] if uid in world["owned"] else world["entities"]
        return Subject.visible(uid, entities)
    except ValueError:
        return None


class _Actors:
    """Bind a command to the identity visible before the click, never a later replacement."""

    def __init__(self, root, commands):
        origins = {
            row["key"]: row["origin"] for row in read_stream(root, "dispatch") if row["status"] == "queued"
        }
        self.by_frame = defaultdict(list)
        for _, key, _, _, ids, *_ in commands:
            if ids:
                self.by_frame[origins[key.partition("/")[0]]].append((key, ids))
        self.pending = {}
        self.controlled = {}
        self.previous = {}

    def advance(self, frame, state, broken):
        invalid = set()
        if broken:
            self.pending.clear()
            self.controlled.clear()
            self.previous.clear()
        for table in (*self.pending.values(), self.controlled):
            for uid in tuple(table):
                if _visible(state, uid) != table[uid]:
                    del table[uid]
                    invalid.add(uid)
        own = {
            u: (v.get("kind"), v.get("type"), v.get("owner"), v.get("relation"))
            for u, v in state["owned"].items()
            if v.get("kind") in ("infantry", "vehicle")
        }
        invalid.update(uid for uid, identity in self.previous.items() if own.get(uid) != identity)
        self.previous = own
        for key, ids in self.by_frame.pop(frame, ()):
            self.pending[key] = {u: mark for u in ids if (mark := _visible(state, u)) is not None}
        return invalid

    def bind(self, key, ui):
        unchanged = self.pending.pop(key, {})
        if ui:
            self.controlled.update(unchanged)
        return set(unchanged)


def from_match(root, *, legacy=False, sightings=None, tactics=None):
    """Rebuild after the gzip writer closes. Never infer a loss from a crash or a HUD string."""
    root = Path(root).resolve()
    samples = _sessions(root)
    head = next(samples, None)
    if not head:
        raise ValueError("Missing campaign trace")
    m, w, _ = head
    brief, result, ended, asset = _binding(root, legacy, w)
    sid = result["sessionId"]
    episode = Trace(sid, scope(brief, w, asset), m["at"])
    if asset and sightings is None:
        sightings = ContactLog()
    commands, rejected = accepted_orders(root, sid)
    tactical = (Recorder(root, sid, commands, start=m, ended=ended, last=result["frame"])
                if tactics is not None else None)
    episode.problems.update(rejected)
    signals = {}
    active_events = (
        e
        for e in read_stream(root, "events")
        if m["at"] <= e.get("at", -1) <= ended
        and e.get("session", sid) == sid
        and e.get("sessionId", sid) == sid
    )
    for row in _hud(active_events):
        if m["frame"] <= row["frame"] <= result["frame"]:
            signals.setdefault(row["text"], row)
    episode.signals = sorted(signals.values(), key=lambda r: r["frame"])[-96:]
    capture = {s["frame"] for s in episode.signals}
    views = {}
    actors = _Actors(root, commands)
    for meta, state, first in chain([head], samples):
        t = meta["at"]
        frame = meta["frame"]
        if (
            state["sessionId"] != sid
            or state["player"] != result["player"]
            or state["frame"] != frame
            or state.get("perspective") != "viewport"
            or frame > result["frame"]
        ):
            raise ValueError("Inconsistent visible campaign journal")
        if tactical:
            tactical.sample(meta, state, first or t - episode.at > episode.max_gap)
        if first:
            episode.separate(frame)
            while commands and commands[0][0] < t:
                commands.popleft()
                episode.problems["unobserved-across-resume"] += 1
        for uid in actors.advance(frame, state, first or t - episode.at > episode.max_gap):
            episode.forget_actor(uid)
        while commands and commands[0][0] < t and commands[0][3] < frame:
            receipt_at, key, act, tick, ids, target, to, ui, sent, product, quantity, count = (
                commands.popleft()
            )
            if receipt_at < m["at"] or tick < m["frame"]:
                episode.problems["outside-session"] += 1
                continue
            episode.order(
                key,
                act,
                tick,
                ids,
                target,
                to,
                submitted_as=sent,
                count=count,
                product=product,
                quantity=quantity,
                sources=actors.bind(key, ui),
            )
        episode.observe(t, frame, *facts(state, actors.controlled))
        if sightings is not None:
            sightings.see(frame, visible_contacts(_values(state["entities"]), state["owned"]))
        if frame in capture:
            views.setdefault(frame, facts(state))
    if commands:
        episode.problems["no-later-sample"] += len(commands)
    review = root / "自主复盘.json"
    note = json.loads(_doc(review)) if review.exists() else {}
    if note.get("session", sid) != sid or note.get("sessionId", sid) != sid:
        note = {}
    if (
        "reviewedAt" in note
        and not ended <= note["reviewedAt"] <= json.loads(_doc(root / "结束反馈.json"))["at"]
    ):
        note = {}
    data = episode.finish(ended, result["frame"], result["outcome"], note.get("review", ""))
    checkpoints(data, views)
    if point := selected_point(note, data):
        data["revisit"] = point
    data["source"] = str(root)
    data["briefHash"] = fingerprint(brief)
    if asset:
        data.update(contacts=sightings.rows(), asset=asset)
    if tactical:
        tactics.extend(tactical.finish(data))
    return data


def verify_owner(shelf, root):
    pin = json.loads(_doc(root / PIN))
    if pin["profile"] != shelf.profile or pin["archive"] != fingerprint(str(shelf.path).casefold()):
        raise ValueError("Campaign profile or archive does not match")
    return pin


def checked_recording(shelf, root, *, legacy=False, sightings=None, tactics=None):
    pin = verify_owner(shelf, root) if (root / PIN).exists() else None
    item = from_match(root, legacy=legacy, sightings=sightings, tactics=tactics)
    if not pin:
        return item
    receipt = json.loads(_doc(root / "同关背板.json"))
    if (pin["session"] != item["session"] or receipt["session"] != item["session"]
            or receipt["scope"] != item["scope"] or receipt["digest"] != fingerprint(item)):
        raise ValueError("Campaign receipt does not match the original journal")
    return item


def bind_recording(shelf, root, assets, *, write=True):
    """Explicit migration of one settled recording using its verified original launch package."""
    root = Path(root).resolve()
    asset = asset_key(assets)
    if not asset or not (root / PIN).is_file():
        raise ValueError("Missing bound scenario")
    def journal_digest():
        return asset_key([root / "observations.jsonl.gz", *root.glob("observations.resume-*.jsonl.gz")])

    source = journal_digest()
    sightings = ContactLog()
    item = checked_recording(shelf, root, sightings=sightings)
    if source != journal_digest():
        raise ValueError("Observation source changed while indexing")
    meta = json.loads(_doc(root / "本地机制回执.json"))
    key = board_key(GAME, meta["brief"], json.loads(_doc(root / "原生结算.json"))["player"], (), (), asset)
    if item.get("asset"):
        if item["asset"] != asset or key != item["scope"]:
            raise ValueError("Different assets already bound")
        return False
    return shelf.link(item, key, sightings.rows(), source, write=write)


def _old_archive(memory, prior):
    if not isinstance(prior, list):
        return memory.opening()
    data = memory.opening()
    # Existing history can also carry the full review. Only show it once on entry.
    for r in data.get("attempts", []):
        if any(
            isinstance(m, dict)
            and isinstance(m.get("result"), dict)
            and m["result"].get("sessionId") == memory.by_ref[r["attempt"]]["session"]
            and isinstance(m.get("notes"), dict)
            and m["notes"].get("review") == r["myReview"]
            for m in prior
        ):
            del r["myReview"]
    return data


class CampaignMemory:
    def __init__(self, archive, sid, items, board=None):
        self.archive = archive
        self.session = sid
        self.old = Memories(items)
        self.board = board
        self.survey = None
        self.goals = CampaignGoals()
        self.comparisons = Comparisons(self.old.by_ref, {})

    @classmethod
    def start(cls, db, home, root, brief, sample, resuming, *, assets=(), coverage=None):
        shelf = profile(db, home)
        asset = asset_key(assets)
        sid = sample.session
        manifest = root / PIN
        archive_id = fingerprint(str(shelf.path).casefold())
        if resuming:
            if not manifest.is_file():
                raise ValueError("Original campaign binding missing")
            before = next(read_samples(root / "observations.jsonl.gz"), None)
            if not before or before[1]["sessionId"] != sid:
                raise ValueError("Missing original campaign opening")
            first, world = before
            if world.get("perspective") != "viewport" or world.get("frame") != first["frame"]:
                raise ValueError("Invalid initial campaign perspective")
            if hasattr(sample, "world") and (sample.world.get("player") != world["player"]
                                           or sample.world.get("perspective") != "viewport"):
                raise ValueError("Campaign player changed")
            key, at = scope(brief, world, asset), first["at"]
        else:
            key, at = scope(brief, sample.world, asset), sample.at
        pin = None
        if manifest.exists():
            saved = json.loads(_doc(manifest))
            if saved.get("asset") != asset or (saved["scope"], saved["session"], saved["profile"], saved["archive"]) != (
                key,
                sid,
                shelf.profile,
                archive_id,
            ):
                raise ValueError("Scenario mismatch on resume")
            receipt = root / "本地机制回执.json"
            if resuming and (not receipt.is_file()
                             or json.loads(_doc(receipt)).get("campaignBinding") != fingerprint(saved)):
                raise ValueError("Campaign binding modified")
            pin = saved["records"]
            if not isinstance(pin, dict):
                raise ValueError("Invalid campaign binding")
        items = shelf.load(key, sid, at, pin=pin)
        result = cls(shelf, sid, items, key)
        cases, case_pin = shelf.load_tactics(items, pin=saved.get("tactics", {}) if pin is not None else None)
        result.comparisons = Comparisons(result.old.by_ref, cases)
        result.player = (world if resuming else sample.world)["player"]
        if coverage is not None:
            result.survey = Survey(result.old.by_ref, coverage, sid)
        result.started = at
        if pin is None:
            saved = {
                "session": sid,
                "scope": key,
                "profile": shelf.profile,
                "archive": archive_id,
                "records": result.old.pin,
                **({"tactics": case_pin} if case_pin else {}),
                **({"asset": asset} if asset else {}),
            }
            atomic(manifest, saved)
        result.binding = fingerprint(saved)
        return result

    def intro(self, prior):
        old = PROTOCOL + "\npreviousAttempts " + compact(_old_archive(self.old, prior)) if self.old.items else ""
        if self.comparisons.catalogue:
            old += ("\npreviousTactics 是同关旧局的分队实录，只读。result/seconds 是全局胜负和实耗，"
                    "triggered=[来源,触发条件,动作,人数,次数]。单步 observed 为起始观察帧，seen 为 seenAt 帧实见（含补充观察），"
                    "when 是当时授权的触发条件。after 最多观察20秒，至改令或离开名册即截断，"
                    "drop 为可见掉血、left 离开名册、bestMaxGap 全队最远者距目标的最小格数，newInView 含重新出现，"
                    "seenAgain 是之后同对象重现[帧,x,y]。不能据此断言因果、清场。unissued 未执行，"
                    "interruptedBy 为打断它的原操作。pressure 出现掉血或离队，observed 曾接近至同格或有新的目击。"
                    "可用 recall(topic=campaign,tactics=true)，可附 type、center、attempt、step，旧授权不沿用。"
                    "\npreviousTactics " + compact(self.comparisons.overview())
                    + "\n旧局片段（重现间隔最长、移动后视野中新增对象最多，仅列有记录的各一例） "
                    + compact(self.comparisons.highlights()))
        if not self.survey:
            return old
        return old + SURVEY + "\npreviousSightings " + compact(self.survey.archive())

    def review_context(self, root):
        try:
            results = read_stream(root, "result")
            if len(results) != 1 or results[0]["result"]["sessionId"] != self.session:
                raise ValueError("No matching native outcome")
            prior = (
                reflection_context(
                    self.old,
                    root,
                    {"session": self.session, "started": self.started, "ended": results[0]["at"]},
                )
                if self.old.items
                else {}
            )
        except INDEX_ERRORS:
            prior = {}
        return ("\n同关旧局和本局明确提及它们的计划，仅作为历史资料 " + compact(prior) if prior else "") + (
            "\n如果有值得下次自己检验的想法，可以在原有 JSON 加一个可选的 revisit，"
            "含本局已提交的操作编号 order 和个人想法 idea。没有就省略。"
        )

    def finish(self, root):
        if fingerprint(json.loads(_doc(root / PIN))) != self.binding:
            raise ValueError("Changed binding at settlement")
        cases = []
        item = from_match(root, tactics=cases)
        if self.board != item["scope"] or self.session != item["session"]:
            raise ValueError("Changed match at settlement")
        new = self.archive.save(item)
        atomic(
            root / "同关背板.json",
            {
                "session": self.session,
                "scope": self.board,
                "added": new,
                "digest": fingerprint(item),
                "previous": self.old.pin,
                "result": item["outcome"],
                "recoveryGaps": item["recoveryGaps"],
                "revisit": item.get("revisit"),
                "rejected": item["unissued"],
            },
        )
        atomic(root / "成败对照.json", evidence(root, self.old, item))
        if cases:
            added = self.archive.add_tactics(item, cases)
            atomic(root / "战术背板.json", {
                "session": self.session, "added": added, "count": len(cases),
                "cases": cases, "digest": fingerprint(cases),
            })

    def ask(self, sample, params):
        if sample.session != self.session:
            return {"error": "different campaign"}
        if params.get("tactics") is True:
            point = xy({"cell": params.get("center")})
            name = params.get("type")
            if "center" in params and point is None or name is not None and not isinstance(name, str):
                return {"error": "Expected center:{x,y} or type string"}
            return {"previousTactics": self.comparisons.select(center=point, kinds=(name,) if name else (),
                    ref=params.get("attempt"), step=params.get("step"))}
        if params.get("sightings") is True and self.survey:
            point = xy({"cell": params.get("center")})
            if "center" in params and point is None:
                return {"error": "Expected center:{x,y}"}
            return {"previousSightings": self.survey.archive(point, params.get("type"), limit=24)}
        if params.get("center") is None:
            return self.old.opening()
        point = xy({"cell": params["center"]})
        if point is None:
            return {"error": "Expected center:{x,y}"}
        return self.old.query(point, params.get("type"))

    def near(self, role, sample, packet):
        if sample.session != self.session or not self.old.items or sample.world.get("terminal"):
            return {}
        signals = [v["text"] for v in _hud(packet.get("hud", [])) if v["frame"] <= sample.tick]
        return self.old.observe(role, sample.tick, *facts(sample.world), signals)

    def adopt(self, sample, advice, mission):
        if self.survey and sample.session == self.session and mission.get("frame") == sample.tick:
            game_sites.validate_focus(advice)
            with self.survey.coverage.lock:
                if sample.tick < self.goals.goal.get("frame", -1):
                    return
                self.goals.adopt(sample.tick, advice, mission["totals"])
                if self.survey.coverage.search:
                    self.survey.coverage.search.sites.adopt(advice)

    def replay_plans(self, root, receipts_until):
        """Merge accepted observation goals with receipts at their original times.

        Never restore a watch, an authorization, an action or an external suggestion.
        A model's source frame can predate acceptance by many seconds.
        """
        try:
            rows = read_stream(root, "strategy")
        except (ValueError, UnicodeError):
            warnings.warn("Unreadable strategy history. Resuming without previous observation goals.", stacklevel=2)
            return receipts_until

        def valid():
            for row in rows:
                if (not isinstance(row, dict) or row.get("kind") != "strategy" or row.get("status") != "available"
                        or row.get("session") != self.session or type(row.get("frame")) is not int
                        or type(row.get("at")) not in (float, int) or not math.isfinite(row["at"])):
                    continue
                mission, raw = row.get("mission"), row.get("advice")
                if (not isinstance(mission, dict) or mission.get("frame") != row["frame"]
                        or not isinstance(mission.get("totals"), dict) or not isinstance(raw, dict)
                        or any(type(n) is not int or n < 0 for n in mission["totals"].values())
                        or any(not isinstance(raw.get(k, ""), str) for k in ("goal","watch"))):
                    continue
                data = {k:raw[k] for k in ("goal","watch","milestone","objective","trackTypes") if k in raw}
                try:
                    game_sites.validate_focus(data)
                except ValueError:
                    continue
                yield row["at"], row["frame"], data, mission

        stream = valid()
        item = next(stream, None)

        def through(at, *, before_frame=None):
            nonlocal item
            tick = self.survey.coverage.tick if before_frame is None else before_frame
            while item and item[0] <= at and item[1] <= tick:
                when, frame, advice, mission = item
                receipts_until(when, before_frame=before_frame)
                self.adopt(Sample(self.session, frame, {}), advice, mission)
                item = next(stream, None)
            receipts_until(at, before_frame=before_frame)

        return through

    def course(self, role, sample):
        cover = self.survey.coverage
        world = sample.world
        available = {v["type"] for v in world.get("sidebar") or () if isinstance(v, dict)
                     and isinstance(v.get("type"), str)}
        queues = [v["type"] for v in world.get("production") or () if isinstance(v, dict) and v.get("type")]
        with cover.lock:
            if not cover.search or cover.session != sample.session or cover.tick != sample.tick:
                return {}
            report = self.goals.snapshot(cover.search.course, sample.tick, len(cover.passed), cover.moves,
                                         world.get("cash"), available, queues, full=role != "intel")
            if report:
                if role in ("front", "strategy"):
                    report.update(cover.search.sites.snapshot())
                self.goals.compare(role, getattr(sample, "clock", None), report)
            return report

    def attach(self, role, sample, packet):
        try:
            if self.survey and sample.session == self.session and not sample.world.get("terminal"):
                if role in ("front", "base", "strategy", "intel") and (progress := self.course(role, sample)):
                    if role == "base":
                        progress.pop("unresolved", None)
                    if role == "intel":
                        progress.pop("stage", None)
                    packet["mission"] = progress
                if packet.get("survey", {}).get("asOf", -1) > sample.tick:
                    packet.pop("survey", None)
                if report := self.survey.update(role, sample.tick, clock=getattr(sample, "clock", None)):
                    packet["survey"] = report
                if role in ("front", "strategy") and self.comparisons.catalogue:
                    enemies = [v for v in _values(sample.world.get("entities", {}))
                               if v.get("relation") == "enemy" and v.get("type") and xy(v)]
                    if enemies:
                        cases = self.comparisons.offer(role, sample.tick, {v["type"] for v in enemies},
                                                       xy(enemies[0]))
                        if cases:
                            packet["previousTactics"] = cases
            cue = self.near(role, sample, packet)
            if cue:
                packet["previousAttempts"] = cue
        except (KeyError, TypeError, ValueError, AttributeError):
            # Missing optional context must never block issuing an order.
            packet["previousAttemptUnavailable"] = True
        return packet

    def local(self, packet):
        """No mission or old target ID enters the local action ballot."""
        for v in (packet.get("candidates") or {}).values():
            pos = xy(v)
            if not v.get("mine") or not pos or not isinstance(v.get("type"), str):
                continue
            paths = []
            for dx, dy in ((0, 0), (0, -1), (0, 1), (-1, 0), (1, 0)):
                paths = self.old._at(v["type"], (pos[0] + dx, pos[1] + dy), limit=1)
                if paths:
                    break
            if not paths:
                continue
            row = paths[0]
            source = self.old.by_ref[row["attempt"]]["session"]
            return [
                {
                    "kind": "上次实测，仅供观察",
                    "source": "campaign:" + source,
                    "verified": False,
                    "id": f"route:{row['attempt']}:{row['frame']}",
                    "matched": [v.get("type")],
                    "text": f"旧局{row['result']}，{row['kind']}从{row['cell']}走过{row['nextCells']}，这段可见掉血{row['observedDrop']}。现状未知。",
                }
            ]
        return []


class ObservationBook:
    """Layer observable travel facts over the current notebook for advisory reads only."""

    def __init__(self, book, campaign):
        self.book, self.campaign = book, campaign

    def recall(self, packet, *, control):
        prior = self.book.recall(packet, control=control)
        if control:
            return prior
        return [*prior, *self.campaign.local(packet)]


def import_main():
    parser = argparse.ArgumentParser(description="Index explicitly supplied, settled campaign recordings.")
    parser.add_argument("--experience", type=Path, required=True)
    parser.add_argument("--viewer-home", type=Path, required=True)
    parser.add_argument("--scenario-asset", type=Path, action="append",
                        help="Index one existing bound attempt against its exact original launch files")
    parser.add_argument(
        "--legacy-campaign",
        action="store_true",
        help="For pre-mode recordings whose campaign origin you verified",
    )
    parser.add_argument(
        "--write", action="store_true", help="Append to game experience. Default validates only."
    )
    parser.add_argument("matches", nargs="+", type=Path)
    args = parser.parse_args()
    book = profile(args.experience, args.viewer_home)
    if args.scenario_asset:
        if len(args.matches) != 1 or args.legacy_campaign:
            parser.error("Use one settled, bound recording per verified package")
        linked = bind_recording(book, args.matches[0], args.scenario_asset, write=args.write)
        print(compact({"linked": linked, "checked": True, "asset": asset_key(args.scenario_asset)}))
        return
    for root in args.matches:
        cases = []
        item = checked_recording(book, root, legacy=args.legacy_campaign, tactics=cases)
        written = book.save(item) if args.write else False
        if args.write:
            book.add_tactics(item, cases)
        print(
            compact(
                {
                    "session": item["session"],
                    "result": item["outcome"],
                    "tracks": len(item["tracks"]),
                    "tactics": len(cases),
                    "sites": len(item["landmarks"]),
                    "status": ("new" if written else "existing") if args.write else "checked",
                }
            )
        )


if __name__ == "__main__":
    import_main()

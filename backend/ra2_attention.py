"""Public RA2 observations for the game-independent watch and order binding interfaces."""

import json
import math

from game_context import rows
from game_control import Subject

HELP = """
reservations 中 source 是你之前提交进驻的回执，名单只代表当时所选，不能证明都进去了。若已决定撤出后的操作，可以在同一组 steps 的 evacuate 后紧接 order-group，给第二项写 membersFrom:"进驻回执ID"、after:"observed"、expiresMs（自登记起），params 里只写 action 和目标，不再填 units。只有原名单全部重新在册、可见且身份和目标不变才继续。也可以直接自己列出已知 ID 和条件。基地单项 act 的 repair 可在步骤层加 locate:true，明确允许为这次操作先定位自己的建筑再复核。没有授权就不移动镜头。"""


def entities(view, key):
    return {str(o["id"]): o for o in rows(view.get(key))}


def route(role, event, sample, restricted):
    kind = event["kind"]
    if role.name == "base":
        if kind in ("production-ready", "support-change", "joined", "capacity-open", "capacity-loss", "supply-review", "focus-met"):
            return True
        if kind in ("damage", "roster-left"):
            return "building" in event.get("kinds", [])
        return False
    if role.name == "front":
        return kind in ("damage", "contact", "roster-left", "joined") or (
            not restricted and kind in ("production-ready", "support-change")
        )
    if restricted:
        return False
    return kind in role.wake and kind not in ("left-view", "read-error")


def validate_extensions(item):
    p = item.get("params", {})
    if "locate" in item and not (
        item["locate"] is True
        and item["method"] == "act"
        and set(p) == {"action", "unit"}
        and p["action"] == "repair"
    ):
        raise ValueError("locate is only for one explicit repair subject")
    if "membersFrom" in item and not (
        isinstance(item["membersFrom"], str)
        and item["method"] == "order-group"
        and item.get("after") == "observed"
        and item.get("expiresMs", 0) > 0
        and (
            p.get("action") == "attack"
            and set(p) == {"action", "target"}
            or p.get("action") in ("move", "attack-move")
            and set(p) == {"action", "cell"}
        )
    ):
        raise ValueError("membersFrom requires after:observed, expiresMs and only a target or cell")


def previous_members(source):
    p = source.request["params"]
    return [str(i) for i in (p.get("units") or [p.get("unit")])]


def recheck_entry(before, view, ids, target):
    """Check any publicly known identities before issuing an interaction."""
    if before.get("player") != view.get("player"):
        raise ValueError("entry player changed")
    original = entities(before, "entities") | entities(before, "owned")
    own = entities(view, "owned")
    for i in ids:
        if own[i].get("owner") != view["player"]:
            raise ValueError("entry unit ownership changed")
        if i in original and Subject.visible(i, original) != Subject.visible(i, own):
            raise ValueError("entry unit changed")
    current = entities(view, "entities")[target]
    # The engine shares the attack primitive with enter-building. A request
    # to enter never authorizes an attack on a newly occupied building.
    if current.get("relation") in ("enemy", "hostile"):
        raise ValueError("entry building is hostile")
    if target in original:
        prior = original[target]
        if any(prior.get(k) != current.get(k) for k in ("kind", "type", "cell")):
            raise ValueError("entry building changed")
        if (
            prior.get("owner") != current.get("owner")
            and current.get("owner") != view["player"]
            and current.get("relation") != "neutral"
        ):
            raise ValueError("entry building control changed")


def checked_roster(view, ids, target):
    """Save just the public identities at the time the entry order passes preflight."""
    own = entities(view, "owned")
    obj = entities(view, "entities")[target]
    # Attaching evidence is optional for a single order. Missing metadata must
    # only disable later reuse, never change the adapter's original action.
    if not obj.get("cell") or not obj.get("type") or type(view.get("player")) is not int:
        return None
    try:
        members = [vars(Subject.visible(i, own)) for i in ids]
    except ValueError:
        return None
    return {
        "session": view["sessionId"],
        "frame": view["frame"],
        "player": view["player"],
        "building": {k: obj[k] for k in ("id", "kind", "type", "cell")},
        "members": members,
    }


def _source_identities(source, target, members):
    receipt = getattr(source, "receipt", None) or {}
    if "checkedRoster" not in receipt:
        # Older receipts lack the dispatch snapshot. Never infer an absent member.
        return entities(source.origin.world, "owned"), entities(source.origin.world, "entities").get(target, {})
    record = receipt["checkedRoster"]
    if not record:
        raise ValueError("entry receipt lacks a complete public roster")
    b = record["building"]
    if (
        receipt.get("status") != "submitted"
        or record["session"] != source.origin.session
        or record["player"] != source.origin.world.get("player")
        or record["frame"] != receipt.get("checkedFrame")
        or not source.origin.tick <= record["frame"] <= source.last_known_tick
        or b.get("kind") != "building"
        or str(b.get("id")) != target
        or [str(row["id"]) for row in record["members"]] != members
    ):
        raise ValueError("entry receipt does not match the verified selection")
    return {row["id"]: row for row in record["members"]}, b


def _members(source, obj, sample):
    if (
        source.origin.session != sample.session
        or source.request["method"] != "garrison"
        or source.last_known_tick >= sample.tick
    ):
        raise ValueError("member source must be an earlier garrison of this match")
    members = previous_members(source)
    now = entities(sample.world, "entities")
    here = entities(sample.world, "owned")
    if (
        obj != str(source.request["params"]["target"])
        or not members
        or len(members) != len(set(members))
        or now.get(obj, {}).get("kind") != "building"
        or now[obj].get("relation") in ("enemy", "hostile")
        or any(i in here or i in now for i in members)
    ):
        raise ValueError("source building or absent group cannot be verified")
    old, old_obj = _source_identities(source, obj, members)
    if old_obj.get("type") != now[obj].get("type") or old_obj.get("cell") != now[obj].get("cell"):
        raise ValueError("building changed")
    if any(
        old.get(i, {}).get("owner") != sample.world.get("player") or old[i]["kind"] != "infantry" for i in members
    ):
        raise ValueError("cannot verify previous members")
    # Freeze the public identity to compare again at dispatch. No raw model-supplied bindings.
    return {i: vars(Subject.visible(i, old)) for i in members}


def bind_members(step, previous, source, sample):
    """Never infer members from proximity, type or a future spawn."""
    if previous["method"] != "evacuate":
        raise ValueError("observed exit required")
    p = previous["params"]
    identities = _members(source, str(p.get("building", p.get("unit"))), sample)
    members = list(identities)
    params = dict(step["params"], units=members)
    rule = dict(step.get("when", {}))
    visible = list(dict.fromkeys([*map(str, rule.get("visible", [])), *members]))
    if "target" in params:
        target = str(params["target"])
        if target in members or target in entities(sample.world, "owned"):
            raise ValueError("invalid group target")
        identities[target] = vars(Subject.visible(target, entities(sample.world, "entities")))
        if target not in visible:
            visible.append(target)
    return dict(step, params=params, when=dict(rule, visible=visible), boundMembers=identities)


def check_members(request, view):
    if "membersFrom" not in request:
        return
    own, seen = (entities(view, k) for k in ("owned", "entities"))
    members = set(request["params"]["units"])
    keys = members.copy()
    if "target" in request["params"]:
        keys.add(str(request["params"]["target"]))
    if not members or keys != set(request.get("boundMembers", {})):
        raise ValueError("incomplete bound group")
    for uid, identity in request["boundMembers"].items():
        if vars(Subject.visible(uid, seen)) != identity:
            raise ValueError("bound subject or target changed")
        if uid in members and (vars(Subject.visible(uid, own)) != identity or identity["owner"] != view["player"]):
            raise ValueError("group ownership changed")


def _latest(jobs):
    latest = {}
    for job in jobs:
        if job.request.get("method") not in ("evacuate", "garrison"):
            continue
        if not job.receipt or job.receipt["status"] not in ("submitted", "confirmed", "unknown", "partial"):
            continue
        p = job.request["params"]
        key = str(p["target"] if job.request["method"] == "garrison" else p.get("building", p.get("unit")))
        if key not in latest or job.completed_cursor > latest[key].completed_cursor:
            latest[key] = job
    return latest


def current_member_source(source, jobs):
    return (
        source.request.get("method") == "garrison"
        and _latest(jobs).get(str(source.request["params"]["target"])) is source
    )


def continuations(loop, sample, packet):
    if not loop.role.camera:
        return
    with loop.rt.cv:
        latest = _latest(loop.rt.by_id.values())
    records = []
    for key, job in latest.items():
        if (
            not loop.mine(job.key)
            or job.request["method"] != "garrison"
            or job.receipt["status"] not in ("submitted", "confirmed")
        ):
            continue
        try:
            ids = list(_members(job, key, sample))
        except (ValueError, TypeError, KeyError):
            continue
        records.append({"source": job.key, "building": key, "ids": ids})
    if records:
        packet["reservations"] = records


def distance(p, q):
    return max(abs(p["x"] - q["x"]), abs(p["y"] - q["y"]))


def proximity(d):
    return max(0.0, (12.0 - d) / 12.0)


def stats(point, cells):
    values = [distance(point, p) for p in cells]
    return min([25, *values]), min(8, sum(v <= 7 for v in values))


class Priorities:
    """An optional local scorer for attention only. No target selection or claims of hostility."""

    FEATURE_NAMES = (
        "screen",
        "infantry",
        "log_hp",
        "percent_observed_hp",
        "motion",
        "order_change",
        "mission_1",
        "mission_2",
        "mission_5",
        "mission_8",
        "friends_near",
        "nearest_unit",
        "other_units_near",
        "nearest_building",
        "other_buildings_near",
        "contact_distance_change",
        "ally_hit_near",
        "any_recent_hit",
        "other_players_present",
        "new_contact_near",
        "hit_point_proximity",
    )

    def __init__(self, weights=None):
        self.weights = json.loads(weights.read_text("utf-8-sig")) if weights else None
        if self.weights and (
            tuple(self.weights.get("features", ())) != self.FEATURE_NAMES
            or len(self.weights["w"]) != len(self.FEATURE_NAMES)
            or not all(math.isfinite(x) for x in [*self.weights["w"], self.weights["bias"]])
        ):
            raise ValueError("invalid attention model")
        self.peak, self.hp, self.hit, self.prior = {}, {}, {}, {}
        self.preceding = {}
        self.positions, self.last_position = {}, {}
        self.actions = set()
        self.recent, self.ranking, self.seen = [], [], set()
        self.next = 0

    def rank(self, sample, own, seen):
        now = sample.at
        self.recent = [e for e in self.recent if now - e[0] <= 2]
        others, buildings, new = [], [], []
        for i, unit in seen.items():
            if (
                i in own
                or unit.get("owner") == sample.world["player"]
                or unit.get("relation") in ("self", "ally")
                or not unit.get("cell")
            ):
                continue
            (buildings if unit["kind"] == "building" else others).append(unit["cell"])
            if i not in self.seen:
                new.append(unit["cell"])
        self.seen = set(seen)
        troops = {
            i: u
            for i, u in own.items()
            if u.get("kind") != "building" and u.get("health", 0) > 0 and u.get("cell")
        }
        friends = [u["cell"] for u in troops.values()]
        scores = []
        for i, unit in troops.items():
            point, mission = unit["cell"], unit.get("mission", 0)
            _, fn = stats(point, friends)
            sd, sn = stats(point, others)
            bd, bn = stats(point, buildings)
            nd, _ = stats(point, new)
            rd = min((distance(point, loc) for _, uid, loc in self.recent if uid != i), default=25)
            nearest = min(sd, bd)
            current = point, mission, nearest, now
            last = self.prior.get(i, current)
            old, prev, prior_dist, _ = last if now - last[3] <= 1.5 else current
            self.prior[i] = current
            if now - self.hit.get(i, -math.inf) <= 10:
                continue
            vector = [
                i in seen,
                unit["kind"] == "infantry",
                math.log1p(unit["health"]),
                unit["health"] / max(1, self.peak[i]),
                min(3, distance(point, old)),
                mission != prev,
                mission == 1,
                mission == 2,
                mission == 5,
                mission == 8,
                max(0, fn - 1),
                proximity(sd),
                sn,
                proximity(bd),
                bn,
                proximity(nearest) - proximity(prior_dist),
                rd <= 6,
                bool(self.recent),
                bool(others or buildings),
                proximity(nd),
                proximity(rd),
            ]
            score = self.weights["bias"] + sum(x * w for x, w in zip(vector, self.weights["w"], strict=True))
            scores.append((score, i))
        return [i for _, i in sorted(scores, reverse=True)[:3]]

    @staticmethod
    def valid(row, sample):
        group = "owned" if row["mine"] else "entities"
        unit = entities(sample.world, group).get(row["id"])
        return bool(
            unit
            and all(unit.get(k) == row[k] for k in ("owner", "kind", "type"))
            and unit.get("relation", "unknown") == row["relation"]
        )

    def observe(self, sample, events):
        now = sample.at
        own, seen = (entities(sample.world, k) for k in ("owned", "entities"))
        self.preceding.clear()
        for uid in self.positions.keys() - own.keys():
            self.positions.pop(uid)
            self.last_position.pop(uid, None)
        for uid, u in own.items():
            hp = u.get("health")
            if hp is None or not u.get("cell"):
                continue
            self.peak[uid] = max(self.peak.get(uid, 0), hp)
            old, at = self.hp.get(uid, (hp, now))
            last = self.positions.get(uid)
            if last and last[0] != u["cell"] and 0 <= now - last[1] <= 1.5:
                self.last_position[uid] = last
            self.positions[uid] = dict(u["cell"]), now
            if hp < old and 0 <= now - at < 0.75:
                self.preceding[uid] = old
            if hp < old and now - at < 0.75:
                self.hit[uid] = now
                self.recent.append((now, uid, u["cell"]))
            self.hp[uid] = hp, now

        def entry(i, reason):
            u = own.get(i) or seen[i]
            return {
                "id": i,
                "mine": i in own,
                "kind": u["kind"],
                "type": u["type"],
                "owner": u["owner"],
                "relation": u.get("relation", "unknown"),
                "cell": u.get("cell"),
                "hp": u.get("health"),
                "onScreen": i in seen,
                "mission": u.get("mission"),
                "signal": reason,
                "urgent": reason in ("damage", "effect-check"),
            }

        ranking = None
        if self.weights and now >= self.next:
            self.next = now + 0.5
            self.ranking = self.rank(sample, own, seen)
            ranking = [entry(i, "statistical-priority") for i in self.ranking]
        actual, feedback = {}, {}
        for e in events:
            if e["kind"] == "local-return" and e.get("check"):
                for member in e["check"]["members"]:
                    uid = member.removeprefix("entity:")
                    if uid in own and member == "entity:" + uid:
                        actual.setdefault(uid, "effect-check")
                        feedback[uid] = {"key": e["key"], "status": e["status"],
                                         "expect": e["check"].get("expect")}
            if e["kind"] in ("damage", "contact"):
                for i in map(str, e["ids"]):
                    if i in (own if e["kind"] == "damage" else seen):
                        actual[i] = e["kind"]
        if not actual:
            return ranking, []
        candidates = sorted(actual, key=lambda i: actual[i] == "contact")
        candidates.extend(i for i in self.ranking if i in own and i not in actual)
        result = [entry(i, actual.get(i, "statistical-priority")) for i in candidates[:max(3,len(actual))]]
        for item in result:
            if item["id"] in feedback:
                item["feedback"] = feedback[item["id"]]
        return ranking, result

    def brief(self, sample, key, item):
        """Only currently visible objects. Descriptions are never parsed as executable orders."""
        uid, here = item["id"], item["cell"]
        seen = entities(sample.world, "entities")
        nearby = []
        if here:
            for i, u in seen.items():
                if i == uid or not u.get("cell"):
                    continue
                nearby.append((distance(here, u["cell"]), i, u["type"], u.get("relation") or "unknown"))
        nearby.sort()
        summary = {k: v for k, v in item.items() if v is not None}
        summary["画面内最近对象_格距编号类型关系"] = nearby[:5]
        facts = {"signal": item["signal"] + " " + item["type"] + " #" + uid,
                 "visibility": "对象当前在画面内" if item["onScreen"] else "对象不在画面内"}
        if item["mission"] is not None:
            facts["mission"] = "当前任务码 " + str(item["mission"])
        if item.get("feedback"):
            facts["feedback"] = "操作核对 " + item["feedback"]["key"] + " " + item["feedback"]["status"]
        if uid in self.preceding:
            facts["hp"] = f"生命 {self.preceding[uid]}→{item['hp']}"
        if nearby:
            d, i, kind, relation = nearby[0]
            facts["near"] = f"相距 {d} 格见 {kind} #{i}，关系 {relation}"
        verbs = {"continue": "保持原令"}
        previous_cell = None
        expect = {"progress": "原任务继续推进", "unknown": "效果待核实"}
        if not item["mine"] or not item["onScreen"]:
            verbs["inspect"] = "查看该位置，核实对象状况"
            expect["observe"] = "看清对象状况"
        if item["mine"]:
            expect["stable"] = "生命不再下降"
            if item["kind"] != "building" and item["onScreen"]:
                for name, label in [("scatter", "散开"), ("guard", "警戒"), ("stop", "停止当前操作")]:
                    if name in self.actions:
                        verbs[name] = label
                expect["change"] = "对象任务状态变化"
                previous = self.last_position.get(uid)
                if previous and 0 <= sample.at - previous[1] < 5 and "move" in self.actions:
                    cell = previous[0]
                    previous_cell = dict(cell)
                    pos = f"({cell['x']},{cell['y']})"
                    facts["path"] = "刚经过 " + pos + "，当前通行未核实"
                    verbs["move"] = "向上一位置 " + pos + " 移动"
                    expect["position"] = "移近该位置"
                if "attack" in self.actions:
                    for _, i, kind, relation in nearby[:5]:
                        if relation == "enemy" and i.isdecimal() and len(i) < 24:
                            verbs["attack_" + i] = "攻击 " + kind + " #" + i
        targets = {k[7:]: {field: seen[k[7:]].get(field) for field in ("owner", "kind", "type", "relation")}
                   for k in verbs if k.startswith("attack_")}
        return {"for": key, "scene": summary, "suggest": verbs, "because": facts, "expect": expect,
                "targetIdentity": targets, "previousCell": previous_cell}

    def simulate(self, packet, proposal, sample):
        """Read-only intent from the offered structured keys, not the model's prose."""
        brief = packet["brief"]
        entry = packet["candidates"][brief["for"]]
        verb = proposal["action"]
        if verb not in brief["suggest"]:
            return {"state": "unverified"}
        intent = {"subject": entry["id"], "action": verb}
        if verb.startswith("attack_"):
            intent.update(action="attack", target=verb[7:])
            if brief.get("targetIdentity", {}).get(verb[7:], {}).get("relation") != "enemy":
                return {"state": "unverified"}
        if verb == "move":
            if not brief.get("previousCell"):
                return {"state": "unverified"}
            intent["cell"] = dict(brief["previousCell"])
        if (not self.valid(entry, sample) or not self.references_valid(brief, sample)
                or not self.proposal_valid(entry, sample, proposal)):
            return dict(state="changed", intent=intent)
        if verb in {"continue", "inspect"}:
            return dict(state="keep" if verb == "continue" else verb, intent=intent)
        unit = entities(sample.world, "owned").get(entry["id"]) or {}
        visible = entities(sample.world, "entities").get(entry["id"]) or {}
        if (entry["mine"] and unit.get("health", 0) > 0 and unit.get("kind") != "building"
                and unit.get("owner") == sample.world.get("player") and visible.get("kind") == unit["kind"]
                and intent["action"] in self.actions):
            return dict(state="candidate", intent=intent)
        return dict(state="unverified", intent=intent)

    @staticmethod
    def references_valid(brief, sample):
        if not brief.get("targetIdentity"):
            return True
        seen = entities(sample.world, "entities")
        return all(uid in seen and all(seen[uid].get(k)==v for k,v in expected.items())
                   for uid, expected in brief["targetIdentity"].items())

    @staticmethod
    def claim(item):
        return "entity:" + item["id"]

    @staticmethod
    def describe_order(request, tick, key, status):
        params = request.get("params", {})
        if request.get("method") == "batch":
            return None
        return {"key": key, "frame": tick, "status": status,
                "action": params.get("action", request["method"]),
                **{p: params[p] for p in ("target", "cell") if p in params}}

    @staticmethod
    def proposal_valid(entry, sample, proposal):
        action = proposal["action"]
        if action in ("continue", "inspect"):
            return True
        visible = entities(sample.world, "entities")
        u = visible.get(entry["id"])
        if not u or u.get("owner") != entry["owner"] or u.get("type") != entry["type"]:
            return False
        if action.startswith("attack_"):
            return visible.get(action[7:], {}).get("relation") == "enemy"
        if action == "move":
            return u.get("cell") == entry["cell"]
        return True

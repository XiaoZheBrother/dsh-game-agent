"""A Red Alert capability adapter. No objective, enemy inference, or tactical defaults."""

from copy import deepcopy
import ra2_mission
import game_mandate
import game_formation
from game_control import Subject
from game_local_ballot import CommandLabels
from ra2_attention import entities, distance, Priorities
from ra2_travel import cell

VERBS = {"move", "attack-move", "attack", "scatter", "stop", "guard", "deploy"}
LABELS = {
    "move": "移动到", "attack-move": "攻击移动到", "attack": "攻击对象",
    "scatter": "散开", "stop": "停下", "guard": "警戒", "deploy": "部署",
}

# Display terms only. Retain engine IDs, including unfamiliar and modded types.
NAMES = {
    "DEST": "驱逐舰", "CDEST": "驱逐舰", "AEGIS": "神盾巡洋舰", "CARRIER": "航母",
    "HORNET": "舰载机", "ASW": "反潜机", "GAYARD": "盟军船厂", "NAYARD": "苏军船厂",
    "DRED": "无畏舰", "SUB": "潜艇", "HYD": "海蝎", "DLPH": "海豚", "SQD": "乌贼",
    "MTNK": "灰熊坦克", "HTNK": "犀牛坦克", "HARV": "武装矿车", "CMIN": "超时空矿车",
}


def _choice_label(view, cmd, previous):
    who = set(cmd["units"])
    text = LABELS[cmd["action"]]
    if "cell" in cmd:
        text += _point(cmd["cell"])
    if target := cmd.get("target"):
        obj = view["visible"][target]
        text += f"{NAMES.get(obj['type'], '')}{obj['type']}#{target}"
        dest = obj["cell"]
        locs = [view["mine"][i]["cell"] for i in who]
        if dest and locs and all(locs):
            gaps = [distance(dest, pos) for pos in locs]
            text += f" 格距{min(gaps)}" + (f"~{max(gaps)}" if max(gaps) != min(gaps) else "")
    if who != set(view["mine"]):
        text += "，执行者 " + ",".join(cmd["units"])
    matching = {
        uid for entry in previous if entry["order"].get("status") in {"submitted", "confirmed"}
        and all(entry["order"].get(k) == cmd.get(k) for k in ("target", "cell", "action"))
        for uid in entry["actors"] if uid in who
    }
    if matching and matching != who:
        text += f"（其中{len(who)-len(matching)}名成员未见同令记录）"
    return text, bool(matching) and matching == who


def _point(position):
    if not position or position.get("x") is None or position.get("y") is None:
        return "未知"
    return f"({position['x']},{position['y']})"


def present(packet):
    """Describe observations and the exact authorized alternatives, without ranking them."""
    view, event, options = packet["observation"], packet["event"], packet["options"]
    mine = {k: [v["type"], _point(v["cell"]), v["health"], {"mission": v.get("mission")}]
            for k, v in view["mine"].items()}
    targets = {p["target"] for p in options.values() if "target" in p}
    visible = []
    for uid, obj in view["visible"].items():
        item = [obj["type"], _point(obj["cell"]), obj.get("relation") or "unknown"]
        if uid in targets or uid in event.get("ids", ()):
            item += [uid, obj.get("owner")]
        visible.append(item)
    if not targets.issubset(view["visible"]):
        raise ValueError("missing target")
    facts = dict(触发=event["kind"], 我方=mine, 周围=visible)
    if event.get("trigger"):
        facts["托管重判事件"] = event["trigger"]
    if packet.get("lastOrders"):
        facts["最近提交过的命令_未必仍有效"] = packet["lastOrders"]
    if "scope" in packet:
        facts["本次范围"] = {k: v for k, v in packet["scope"].items() if k != "units"}
        if cohesion := packet["scope"].get("cohesion"):
            facts["协同"] = {"together":"范围内", "apart":"已脱节", "unknown":"位置未确认",
                             "lost":"参照组已离队"}[cohesion["state"]] + "，参照成员只读"
        if intake := packet["scope"].get("intake"):
            facts["新增接管"] = ("符合条件的新成员已加入当前委托，限本次列出的执行者"
                            if intake.get("continuing") else "只派遣本次列出的成员，移动提交不证明到达")
            if set(intake["awaitingView"]).intersection(mine):
                facts["可见性"] = "已授权为这次派遣定位，切镜后仍须核实"
        if "radius" in packet["scope"]:
            facts["格距"] = "约束点选，不代表可达或安全"
    if packet.get("change"):
        facts["变化"] = packet["change"]
    if packet.get("expect"):
        facts["事后核对目标"] = packet["expect"]
    if "test" in event:
        facts["已满足条件"] = event["test"]
    if set(event.get("ids", ())) != set(mine):
        facts["触发对象"] = event.get("ids", [])
    reference = packet.get("scope", {}).get("reference")
    if reference is not None:
        facts["测距参照点"] = _point(reference)
        facts["当前距参照点格数"] = {u: distance(o["cell"], reference)
                                     for u, o in view["mine"].items() if o.get("cell")}
    labels = CommandLabels()
    for key, cmd in options.items():
        if packet.get("scope"):
            labels[key], same = _choice_label(view, cmd, packet.get("lastOrders", ()))
            if reference is not None and "cell" in cmd:
                labels[key] += f" 距参照点{distance(cmd['cell'], reference)}格"
            if same:
                labels.previously_sent.add(key)
            continue
        label = LABELS[cmd["action"]]
        if "cell" in cmd:
            label += _point(cmd["cell"])
        if "target" in cmd:
            label += cmd["target"]
        if set(cmd["units"]) != set(mine):
            label += "，执行者 " + ",".join(cmd["units"])
        labels[key] = label
    return dict(现场=facts, 当前意图=packet["intent"]), labels


def _alive(index, uid):
    entry = Subject.visible(uid, index)
    if (index[uid].get("health") or 0) <= 0:
        raise ValueError("object not alive")
    return entry


def identities(view, params, *, require_visible):
    mine = entities(view, "owned")
    seen = entities(view, "entities")
    bound = {}
    for uid in params["units"]:
        who = _alive(mine, uid)
        if who.owner != view["player"] or who.kind == "building":
            raise ValueError("only your mobile members are eligible")
        if require_visible and _alive(seen, uid) != who:
            raise ValueError("control changed")
        bound[uid] = vars(who)
    if "target" in params:
        target = params["target"]
        # Non-player entities do not expose health in this API.
        if (
            target in mine
            or Subject.visible(target, seen).owner == view["player"]
            or seen[target].get("health", 1) <= 0
        ):
            raise ValueError("ambiguous self click")
        bound[target] = vars(Subject.visible(target, seen))
    return bound


def _check_actors(view, params, *, allow_locate=False):
    """A locator can inspect an owned identity; the native order still needs visibility."""
    if allow_locate:
        if (params.get("action") not in ra2_mission.TRAVEL or len(params["units"]) != 1
                or params.keys() != {"action", "units", "cell"}):
            raise ValueError("locator is only valid for a single incoming member's movement")
        uid = params["units"][0]
        if uid not in entities(view, "entities"):
            return identities(view, params, require_visible=False)
    return identities(view, params, require_visible=True)


def preflight(request, view, *, locating=False):
    if "delegated" not in request:
        return
    params = request["params"]
    if (
        request["method"] != "order-group"
        or params["action"] not in VERBS
        or _check_actors(view, params, allow_locate=locating) != request["boundMembers"]
    ):
        raise ValueError("local delegation is no longer applicable")


class Field:
    scope_help = ra2_mission.HELP
    plan_help = (
        "单单位 move/attack-move 的 do 段可选 locate:true，画外才定位一次，见到并核实才下令。"
    )
    member_events = frozenset({"damage", "joined"})

    @staticmethod
    def interrupted_handles(previous, current):
        """Public ownership identity, including off-camera members but no hidden targets."""
        before = entities(previous.world, "owned")
        after = entities(current.world, "owned")
        for uid, actor in before.items():
            live = after.get(uid)
            if (not live or live.get("owner") != current.world.get("player")
                    or (live.get("health") or 0) <= 0
                    or any(actor.get(k) != live.get(k) for k in ("type", "kind", "owner", "relation"))):
                yield uid

    @staticmethod
    def member_handles(binding):
        return binding[0]["units"]

    @staticmethod
    def plan_claims(binding):
        """Same write ownership keys as the normal order dispatcher."""
        return frozenset("entity:" + uid for uid in binding[0]["units"])

    @staticmethod
    def can_locate(binding):
        cmd, _ = binding
        return cmd["action"] in ra2_mission.TRAVEL and len(cmd["units"]) == 1

    @classmethod
    def expand_located(cls, binding, event, sample):
        """Only a pre-bound travel order may spend an explicit focus permission."""
        cmd, bound = binding
        if not cls.can_locate(binding):
            raise ValueError("unsupported focus action")
        if cmd["units"][0] in entities(sample.world, "entities"):
            yield from cls.expand(binding, event, sample)
        elif cls.owned(binding, sample):
            yield dict(method="order-group", params=deepcopy(cmd), boundMembers=deepcopy(bound), locateNew=True)

    @staticmethod
    def tracked_handles(binding):
        scope = binding[0]
        return [*scope["units"], *scope["_escort"].peers] if "_escort" in scope else scope["units"]

    formation_distance = staticmethod(distance)

    @staticmethod
    def initial_losses(binding):
        return binding[0].get("_lostAtStart")

    @staticmethod
    def public_roster(sample):
        mine = entities(sample.world, "owned")
        seen = entities(sample.world, "entities")

        def newcomer(uid):
            try:
                obj = mine[uid]
                subject = _alive(mine, uid)
                if (subject.owner != sample.world.get("player") or subject.kind == "building"
                        or subject.relation != "self" or (uid in seen and _alive(seen, uid) != subject)):
                    return None
                return game_formation.Newcomer(vars(subject), subject.type, ra2_mission._position(obj["cell"]), sample.tick)
            except (KeyError, TypeError, ValueError):
                return None

        return mine.keys() | seen.keys(), newcomer

    @staticmethod
    def _measure(scope, sample):
        mine = entities(sample.world, "owned")
        seen = entities(sample.world, "entities")
        points = {}
        for uid in (*scope["units"], *scope["_escort"].peers):
            try:
                points[uid] = ra2_mission._position(mine[uid]["cell"])
            except (KeyError, TypeError, ValueError):
                pass

        def valid(uid, identity):
            try:
                return (vars(_alive(mine, uid)) == identity and identity["owner"] == sample.world["player"]
                        and (uid not in seen or vars(_alive(seen, uid)) == identity))
            except (KeyError, TypeError, ValueError):
                return False

        return scope["_escort"].measure(scope["units"], points, valid, distance)

    @classmethod
    def update_escort(cls, binding, sample):
        scope = binding[0]
        if (link := scope.get("_escort")) and link.update(cls._measure(scope, sample), sample.tick):
            return link.public()

    def bind_scope(self, scope, rule, origin, current):
        bindings = []

        def unchanged(ids):
            selected = dict(units=ids)
            original = identities(origin.world, selected, require_visible=False)
            if original != identities(current.world, selected, require_visible=False):
                raise ValueError("members changed during deliberation")
            return original

        for data in ra2_mission.groups(scope, rule, self.actions):
            if "escort" in data:
                data = dict(data, _escort=game_formation.Escort.compile(data, unchanged))
            if "minMembers" in data:
                original = identities(origin.world, data, require_visible=False)
                (data, bound), lost = self.narrow_scope((data, original), current)
                if not game_formation.viable(data, len(bound)):
                    raise ValueError("insufficient remaining members")
                if lost:
                    data["_lostAtStart"] = lost
            else:
                bound = unchanged(data["units"])
            if link := data.get("_escort"):
                link.update(self._measure(data, current), current.tick)
            bindings.append((data, bound))
        return bindings

    @staticmethod
    def remaining_scope(scope, bindings, dropped):
        if bindings and (route := bindings[0][0].get("_journey")):
            scope = dict(scope, journey=deepcopy(route.public()))
        if bindings and (link := bindings[0][0].get("_escort")):
            scope = dict(scope, cohesion=link.public())
        return dict(scope, units=[i for n,(_,bound) in enumerate(bindings) if n not in dropped for i in bound])

    @staticmethod
    def cancel_leg(binding, receipts):
        if (route := binding[0].get("_journey")) and route.traveling:
            key, _, members, _ = route.traveling
            if any("entity:" + i in receipts for i in members):
                route.traveling = None
                return key

    @staticmethod
    def progress_scope(binding, sample, latest):
        if route := binding[0].get("_journey"):
            mine = entities(sample.world, "owned")
            if route.traveling:
                key, _, members, _ = route.traveling
                for uid in members:
                    last = latest.get("entity:" + uid)
                    if uid not in binding[1] or not last or last.key != key:
                        return {"interrupted": key}
            return route.observe(sample.tick, {k:v["cell"] for k,v in mine.items()
                                                if k in binding[1] and v.get("cell")},
                                 ra2_mission.distance)

    @staticmethod
    def submitted_scope(binding, job):
        if route := binding[0].get("_journey"):
            params = job.request["params"]
            members = params["units"]
            if "minMembers" in binding[0]:
                # A loss can occur between a final native review and its receipt.
                # Only trim the tracking list. Never rewrite the submitted order.
                members = [uid for uid in members if uid in binding[1]]
                if not game_formation.viable(binding[0], len(members)):
                    return
            route.acknowledge(job.key, job.last_known_tick, members, params.get("cell"))

    @staticmethod
    def yield_scope(binding, receipts):
        """Only a scope that already permits subsets can keep a partial group."""
        scope, bound = binding
        hits = {uid: receipts["entity:" + uid] for uid in bound if "entity:" + uid in receipts}
        if not hits:
            return binding, [], []
        keep = {i: v for i, v in bound.items() if i not in hits} if game_formation.flexible(scope) else {}
        if not game_formation.viable(scope, len(keep)):
            keep = {}
        remaining = game_formation.retain(binding, keep) if game_formation.viable(scope, len(keep)) else None
        return remaining, [i for i in bound if i not in keep], sorted(set(hits.values()))

    @staticmethod
    def narrow_scope(binding, sample):
        """Forget any departed ID permanently. Hidden and still owned is not lost."""
        scope, bound = binding
        if not game_formation.flexible(scope):
            return binding, []
        mine = entities(sample.world, "owned")
        keep, removed = {}, []
        for uid, identity in bound.items():
            try:
                if vars(_alive(mine, uid)) == identity and identity["owner"] == sample.world["player"]:
                    keep[uid] = identity
                    continue
            except (KeyError, TypeError, ValueError):
                pass
            removed.append(uid)
        return game_formation.retain(binding, keep), removed

    @staticmethod
    def intake(binding):
        return binding[0].get("_intake")

    @staticmethod
    def admit(binding, arrivals):
        scope, bound = binding
        for uid, fresh in arrivals.items():
            scope["_intake"].admitted[uid] = fresh
            bound[uid] = fresh.identity
        scope["units"] = list(bound)

    @staticmethod
    def intake_view(binding, sample):
        scope, bound = binding
        return scope["_intake"].public(bound, entities(sample.world, "entities"))

    @staticmethod
    def _arrivals(scope, bound, sample):
        """Separate new-member votes. Later arrivals never change the outgoing batch."""
        seen = entities(sample.world, "entities")
        pinned = scope["_intake"].reserved
        for uid, identity in bound.items():
            if pinned in bound and uid != pinned:
                continue
            hidden = uid not in seen
            if hidden and not scope["_intake"].locate:
                continue
            row = dict(scope, units=[uid], _locateNew=scope["_intake"].locate)
            try:
                if identities(sample.world, row, require_visible=not hidden) != {uid: identity}:
                    continue
                origin = ra2_mission._points(row, sample.world)
                if any(ra2_mission._dest(row, point, origin) for point in row["destinations"]):
                    return row
            except (ValueError, TypeError, KeyError):
                continue

    @staticmethod
    def phase_scope(binding, phase):
        """Projection only. Never mutate the parent grant or relax an escort restriction."""
        scope, bound = binding
        actions = [a for a in scope["actions"] if a in phase["actions"]]
        return dict(scope, actions=actions, _phase=phase["name"]), bound

    @classmethod
    def _visible(cls, binding, sample):
        scope, bound = binding
        if not scope["actions"]:
            return None
        if "_intake" in scope and not scope["_intake"].continuing:
            return cls._arrivals(scope, bound, sample)
        if link := scope.get("_escort"):
            state, _, positions, _ = cls._measure(scope, sample)
            actions = link.actions(scope["actions"], state)
            if "_phase" in scope:
                actions = [a for a in actions if a in scope["actions"]]
            if link.rally:
                if state == "apart":
                    points = list({(v["x"], v["y"]): v for v in positions.values()}.values())
                    scope = dict(scope, destinations=points)
                else:
                    actions = [a for a in actions if a not in ra2_mission.TRAVEL]
            scope = dict(scope, actions=actions, _apart=state == "apart" and link.allowed is not None)
            if not actions:
                return None
        if scope.get("mode") == "available":
            seen = entities(sample.world, "entities")
            visible = []
            for uid in scope["units"]:
                try:
                    if vars(_alive(seen,uid)) == bound[uid]:
                        visible.append(uid)
                except (KeyError, ValueError, TypeError):
                    continue
            scope = dict(scope,units=visible)
            bound = {i:bound[i] for i in visible}
        try:
            if scope["units"] and identities(sample.world, scope, require_visible=True) == bound:
                if "area" in scope:
                    mine = entities(sample.world, "owned")
                    subset = [uid for uid in scope["units"] if ra2_mission.inside(scope, mine[uid]["cell"])]
                    if not subset or (subset != scope["units"] and scope.get("mode") != "available"):
                        return None
                    scope = dict(scope, units=subset)
                return scope
        except (KeyError, TypeError, ValueError):
            pass

    @classmethod
    def opportunities(cls, binding, sample):
        scope = cls._visible(binding, sample)
        if not scope:
            return {}
        result = ra2_mission.choices(scope, sample.world)
        if "_phase" in scope and "_journey" not in scope and (ready := cls.event_members(binding, sample)):
            # A phase explicitly permits a local decision even without a target.
            # The monitor deduplicates unchanged actors, not individual frames.
            result["@phase"] = ready
        if "_intake" in scope and not scope["_intake"].continuing:
            result["@arrival"] = tuple(scope["units"])
        if scope.get("_apart"):
            actions = set(scope["actions"]) - {"attack"}
            if actions - ra2_mission.TRAVEL:
                result["@apart"] = tuple(scope["units"])
            if actions.intersection(ra2_mission.TRAVEL):
                points = ra2_mission._points(scope, sample.world)
                if "destinations" not in scope or any(
                        ra2_mission._dest(scope, p, points) for p in scope["destinations"]):
                    result["@regroup"] = tuple(scope["units"])
        if ((route := scope.get("_journey")) and route.offered()
                and ra2_mission.TRAVEL.intersection(scope["actions"])):
            points = ra2_mission._points(scope, sample.world)
            for i, p in enumerate(route.points):
                if ra2_mission._dest(scope, p, points):
                    result[f"visit:{i}"] = tuple(scope["units"])
        return result

    @classmethod
    def filter_gap(cls, binding, sample):
        gaps = {}
        if ("targetTypes" in binding[0] or "targetKinds" in binding[0]) and (scope := cls._visible(binding, sample)):
            ra2_mission.choices(scope, sample.world, gaps=gaps)
        return gaps

    @staticmethod
    def covered(inquiry):
        return [cmd["params"]["target"] for _,cmd,_ in inquiry.commands.values() if "target" in cmd["params"]]

    @staticmethod
    def point_changed(binding, command):
        escort = binding[0].get("_escort")
        params = command["params"]
        return (escort and escort.rally and escort.state == "apart"
                and params["action"] in ra2_mission.TRAVEL and params["cell"] not in escort.positions.values())

    @staticmethod
    def brief_order(claim, job):
        kind,_,uid = claim.partition(":")
        if kind != "entity":
            return None
        params = job.request.get("params", {})
        if uid != params.get("unit") and uid not in (params.get("units") or ()):
            return None
        detail = Priorities.describe_order(job.request, job.completed_tick, job.key,job.receipt["status"])
        if detail:
            return uid,detail

    @classmethod
    def event_members(cls, binding, sample):
        scope = cls._visible(binding, sample)
        if not scope or ("_intake" in scope and not scope["_intake"].continuing):
            return ()
        if set(scope["actions"]) - ra2_mission.RANGED:
            return tuple(scope["units"])
        if set(scope["actions"]) & ra2_mission.TRAVEL:
            groups = ([dict(scope, units=[u]) for u in scope["units"]]
                      if scope.get("eventMembers") == "affected" else [scope])
            return tuple(u for g in groups if ra2_mission._directions(
                g, ra2_mission._points(g, sample.world), None, 1) for u in g["units"])
        return ()

    @classmethod
    def _event_scope(cls, binding, event, sample):
        scope = cls._visible(binding, sample)
        if not scope or not (signal := event.get("trigger")):
            return scope
        members = [uid for uid in scope["units"] if uid in signal["members"]]
        if not members:
            return None
        if scope.get("eventMembers") == "affected":
            scope = dict(scope, units=members)
        return scope

    @classmethod
    def expand_scope(cls, binding, event, sample, before):
        scope = cls._event_scope(binding, event, sample)
        if not scope:
            return
        for params in ra2_mission.proposals(scope, event, sample, before, 16):
            locate = scope.get("_locateNew", False)
            ident = _check_actors(sample.world, params, allow_locate=locate)
            yield dict(method="order-group", params=params, boundMembers=ident,
                       **({"locateNew": True} if locate else {}))

    @classmethod
    def within_scope(cls, binding, command, event, sample):
        scope, bound = binding
        if "_escort" in scope or "_intake" in scope or "area" in scope or event.get("trigger"):
            selected = cls._event_scope(binding, event, sample)
            if not selected:
                return False
            scope = selected
        if command.get("locateNew") and not ("_intake" in scope and scope["_intake"].locate):
            return False
        if (event.get("kind")==game_mandate.EVENT and command["params"].get("action")!="attack"
                and not event.get("trigger")
                and not set(cls.opportunities(binding, sample)).intersection(event["ids"])):
            return False
        return (all(i in bound and command["boundMembers"].get(i) == bound[i] for i in command["params"]["units"])
                and ra2_mission.contains(scope, command, event, sample.world))

    events = frozenset(
        {"damage", "contact", "roster-left", "left-view", "joined", "production-ready", "support-change"}
    )

    def __init__(self, actions):
        self.actions = VERBS & set(actions)
        self.option_format = (
            "options 各项为 {action,units:[己方ID],cell?,target?}，可用 "
            + ",".join(sorted(self.actions))
            + "。contact 可用 targetOwner 代替 target。可监听 " + ",".join(sorted(self.events)) + "。"
        )
        self.help = (
            "这里的 delegate[].options 每项是一个原生编组参数对象，写 action 和 units(己方在册机动单位ID字符串数组)。"
            "动作范围 "
            + ",".join(sorted(self.actions))
            + "。move、attack-move 另写 cell:{x,y}；attack 另写可见目标 target ID，"
            "或仅在 contact 触发时写 targetOwner 数字限定新出现对象的所有者。其余动作不加参数。"
            "登记与执行都核对身份；执行者须在视野内。只有 scope.mode=available 允许按可用子集行动。"
            "除显式授权的增援定位或预案单单位定位外不代移镜。事件范围 "
            + ",".join(sorted(self.events))
            + "。"
        )

    def bind(self, opt, rule, origin, current):
        if not isinstance(opt, dict) or opt.get("action") not in self.actions:
            raise ValueError("unsupported local action")
        cmd = deepcopy(opt)
        keys = {"action", "units"}
        units = cmd.get("units")
        if (
            not isinstance(units, list)
            or not 1 <= len(units) <= 64
            or not all(isinstance(k, str) and k.strip() for k in units)
            or len(set(units)) != len(units)
        ):
            raise ValueError("expected explicit, distinct unit IDs")
        if cmd["action"] in ("move", "attack-move"):
            cmd["cell"] = cell(cmd.get("cell"))
            keys.add("cell")
        elif cmd["action"] == "attack":
            if "targetOwner" in cmd:
                owner = cmd["targetOwner"]
                if type(owner) is not int or owner == origin.world["player"] or rule.get("event") != "contact":
                    raise ValueError("targetOwner requires a non-self contact owner")
                keys.add("targetOwner")
            else:
                if not isinstance(cmd.get("target"), str) or not cmd["target"].strip():
                    raise ValueError("explicit target required")
                keys.add("target")
        if keys != cmd.keys():
            raise ValueError("ambiguous local option")
        bound = identities(origin.world, cmd, require_visible=False)
        if bound != identities(current.world, cmd, require_visible=False):
            raise ValueError("binding changed during deliberation")
        return cmd, bound

    @staticmethod
    def still_controlled(binding, sample):
        """Once sent, a target leaving view is evidence, not a lost friendly actor."""
        cmd, bound = binding
        actors = cmd["units"]
        try:
            return (game_formation.viable(cmd, len(actors))
                    and identities(sample.world, {"units": actors}, require_visible=False)
                    == {uid: bound[uid] for uid in actors})
        except (TypeError, ValueError, KeyError):
            return False

    @staticmethod
    def owned(binding, sample):
        cmd, scope = binding
        try:
            return (game_formation.viable(cmd, len(cmd["units"]))
                    and scope == identities(sample.world, cmd, require_visible=False))
        except (TypeError, ValueError, KeyError):
            return False

    @staticmethod
    def expand(binding, event, sample):
        cmd, scope = binding
        try:
            if identities(sample.world, cmd, require_visible=True) != scope:
                return
        except (TypeError, ValueError, KeyError):
            return
        if "targetOwner" not in cmd:
            yield dict(method="order-group", params=deepcopy(cmd), boundMembers=deepcopy(scope))
            return
        seen = entities(sample.world, "entities")
        for target in dict.fromkeys(map(str, event["ids"])):
            if seen.get(target, {}).get("owner") != cmd["targetOwner"]:
                continue
            order = dict(cmd, target=target)
            order.pop("targetOwner")
            try:
                bound = identities(sample.world, order, require_visible=True)
            except (TypeError, ValueError, KeyError):
                continue
            yield dict(method="order-group", params=order, boundMembers=bound)

    @staticmethod
    def valid(command, sample):
        try:
            if _check_actors(sample.world, command["params"],
                             allow_locate=command.get("locateNew") is True) == command["boundMembers"]:
                return True
        except (TypeError, KeyError, ValueError):
            pass
        return False

    @staticmethod
    def effect(sample, command):
        """Compare the original public subjects only. A missing member is unresolved."""
        members = {}
        mine = entities(sample.world, "owned")
        params = command["params"]
        units = params["units"]
        missing = 0
        for uid in units:
            try:
                current = vars(Subject.visible(uid, mine))
            except ValueError:
                current = None
            if not current or current != command["boundMembers"].get(uid):
                missing += 1
                continue
            if len(members) < 6:
                members[uid] = {k: deepcopy(mine[uid][k]) for k in ("cell","health","mission") if k in mine[uid]}
        return dict(action=params["action"], members=members, total=len(units), incomplete=missing)

    @staticmethod
    def change(previous, sample, packet):
        prior = entities(previous.world, "owned")
        result = {}
        for k, v in packet["observation"]["mine"].items():
            if k in prior and prior[k].get("type") == v.get("type"):
                diff = {name: [prior[k][name], v[name]] for name in ("health", "mission", "cell")
                        if name in prior[k] and name in v and prior[k][name] != v[name]}
                if diff:
                    result[k] = diff
        return result

    @staticmethod
    def project(sample, packet):
        mine = entities(sample.world, "owned")
        seen = entities(sample.world, "entities")
        subjects = {i for opt in packet["options"].values() for i in opt["units"]}
        targets = {opt["target"] for opt in packet["options"].values() if "target" in opt}
        positions = [mine[i]["cell"] for i in subjects if mine[i].get("cell")]

        def dist(key):
            c = seen[key].get("cell") or {}
            return min(
                (max(abs(p["x"] - c["x"]), abs(p["y"] - c["y"])) for p in positions if "x" in c and "y" in c),
                default=9999,
            )

        nearby = sorted(seen.keys() - mine.keys() - targets, key=lambda k: (dist(k), k))[:8]

        def info(obj, fields):
            return {k: obj.get(k) for k in fields}

        return dict(
            frame=sample.tick,
            mine={uid: info(mine[uid], ("type", "cell", "health", "mission")) for uid in sorted(subjects)},
            visible={
                uid: info(seen[uid], ("owner", "relation", "type", "cell")) for uid in [*sorted(targets), *nearby]
            },
        )

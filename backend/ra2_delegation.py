"""A Red Alert capability adapter. No objective, enemy inference, or tactical defaults."""

from copy import deepcopy
import ra2_mission
from game_control import Subject
from ra2_attention import entities
from ra2_travel import cell

VERBS = {"move", "attack-move", "attack", "scatter", "stop", "guard", "deploy"}
LABELS = {
    "move": "移动到", "attack-move": "攻击移动到", "attack": "攻击对象",
    "scatter": "散开", "stop": "停下", "guard": "警戒", "deploy": "部署",
}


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
    if "scope" in packet:
        facts["本次范围"] = {k: v for k, v in packet["scope"].items() if k != "units"}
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
    labels = {}
    for key, cmd in options.items():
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


def preflight(request, view):
    if "delegated" not in request:
        return
    params = request["params"]
    if (
        request["method"] != "order-group"
        or params["action"] not in VERBS
        or identities(view, params, require_visible=True) != request["boundMembers"]
    ):
        raise ValueError("local delegation is no longer applicable")


class Field:
    scope_help = ra2_mission.HELP

    def bind_scope(self, scope, rule, origin, current):
        bindings = []
        for data in ra2_mission.groups(scope, rule, self.actions):
            bound = identities(origin.world, data, require_visible=False)
            if bound != identities(current.world, data, require_visible=False):
                raise ValueError("members changed during deliberation")
            bindings.append((data, bound))
        return bindings

    @staticmethod
    def expand_scope(binding, event, sample, before):
        scope, bound = binding
        try:
            if identities(sample.world, scope, require_visible=True) != bound:
                return
        except (KeyError, TypeError, ValueError):
            return
        for params in ra2_mission.proposals(scope, event, sample, before, 16):
            ident = identities(sample.world, params, require_visible=True)
            yield dict(method="order-group", params=params, boundMembers=ident)

    @staticmethod
    def within_scope(binding, command, event, sample):
        scope, bound = binding
        return (all(command["boundMembers"].get(i) == m for i, m in bound.items())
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
            "登记与执行都核对身份；提交时全组须在视野内。不代选、不拆组、不代移镜。事件范围 "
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
    def owned(binding, sample):
        cmd, scope = binding
        try:
            return scope == identities(sample.world, cmd, require_visible=False)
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
            if identities(sample.world, command["params"], require_visible=True) == command["boundMembers"]:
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

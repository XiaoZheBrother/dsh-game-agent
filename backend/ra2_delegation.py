"""A Red Alert capability adapter. No objective, enemy inference, or tactical defaults."""

from copy import deepcopy
from game_control import Subject
from ra2_attention import entities
from ra2_travel import cell

VERBS = {"move", "attack-move", "attack", "scatter", "stop", "guard", "deploy"}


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
    events = frozenset(
        {"damage", "contact", "roster-left", "left-view", "joined", "production-ready", "support-change"}
    )

    def __init__(self, actions):
        self.actions = VERBS & set(actions)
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

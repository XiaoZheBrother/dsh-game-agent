"""Project a player's live permissions onto RA2 controls, without choosing a tactic."""

import game_formation
from ra2_attention import entities, distance
from ra2_travel import cell
from game_task_rules import AmbiguousScope, destinations
from game_mandate import EVENT, Waypoints

TRAVEL = frozenset({"move", "attack-move"})
RANGED = TRAVEL | {"attack"}
HELP = (
    "scope:{units,actions,radius?,mode?,targetTypes?,targetKinds?,destinations?,reference?}。units 为明确的己方机动单位ID字符串数组，"
    "actions 为允许的动作名数组，均从上述可用范围选。默认全组，mode:affected 只允许命中事件的对应成员单独行动。"
    "有移动或攻击须给正整数 radius，所选目的地或当前可见敌人的格距不得超出任一执行者的该半径。"
    "可选 destinations:[{x,y},…] 限定移动候选，最多16个点。届时仅列范围内的指定点，均不可选时不补别处。"
    "省略时在半径内采样。intent 仅传递意图，不生成坐标或命令。"
    "移动可指定 reference:{x,y} 作测距参照，只显示各候选离它的格距，不增加可选点、不代表能到达。"
    "mode:available 可只用名单内当前可见可控的成员，攻击时按各目标取范围内成员。失去控制的成员永不补回。"
    "targetTypes 按具体型号、targetKinds 按类别筛选攻击目标。两者皆可省略，两个都填取交集。"
    "filterGap 列出范围内因筛选未授权的可见型号及其类别。opportunity 使用 group 或 available，通常含 attack。"
    "想让副官持续选择航点时，可在 opportunity 的 scope 里加 visitRadius(非负整数，小于 radius) 和 destinations。"
    "已经在容差内的点不发移动票，也不补记到达，离开后才可再选。"
    "只允许 move、attack-move 中一种或两种，可另含 attack。起步、实测到达后，它可自主从未到且范围内的指定点选下一步，"
    "也可不动或交还。成员需要在镜头内才可下令。visitRadius 按该次接令成员同时与目标点相距格数核对，"
    "中途改攻不算到达，点全部走完即交还。journey 记录进度。未设置 visitRadius 时不触发自主走点。"
    "局部战斗可同时授权多种动作；用 when.reconsiderOn:[\"damage\"] 允许成员受击时即使无可选敌人也能自行决定是否调位等。"
    "scope.eventMembers 可填 affected（仅 mode:available），有成员事件时只操作当次受影响者。"
    "可选 scope.area:{center:{x,y},radius} 限制执行者、目的地和选中的目标位置；不约束游戏自行寻路。"
    "可选 scope.includeNew:{types,center,radius,limit}，在 available 的原名单上持续接管符合条件的新增成员。"
    "只认登记后首次出现且满足授权条件的成员，累计最多 limit 名，退出不补回。现有队员（含已接管的增援）全部失控时终止。也可在 reconsiderOn 加 joined 让副官判断新成员。"
    "只认当前能确认的可见敌人。半径约束每次点选，不保证游戏寻路或追击范围。"
    "\n可选：group 加 minMembers:正整数，减员后原成员仍够数才延续，仍需余部全体可见；不足则交还。"
    "opportunity 可加 scope.escort:{peers:[另组己方ID],maxGap, resumeGap?,apartActions?,rally?}。"
    "本组各成员到最近参照成员的最大格距超过 maxGap 报脱节，回到 resumeGap 内恢复。只读参照组。"
    "不写 apartActions 仅通知，写了则脱节时仅可选其中原已授权的动作，[]暂停，参照不明也暂停。"
    "rally:true 允许脱节时仅向当时的参照位置移动，须已授权移动且不填固定点。"
    "\n独立增援任务用 opportunity，scope 用 reinforcements:{types:[型号],center:{x,y},radius,limit,locate?}"
    "代替 units，另给 actions、radius、destinations。只接登记后首次在指定范围新出现的己方机动成员，"
    "最多 limit 名，逐个给副官一次从指定点选 move/attack-move 或放弃的机会。"
    "默认等待可见，locate:true 才允许为该次派遣切镜复核。新增在册不证明生产来源，提交不等于抵达。"
)


def _distinct(v):
    return (
        isinstance(v, list)
        and bool(v)
        and all(isinstance(s, str) and s.strip() for s in v)
        and len(v) == len(set(v))
    )


def _position(value):
    point = cell(value)
    if any(not 0 <= n <= 65535 for n in point.values()):
        raise ValueError("expected nonnegative grid coordinates within map bounds")
    return point


def groups(scope, rule, allowed):
    if scope.keys() - {"units", "actions", "radius", "mode", "targetTypes", "targetKinds", "destinations",
                       "visitRadius", "reference", "minMembers", "escort", "reinforcements",
                       "includeNew", "area", "eventMembers"}:
        raise ValueError("unknown scope field")
    units, actions = scope.get("units"), scope.get("actions")
    if not _distinct(actions) or not set(actions) <= allowed:
        raise ValueError("expected distinct allowed actions")
    intake = "reinforcements" in scope
    if intake:
        if (rule.get("event") != EVENT or rule.get("afterDirect", "yield") != "yield"
                or "destinations" not in scope or set(actions) - TRAVEL
                or scope.keys() - {"reinforcements", "actions", "radius", "destinations", "reference"}):
            raise ValueError("reinforcements require separate opportunity, travel and explicit destinations")
        selector = game_formation.Intake.compile(scope["reinforcements"], _position)
        scope = dict(scope, units=[], _intake=selector)
    elif not _distinct(units) or len(units) > 64:
        raise ValueError("expected distinct explicitly controlled members")
    game_formation.check_minimum(scope)
    if RANGED.intersection(actions):
        if type(scope.get("radius")) is not int or not 1 <= scope["radius"] <= 65535:
            raise ValueError("ranged actions need positive radius")
    elif "radius" in scope:
        raise ValueError("radius does not constrain an unpositioned action")
    points = destinations(scope, _position, 16)
    if "reference" in scope:
        if not TRAVEL.intersection(actions) or not isinstance(scope["reference"], dict):
            raise ValueError("reference requires a movement action and a grid point")
        scope = dict(scope, reference=_position(scope["reference"]))
    if points is not None:
        if not TRAVEL.intersection(actions):
            raise ValueError("destinations require a movement action")
        if intake and len(points) * len(actions) > 16:
            raise ValueError("too many reinforcement destinations for one ballot")
        scope = dict(scope, destinations=points)
    mode = scope.get("mode", "group")
    signals = set(rule.get("reconsiderOn", ()))
    if "area" in scope:
        area = scope["area"]
        if (not isinstance(area, dict) or set(area) != {"center","radius"}
                or type(area["radius"]) is not int or not 0 <= area["radius"] <= 65535):
            raise ValueError("area requires a center and a nonnegative radius")
        scope = dict(scope, area=dict(center=_position(area["center"]),radius=area["radius"]))
    if "includeNew" in scope:
        if (rule.get("event") != EVENT or mode != "available" or rule.get("afterDirect","yield") != "yield"
                or "visitRadius" in scope):
            raise ValueError("includeNew needs available opportunity, direct takeover and no itinerary")
        more = game_formation.Intake.compile(scope["includeNew"], _position)
        if more.locate or len(units) + more.limit > 64:
            raise ValueError("includeNew only controls visible members and at most 64 total")
        more.continuing = True
        scope = dict(scope, _intake=more)
    if "joined" in signals and "includeNew" not in scope:
        raise ValueError("joined requires includeNew")
    if "eventMembers" in scope and (mode != "available" or not signals
            or scope["eventMembers"] != "affected" or "visitRadius" in scope):
        raise ValueError("eventMembers:affected requires available and reconsiderOn without itinerary")
    if "escort" in scope:
        link = scope["escort"]
        if rule.get("event") != EVENT or not isinstance(link, dict):
            raise ValueError("escort requires an opportunity scope")
        if link.get("rally") and (points or not isinstance(link.get("apartActions"), list)
                                  or not any(a in TRAVEL for a in link["apartActions"] if isinstance(a, str))):
            raise ValueError("rally requires movement in apartActions instead of fixed destinations")
        if isinstance(link.get("apartActions"), list):
            choices = [a for a in link["apartActions"] if isinstance(a, str)]
            slots = len(link["peers"]) if link.get("rally") and isinstance(link.get("peers"), list) else len(points or ())
            if sum((slots or 4) if a in TRAVEL else 1 for a in choices) > 16:
                raise ValueError("too many separated actions for a ballot")
    for field in ("targetTypes", "targetKinds"):
        if field in scope and ("attack" not in actions or not _distinct(scope[field])):
            raise ValueError(field + " requires attack and distinct target values")
    if "visitRadius" in scope:
        radius = scope["visitRadius"]
        if (rule.get("event") != EVENT or not points or type(radius) is not int
                or not 0 <= radius < scope["radius"] or set(actions) - RANGED):
            raise ValueError("visitRadius requires opportunity, explicit destinations and 0 <= visitRadius < radius")
        if len(points)*len(set(actions) & TRAVEL) + int("attack" in actions) > 16:
            raise ValueError("too many waypoint actions for a ballot")
        scope = dict(scope, _journey=Waypoints(tuple(points), radius))
    if rule.get("event") == EVENT and (("attack" not in actions and "_journey" not in scope
                                          and not rule.get("phased")
                                          and not signals and not intake and not scope.get("escort", {}).get("apartActions"))
                                         or mode not in ("group","available")):
        raise ValueError("opportunity needs attack, phases, visitRadius, apartActions or reinforcements and group or available")
    if mode in ("group","available"):
        return [scope]
    if mode != "affected" or "event" not in rule:
        raise ValueError("affected requires an event, otherwise choose group")
    return [dict(scope, units=[uid], pool=tuple(units)) for uid in units]


def _eligible(scope, event):
    if "pool" not in scope:
        return 1
    hit = set(map(str, event.get("ids", ()))) & set(scope["pool"])
    return len(hit) if scope["units"][0] in hit else 0


def inside(scope, point):
    area = scope.get("area")
    return not area or distance(_position(point), area["center"]) <= area["radius"]


def _dest(scope, point, origin):
    if not inside(scope, point):
        return False
    if (trip := scope.get("_journey")) and (
            point not in trip.offered() or all(distance(point, src) <= trip.tolerance for src in origin)):
        return False
    if "destinations" in scope and point not in scope["destinations"]:
        return False
    return all(distance(point, src) <= scope["radius"] for src in origin)


def _points(scope, view):
    mine = entities(view, "owned")
    return [cell(mine[k]["cell"]) for k in scope["units"]]


def _visible_enemy(target, group, limit):
    return (
        target.get("relation") == "enemy"
        and target.get("cell")
        and all(distance(cell(target["cell"]), p) <= limit for p in group)
    )


def _allows(scope, obj):
    return all(key not in scope or obj.get(field) in scope[key]
               for key, field in (("targetTypes", "type"), ("targetKinds", "kind")))


def choices(scope, view, *, gaps=None):
    """Map targets to *currently* eligible actors, without ranking tactics."""
    if "attack" not in scope["actions"]:
        return {}
    units = scope["units"]
    origins = dict(zip(units, _points(scope, view)))
    seen = entities(view, "entities")
    mine = entities(view, "owned")
    result = {}
    for uid, target in seen.items():
        if (uid in mine or type(target.get("owner")) is not int
                or target["owner"] == view["player"] or target.get("health",1) <= 0
                or not _visible_enemy(target, (), scope["radius"]) or not inside(scope, target["cell"])):
            continue
        nearby = tuple(k for k, pos in origins.items() if distance(pos, target["cell"]) <= scope["radius"])
        if nearby and (len(nearby) == len(units) or scope.get("mode") == "available"):
            if _allows(scope, target):
                result[uid] = nearby
            elif gaps is not None and target.get("type"):
                gaps[target["type"]] = target.get("kind")
    return result


def contains(scope, command, event, view):
    """Check the concrete command again, including a moving target, on every fresh observation."""
    params = command["params"]
    action = params.get("action")
    if scope.get("mode") == "available":
        units = params.get("units")
        if not _distinct(units) or not set(units).issubset(scope["units"]):
            return False
        scope = dict(scope, units=units)
    if (
        command["method"] != "order-group"
        or not _eligible(scope, event)
        or params.get("units") != scope["units"]
        or action not in scope["actions"]
    ):
        return False
    keys = {"action", "units"}
    try:
        if "area" in scope and not all(inside(scope, point) for point in _points(scope, view)):
            return False
        if action in TRAVEL:
            return params.keys() == keys | {"cell"} and _dest(
                scope, cell(params["cell"]), _points(scope, view)
            )
        if action == "attack":
            if params.keys() != keys | {"target"}:
                return False
            target = params["target"]
            seen = entities(view, "entities")[target]
            return ((event.get("kind") != EVENT or target in event["ids"])
                    and target not in entities(view, "owned")
                    and type(seen.get("owner")) is int and seen["owner"] != view["player"]
                    and seen.get("health",1)>0
                    and _allows(scope, seen) and inside(scope, seen["cell"])
                    and _visible_enemy(seen, _points(scope, view), scope["radius"]))
        return params.keys() == keys
    except (TypeError, KeyError, ValueError):
        return False


def _directions(scope, points, before, room):
    if "destinations" in scope:
        return [dict(p) for p in scope["destinations"] if _dest(scope, p, points)]
    # A single group click must fit everyone's envelope. Sample its boundary
    # symmetrically. Previously observed ground is an alternative, not a safe zone.
    r = scope["radius"]
    low = {k: max(0, max(p[k] for p in points) - r) for k in ("x", "y")}
    high = {k: min(p[k] for p in points) + r for k in ("x", "y")}
    if area := scope.get("area"):
        for k in low:
            low[k] = max(low[k], area["center"][k] - area["radius"])
            high[k] = min(high[k], area["center"][k] + area["radius"])
    if any(low[k] > high[k] for k in low):
        return []
    center = {k: sum(p[k] for p in points) // len(points) for k in low}
    unique = []

    def add(p):
        if (
            p not in unique
            and p not in points
            and all(low[k] <= p[k] <= high[k] for k in low)
            and _dest(scope, p, points)
        ):
            unique.append(p)

    edges = {-1: low, 0: center, 1: high}
    for dx, dy in (
        (1, 0),
        (-1, 0),
        (0, 1),
        (0, -1),
        (1, 1),
        (-1, -1),
        (1, -1),
        (-1, 1),
    ):
        add(dict(x=edges[dx]["x"], y=edges[dy]["y"]))
    if before:
        old = entities(before.world, "owned")
        for uid in scope["units"]:
            if old.get(uid, {}).get("cell"):
                add(cell(old[uid]["cell"]))
    # Offer nearer destinations too, without ranking one direction by enemy or mission.
    if r > 1:
        for p in unique[:8]:
            add({k: (p[k] + center[k]) // 2 for k in low})
    return unique[:room]


def proposals(scope, event, sample, before, maximum):
    """Verb families share the finite, grammar-bounded ballot. No inferred authority."""
    matched = _eligible(scope, event)
    if not matched:
        return
    actions = scope["actions"]
    points = _points(scope, sample.world) if RANGED.intersection(actions) else []
    units = scope["units"]
    options = {a: [] for a in sorted(actions)}
    for action in options:
        base = dict(action=action, units=list(units))
        if action == "attack":
            seen = entities(sample.world, "entities")
            actors = choices(scope, sample.world)
            origins = dict(zip(units, points))
            near = [
                (max(distance(seen[k]["cell"], origins[i]) for i in group), k)
                for k, group in actors.items()
                if event.get("kind") != EVENT or k in event["ids"]
            ]
            options[action] = [dict(base, target=i, units=list(actors[i])) for _, i in sorted(near)[:maximum]]
        elif action in TRAVEL:
            options[action] = [
                dict(base, cell=p) for p in _directions(scope, points, before, maximum)
            ]
        else:
            options[action] = [base]
    capacity = maximum // matched
    # Do not privilege the first direction when several subjects change together.
    # Complete cardinal/diagonal rings or leave the call to the owner.
    reserved = sum(
        (len(v) if "destinations" in scope else min(4, len(v))) if a in TRAVEL else int(bool(v))
        for a, v in options.items()
    )
    if reserved > capacity:
        raise AmbiguousScope("too many simultaneous actions for this local ballot")
    if "attack" in options:
        options["attack"] = options["attack"][
            : capacity - reserved + int(bool(options["attack"]))
        ]
    for action in sorted(TRAVEL & options.keys()):
        count = len(options[action])
        if count > 4 and "destinations" not in scope:
            moving = len(TRAVEL & options.keys())
            fixed = sum(len(v) for a, v in options.items() if a not in TRAVEL)
            budget = (capacity - fixed) // moving
            cap = next((size for size in (16, 12, 8, 4) if size <= budget), 0)
            options[action] = options[action][:cap]
    for i in range(maximum):
        for batch in options.values():
            if not capacity:
                return
            if i < len(batch):
                yield batch[i]
                capacity -= 1

"""Compile exactly the selected waypoints into ordinary, independently receipted orders."""

from math import isqrt

from game_context import rows
from game_progress import Travel

EVENTS = frozenset(
    {
        "damage",
        "joined",
        "roster-left",
        "contact",
        "left-view",
        "production-ready",
        "hud",
        "support-change",
        "receipt",
        "arrived",
        "progress-changed",
        "advice",
        "viewer-command",
        "first-location",
        "read-error",
        "result",
        "start",
    }
)

TRAVEL_TOOLS = """
progress 中 samePlanSec 是这份计划未改变的秒数，previousDecisionSec 和 previousWaitSec 是你上次判断和主动等待分别花的实际秒数。时间只作参考，是否推进、继续观察或变更目标都由你决定。
可选 route，params 为 action（move 或 attack-move）、units（自己选择的 ID 数组）、cells（按顺序给出 {x,y} 路点）、radius（可选非负整数）、stopOn（可选事件数组）。只走你给的路点，成员都在上一点的半径内才提交下一段，每段有回执。stopOn 只取消尚未发出的段。也可以单步、等待、改令或取消。需要镜头随行可给同一轮 follow。看不见所选成员时不会盲发。
arrived 是新观察确认全部成员到了目标附近，可用于 wait.stopOn，按最远成员的横纵格差计算，单人默认 0，编组默认按人数向上取整平方根。progress-changed 表示成员离开名册。progress 是观测时长、上次到达、每条移动指令的距离及同格时长。同格不代表失败，提交也不代表到达。可以用 milestone 给自己当前在意的事起个名字，后续能看到持续了几秒，改名重新计时，空串清除。由你判断是否继续原计划。"""


def radius(n):
    return 0 if n == 1 else 1 + isqrt(n - 1)


def cell(value):
    if isinstance(value, list) and len(value) == 2:
        value = dict(zip(("x", "y"), value))
    if (
        not isinstance(value, dict)
        or value.keys() != {"x", "y"}
        or any(type(v) != int for v in value.values())
    ):
        raise ValueError("route requires grid cells")
    return dict(value)


def reject_nested_conditions(method, params):
    # These belong on the entire queued operation. A batch or building order
    # is one driver call, not a collection of individually armed reactions.
    reserved = {"when", "react", "test", "subject", "subjects", "afterMs", "expiresMs", "event",
                "after", "afterArrival", "afterObservation", "routeTail", "cancelOn", "membersFrom",
                "boundMembers", "branch", "locate"}
    for name in ("orders", "afterOrders"):
        children = params.get(name, [])
        for child in children if isinstance(children, list) else ():
            if isinstance(child, dict) and child.keys() & (reserved | {"stopOn"}):
                raise ValueError("conditional suborder inside batch; use a separate step")
    if method not in {"route", "wait", "monitor"}:
        reserved.add("stopOn")
    if params.keys() & reserved:
        raise ValueError("place a conditional order at step level, not inside params")


def expand_steps(steps):
    plan = []
    for item in steps:
        if set(item) & {"afterArrival", "cancelOn", "arrivalRadius", "routeTail"}:
            raise ValueError("reserved route fields")
        reject_nested_conditions(item["method"], item.get("params", {}))
        if item["method"] != "route":
            plan.append(item)
            continue
        spec = item["params"]
        ids = spec.get("units")
        if (
            spec.keys() - {"action", "units", "cells", "radius", "stopOn"}
            or spec.get("action") not in ("move", "attack-move")
            or not isinstance(ids, list)
            or not ids
            or not all(isinstance(uid, str) and uid.strip() for uid in ids)
            or len(ids) != len(set(ids))
        ):
            raise ValueError("route requires an action and distinct selected units")
        stop = spec.get("stopOn", [])
        r = spec.get("radius", radius(len(ids)))
        if not isinstance(stop, list) or not all(isinstance(k, str) and k in EVENTS for k in stop):
            raise ValueError("unknown route stopOn event")
        if type(r) != int or r < 0 or not isinstance(spec.get("cells"), list) or not spec["cells"]:
            raise ValueError("invalid route radius or waypoints")
        points = [cell(x) for x in spec["cells"]]
        for i, point in enumerate(points):
            req = dict(
                item,
                method="order-group" if len(ids) > 1 else "act",
                params=dict(
                    action=spec["action"],
                    cell=point,
                    **({"units": list(ids)} if len(ids) > 1 else {"unit": ids[0]}),
                ),
                arrivalRadius=r,
                cancelOn=list(stop),
            )
            if i:
                req.update(
                    after="previous",
                    afterArrival=True,
                    routeTail=True,
                    when=dict(units=list(ids), arrived=points[i - 1], radius=r),
                )
                req.pop("react", None)  # Only the first waypoint is an independent trigger.
                req.pop("branch", None)
                # The actor's expectation is for the whole route.
            if i + 1 < len(points):
                req.pop("expectation", None)
            plan.append(req)
    return plan


def subjects(p):
    return {str(x) for x in (p.get("units") or [p.get("unit")]) if x is not None}


def travel(request):
    p = request.get("params") or {}
    method = request.get("method")
    if method == "batch":
        return {k for op in p.get("orders", []) for k in subjects(op)}, None
    if method not in ("order-group", "act", "garrison", "repair-bridge") or p.get("action") == "camera":
        return set(), None
    members = subjects(p)
    if not members or p.get("action") not in ("move", "attack-move"):
        return members, None
    try:
        dest = cell(p.get("cell"))
    except ValueError:
        return members, None
    return members, Travel(tuple(sorted(members)), dest, request.get("arrivalRadius", radius(len(members))))


def positions(sample):
    return {
        str(o["id"]): (o["cell"]["x"], o["cell"]["y"])
        for o in rows(sample.world.get("owned"))
        if o.get("cell")
    }


def distance_to(move, cells):
    return max(max(abs(x - move.destination["x"]), abs(y - move.destination["y"])) for x, y in cells)

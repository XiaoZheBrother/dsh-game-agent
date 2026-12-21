"""Turn actor-specified public subjects into an attempt to select them in the game UI."""

from dataclasses import asdict

import ra2_travel
from game_control import Subject, selection

MANUAL = """
mine 记录归属。前线可用 check-control(unit 或 units) 核实当前能框选的机动单位，包含 inViewOthers 中关系为 unknown 或 ally 的可见对象。也可直接用 act 或 order-group 提交 move(cell) 或 attack(target，常规点击可见对象)。多组可用独立 steps。界面会把成员和目的地放在同一视野，每次重新核对，错选或漏选就不点目标。via=player-ui 时 selected 是本次选中证据，submitted 只代表点过目标。后续 selectedLater 是可核实的位置，null 表示暂无观测。"""


def attempt(method, params, old, current, original, visible):
    key = "unit" if "unit" in params else "units"
    ids = [params[key]] if key == "unit" else params.get(key, [])
    if type(current.get("player")) is not int or current["player"] != old.get("player"):
        raise ValueError("player changed")
    if current.get("perspective") != "viewport" or old.get("sessionId") != current.get("sessionId"):
        raise ValueError("different player view")
    action = "check-control" if method == "check-control" else params.get("action")
    fields = {"check-control": set(), "move": {"action", "cell"}, "attack": {"action", "target"}}
    if action not in fields or set(params) != fields[action] | {key}:
        raise ValueError("player selection supports check-control, move(cell) or attack(visible target)")
    player = current["player"]

    def eligible(s):
        return s.kind in ("infantry", "vehicle", "aircraft") and (
            (s.relation == "self" and s.owner == player)
            or (s.relation in ("unknown", "ally") and s.owner != player)
        )

    members = selection(ids, original, visible, eligible=eligible, maximum=64)
    spec = {
        "action": action,
        "subjects": [asdict(s) for s in members],
        "player": player,
        "frame": current["frame"],
    }
    if action == "attack":
        target = Subject.visible(params["target"], visible)
        if target != Subject.visible(target.id, original) or target.id in ids:
            raise ValueError("target changed or is in the selection")
        spec["target"] = asdict(target)
    elif action == "move":
        cell = ra2_travel.cell(params["cell"])
        if not all(0 <= i <= 511 for i in cell.values()):
            raise ValueError("cell out of range")
        spec["cell"] = cell
    return spec

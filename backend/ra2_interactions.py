"""Typed, actor-selected interactions using the stock player's context clicks.

The game still decides capacity, access, ore presence and the resulting mission.
Names below describe stock capabilities, not destinations, priorities or tactics.
"""

from ra2_building import indexes
from ra2_travel import cell

CLICKS = {"board": "attack", "unload": "attack", "harvest": "move"}
CARRIERS = {"HTK", "FV", "BFRT", "LCRF", "SAPC", "YHVR", "SHAD", "TRNS"}
MINERS = {"HARV", "CMIN"}
REFINERIES = {"NAREFN", "GAREFN"}


def tools(actions):
    if not any(op in actions for op in CLICKS.values()):
        return ""
    entries = []
    if "attack" in actions:
        entries.extend(['board 登车(unit=步兵,target=己方载具)', 'unload 交矿(unit=矿车,target=己方精炼厂)'])
    if "move" in actions:
        entries.append('harvest 尝试采矿(unit=矿车,cell=自己辨认的矿格)')
    return ("\n单独用 act 的扩展 action，每项一步，" + "、".join(entries)
            + "。对象需同时可见。只发送普通点选，未读到矿量或载员时不能由提交、消失或钱变多推定成功。")


def context_click(order, previous, current, actions):
    what = order["action"]
    mapping = CLICKS[what]
    dest = "cell" if what == "harvest" else "target"
    if mapping not in actions or order.keys() != {"action", "unit", dest}:
        raise ValueError(f"{what} needs one unit and {dest} with an available context click")
    unit = order["unit"]
    fields = {}
    subjects = [unit]
    if dest == "target":
        fields["target"] = order["target"]
        subjects.append(order["target"])
    else:
        point = cell(order["cell"])
        if not all(0 <= n <= 511 for n in point.values()):
            raise ValueError("resource cell outside the playable coordinate range")
        fields["cell"] = point

    def signature(view):
        if (view.get("perspective") != "viewport" or type(view.get("player")) is not int
                or not view.get("sessionId")):
            raise ValueError("the player's own viewport is required")
        owned, visible = indexes(view)
        items = []
        for uid in subjects:
            a, b = owned.get(uid), visible.get(uid)
            if not a or not b or any(
                e.get("owner") != view["player"] or e.get("relation") not in (None, "self")
                or (e.get("health") or 0) <= 0 for e in (a, b)
            ) or any(a.get(k) != b.get(k) for k in ("kind", "type")):
                raise ValueError(f"{what} requires visible, living, owned objects")
            items.append((b["kind"], b["type"]))
        if what == "board":
            if (items[0][0] != "infantry" or items[1][0] not in ("vehicle", "aircraft")
                    or items[1][1] not in CARRIERS):
                raise ValueError("board needs infantry and a passenger transport")
        else:
            if items[0][0] != "vehicle" or items[0][1] not in MINERS:
                raise ValueError("a mining vehicle is required")
            if what == "unload" and (items[1][0] != "building" or items[1][1] not in REFINERIES):
                raise ValueError("unload needs a refinery")
        return view["sessionId"], view["player"], items

    if signature(previous) != signature(current) or current["frame"] < previous["frame"]:
        raise ValueError("interaction participants or match changed")
    # Use the driver's reviewed native path for a one-member group. This includes
    # the final observation inside ControlClient, not just our initial read.
    return dict(action=mapping, units=[unit], **fields)

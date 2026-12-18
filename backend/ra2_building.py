"""One target-click contract across live play and recorded matches."""

from game_context import rows


def indexes(view):
    return tuple({str(o["id"]): o for o in rows(view.get(key))} for key in ("owned", "entities"))


def building_interaction(order, previous, current, actions):
    """The engine's object click is called attack. Its old capture alias only accepts oil.

    Never infer a click from the actor's prose or assume a change of ownership.
    Recheck both IDs before mapping an explicit single-engineer request.
    """
    ids = order.get("units", []) + ([order["unit"]] if "unit" in order else [])
    if len(ids) != 1 or "target" not in order or set(order) - {"action", "unit", "units", "target"}:
        raise ValueError("capture requires one engineer and one explicit target ID")
    uid, target = ids[0], order["target"]
    pair = None
    for view in (previous, current):
        owned, visible = indexes(view)
        u, b = visible.get(uid, {}), visible.get(target, {})
        player = view.get("player")
        if (
            player is None
            or uid not in owned
            or u.get("owner") != player
            or u.get("kind") != "infantry"
            or u.get("type") not in {"ENGINEER", "SENGINEER", "YENGINEER"}
            or (u.get("health") or 0) <= 0
        ):
            raise ValueError("capture requires a visible owned engineer")
        if (
            target in owned
            or b.get("kind") != "building"
            or b.get("owner") in (None, player)
            or b.get("relation") in ("self", "ally", "allied")
            or not b.get("type")
            or (b.get("health") is not None and b["health"] <= 0)
        ):
            raise ValueError("capture requires a visible non-owned building")
        key = player, u["type"], b["type"], b["owner"], b.get("relation") == "neutral"
        if pair is not None and pair != key:
            raise ValueError("building interaction changed during preflight")
        pair = key
    if b["type"] == "CAOILD" and b.get("relation") == "neutral" and "capture" in actions:
        action = "capture"
    else:
        if "attack" not in actions:
            raise ValueError("native object click unavailable")
        action = "attack"
    return {"action": action, "unit": uid, "target": target}

"""Map visible sidebar categories and confirmed player roster onto the shared desk."""

from game_context import rows


def public_line(world):
    if not isinstance(world.get("sidebar"), list) or not isinstance(world.get("production"), list):
        return None
    lanes, work, members = {}, {}, {}
    for row in world["sidebar"]:
        if row.get("type") and row.get("tab") is not None:
            lanes.setdefault(str(row["tab"]), set()).add(row["type"])
    for job in world["production"]:
        total = job.get("total") or 0
        pause = bool(job.get("onHold") or job.get("suspended") or total <= 0)
        work[job["type"]] = ((job.get("progress") or 0) / total if total > 0 else 0, pause)
    for unit in rows(world.get("owned")):
        if unit.get("owner") != world.get("player") or not unit.get("type"):
            continue
        p = unit.get("cell") or {}
        xy = (p["x"], p["y"]) if p.get("x") is not None and p.get("y") is not None else None
        members[str(unit["id"])] = (unit["type"], unit.get("health"), xy)
    return {"lanes": lanes, "active": work, "members": members, "cash": world.get("cash")}

"""Map visible sidebar categories and confirmed player roster onto the shared desk."""

from game_context import rows
from collections import Counter


def _supply(known, lanes, members):
    """Classify visible capabilities only. No build order, unit count goal or mission name."""
    owned = Counter(x[0] for x in members.values())
    offered = {name for items in lanes.values() for name in items}
    sites = {"GAREFN", "NAREFN"}
    carriers = {"CMIN", "HARV", "HORV"}
    standalone = {"CAOILD", "YAREFN"}
    options = sites | carriers | standalone
    evidence = {k: owned[k] for k in sorted(owned.keys() & options)}
    out = {"mode": "possible" if evidence or options & offered else "unknown",
           "available": sorted(offered & options)}
    if known:
        out.update(inRoster=evidence, passive=sum(owned[k] for k in standalone), links={
            "collection": {"site": sum(owned[k] for k in sites),
                           "carrier": sum(owned[k] for k in carriers)}
        })
    return out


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
    roster = world.get("owned")
    # Observation archives use a keyed map; live snapshots can be tabular.
    keyed = isinstance(roster, dict) and "columns" not in roster
    known = (keyed or isinstance(roster, list) or
             (isinstance(roster, dict) and isinstance(roster.get("rows"), list))) and type(world.get("player")) is int
    values = roster.values() if keyed else rows(roster)
    for unit in values:
        if not isinstance(unit, dict) or not unit.get("type") or unit.get("id") is None or unit.get("owner") is None:
            known = False
            continue
        if unit.get("owner") != world.get("player") or not unit.get("type"):
            continue
        p = unit.get("cell") or {}
        xy = (p["x"], p["y"]) if p.get("x") is not None and p.get("y") is not None else None
        members[str(unit["id"])] = (unit["type"], unit.get("health"), xy)
    return {"lanes": lanes, "active": work, "members": members, "cash": world.get("cash"),
            "supply": _supply(known, lanes, members), "rosterKnown": known}

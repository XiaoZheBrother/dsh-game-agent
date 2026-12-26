"""Map the player's own RA2 observation to a picture, never query hidden units."""

from game_context import rows
from game_framing import Scene, Subject

# Read-only tools and unknown commands cannot downgrade a deliberate shot.
LOCATED_WRITES = frozenset({"act", "batch", "order-group", "place-building",
                            "garrison", "evacuate", "set-primary", "repair-bridge"})


def displaced(view, cell):
    """A location check moved the camera away from a stationary follow target."""
    vp = view.get("viewport")
    if not vp or not vp.get("width") or not vp.get("height"):
        return False
    x, y = cell["x"], cell["y"]
    return (abs(30 * (x-y) - vp["x"] - vp["width"]/2) > .38*vp["width"]
            or abs(15 * (x+y) - vp["y"] - vp["height"]/2) > .38*vp["height"])


def mentions(text, view):
    """Visible names are evidence for keeping a shot, never for issuing an order."""
    from ra2_delegation import NAMES

    if view.get("perspective") != "viewport":
        return ()
    data = view.get("entities")
    items = data.values() if isinstance(data, dict) and "columns" not in data else rows(data)
    names = {"APOC": "天启", "HTNK": "犀牛", "MTNK": "灰熊", "V3": "V3",
             "NACNST": "建造厂", "GACNST": "建造厂", "NAPOWR": "电厂", "GAPOWR": "电厂",
             "DESO": "辐射工兵", "DOG": "军犬", "ADOG": "军犬", "NAFLAK": "防空炮",
             "HARV": "矿车", "CMIN": "矿车", "E2": "动员兵",
             **dict.fromkeys(("ENGINEER", "SENGINEER", "YENGINEER"), "工程师"),
             **dict.fromkeys(("SMCV", "AMCV", "PCV"), "基地车")}
    matches = []
    for item in items:
        if item.get("relation") not in ("self", "enemy") or item.get("health") == 0:
            continue
        tag = item.get("type")
        label = names.get(tag) or NAMES.get(tag)
        if label and label in text:
            matches.append(str(item["id"]))
    return matches


def mention(text, view):
    matches = mentions(text, view)
    # Ambiguous pairs are for the speaker to disambiguate via focusIds.
    return matches if len(matches) == 1 else ()


def visible_points(view, ids):
    """A visible landmark may be discussed without becoming a combatant."""
    if view.get("perspective") != "viewport":
        return {}
    data = view.get("entities")
    items = data.values() if isinstance(data, dict) and "columns" not in data else rows(data)
    wanted = set(map(str, ids))
    return {str(e["id"]): (30 * (c["x"] - c["y"]), 15 * (c["x"] + c["y"]))
            for e in items if str(e["id"]) in wanted and e.get("health") != 0 and (c := e.get("cell"))}


def subjects(view, field):
    data = view.get(field)
    items = data.values() if isinstance(data, dict) and "columns" not in data else rows(data)
    for a in items:
        if field == "entities" and a.get("relation") != "enemy":
            continue
        cell = a.get("cell")
        if not cell or a.get("health") == 0:
            continue
        x, y = cell["x"], cell["y"]
        yield Subject(str(a["id"]), 30 * (x - y), 15 * (x + y), a.get("health"))


def scene(view):
    vp = view.get("viewport")
    if (
        not vp
        or view.get("perspective") != "viewport"
        or view.get("targetingPower")
        or view.get("terminal")
        or min(vp["width"], vp["height"]) <= 0
    ):
        return
    size = vp["width"], vp["height"]
    center = vp["x"] + size[0] / 2, vp["y"] + size[1] / 2
    return Scene(center, size, tuple(subjects(view, "owned")), tuple(subjects(view, "entities")))


def anchor(point):
    # Native isometric camera puts a ground anchor 5 half-tiles below mid-screen.
    x, y = point[0] / 30, (point[1] + 75) / 15
    a, b = round((y + x) / 2), round((y - x) / 2)
    if min(a, b) >= 0:
        return {"x": a, "y": b}

"""Map the player's own RA2 observation to a picture, never query hidden units."""

from game_context import rows
from game_framing import Scene, Subject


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

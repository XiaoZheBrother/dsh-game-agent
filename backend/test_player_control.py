"""Exercise transient player selection without a running game or external model."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
import ra2_crew
from game_control import selection
from game_progress import Progress
from game_realtime import Sample, Work
from game_world import attribution
from ra2_realtime import Ra2, indexes

SESSION = "not-a-mission-id"
SUBJECT = {
    "id": "person",
    "type": "sample",
    "owner": 14,
    "relation": "unknown",
    "kind": "infantry",
    "cell": {"x": 2, "y": 3},
}
TARGET = {
    "id": "other",
    "type": "object",
    "owner": 42,
    "relation": "enemy",
    "kind": "building",
    "cell": {"x": 3, "y": 5},
}


def view(tick=10, **changes):
    data = {
        "sessionId": SESSION,
        "player": 2,
        "frame": tick,
        "perspective": "viewport",
        "owned": [],
        "entities": [deepcopy(SUBJECT), deepcopy(TARGET)],
    }
    return Sample(SESSION, tick, dict(data, **changes))


def order(**params):
    return {"method": "act", "params": {"unit": "person", "action": "move", "cell": [3, 5], **params}}


def driver(sample, *, attach=True):
    g = object.__new__(Ra2)
    g.session, g.page, g.player_ui = SESSION, 8, attach
    g.actions = {"move", "attack", "guard", "stop"}
    g.check = SimpleNamespace(read=lambda _: sample.world)
    g.log = lambda *_: None
    return g


def test_subject_is_an_identity_not_an_owner_test():
    first = indexes(view().world)[1]
    for kind in ["infantry", "vehicle", "aircraft", "generic-object"]:
        obj = {"person": dict(first["person"], kind=kind)}
        found = selection(["person"], obj, obj, eligible=lambda _: True, maximum=2)
        assert found[0].kind == kind
        with pytest.raises(ValueError):
            selection(["person", "person"], obj, obj, eligible=lambda _: True, maximum=2)


@pytest.mark.parametrize(
    "case",
    [
        "disabled",
        "unknown_method",
        "not_visible",
        "owner_changed",
        "enemy",
        "neutral",
        "forged",
        "both",
        "nested",
        "power",
        "bad_cell",
        "old_session",
        "wrong_page",
        "disguised",
        "no_target",
    ],
)
def test_no_implicit_permission_or_downgrade(case):
    old, latest = view(), view(11)
    req = order()
    g = driver(latest, attach=case != "disabled")
    if case == "unknown_method":
        req["method"] = "player-order"
    elif case == "not_visible":
        old.world["entities"].pop(0)
    elif case == "owner_changed":
        latest.world["entities"][0].update(owner=2, relation="self", type="replacement")
        latest.world["owned"].append(latest.world["entities"][0])
    elif case in ("enemy", "neutral"):
        for v in old, latest:
            v.world["entities"][0]["relation"] = case
    elif case == "forged":
        req = order(x=3, pageId=99, verified=True)
    elif case == "both":
        req = order(units=["other"])
    elif case == "nested":
        req = {"method": "check-control", "params": {"units": [["person"]]}}
    elif case == "power":
        req = order(action="select-power")
    elif case == "bad_cell":
        req = order(cell=[True, 0])
    elif case == "old_session":
        old.world["sessionId"] = "old"
    elif case == "wrong_page":
        g.page = None
    elif case == "disguised":
        req = order(action="check-control")
    elif case == "no_target":
        req["params"] = {"action": "attack", "unit": "person", "target": "ghost"}
    g._write = lambda *_a, **_kw: pytest.fail("unexpected input")
    assert g.execute(req, old, latest)["status"] == "not-sent"


def test_order_review_after_selection_and_afterward_observation():
    sample, latest = view(), view(11)
    g = driver(latest)
    req = dict(order(), when={"visible": ["other"]})
    owned = deepcopy(latest.world["owned"])

    def dispatch(session, op, params, remaining_ms, *, review):
        assert op == "player-order" and params["pageId"] == 8
        assert params["subjects"][0]["id"] == "person"
        assert session == SESSION and not review(20)
        assert review(11)
        latest.world["entities"].pop()
        assert not review(11)
        return {"status": "not-sent", "via": "player-ui", "selected": ["person"], "selectionFrame": 11}

    g._write = dispatch
    result = g.execute(req, sample, latest)
    assert result["status"] == "not-sent" and latest.world["owned"] == owned
    assert "selectedLater" not in attribution(sample.world, latest.world, result)


def test_click_is_not_arrival_and_losing_view_is_not_losing_ownership():
    first, second = view(), view(12)
    g = driver(second)
    req = order()
    g._write = lambda *a, **k: {
        "status": "submitted",
        "via": "player-ui",
        "selectionFrame": 13,
        "clickFrame": 20,
        "selected": ["person"],
    }
    result = g.execute(req, first, second)
    work = Work("1", first, req, 0, 0, receipt=result)
    progress = Progress(g)
    progress.submitted(work, second)
    assert work.last_known_tick == 20
    at = view(20)
    at.world["entities"][0]["cell"] = {"x": 3, "y": 5}
    progress.observe(at, lambda *_a, **_kw: pytest.fail("earlier observation"))
    at.world["frame"] = 21
    events = []
    progress.observe(Sample(SESSION, 21, at.world), lambda kind, **kw: events.append(kind))
    assert events == ["arrived"]
    assert progress.still_there(work, at)
    missing = view(22, entities=[])
    assert not progress.still_there(work, missing)
    obs = attribution(first.world, missing.world, result)
    assert obs["noLongerOwned"] == [] and obs["selectedLater"] == [["person", None]]
    moved = attribution(first.world, at.world, result)
    assert moved["moved"] == [] and moved["selectedLater"][0][1] == {"x": 3, "y": 5}
    at.world["entities"][0]["owner"] = 3
    assert not progress.still_there(work, at)


def test_native_path_stays_native_and_role_is_checked():
    mine = dict(SUBJECT, owner=2, relation="self")
    s = view(owned=[mine], entities=[mine])
    g = driver(s)
    g._write = lambda session, op, *args: {"status": "submitted", "method": op}
    assert g.execute(order(), s, s)["method"] == "act"
    assert ra2_crew.owner({"method": "check-control"}) == "front"
    assert not ra2_crew.owner({"method": "player-order"})

"""Offline driver tests. The native order sink only records calls."""
from copy import deepcopy
from unittest.mock import Mock

import pytest
import ra2_crew
import ra2_interactions
from game_realtime import Runtime, Sample
from ra2_campaign_receipts import _native
from ra2_realtime import Ra2


def world():
    pieces = [
        dict(id=i, type=name, kind=kind, owner=0, relation="self", health=20)
        for i, name, kind in (("1", "E1", "infantry"), ("2", "HTK", "vehicle"),
                              ("3", "HARV", "vehicle"), ("4", "NAREFN", "building"))
    ]
    return dict(sessionId="same", frame=3, perspective="viewport", player=0, owned=pieces, entities=deepcopy(pieces))


def driver(view):
    d = Ra2.__new__(Ra2)
    d.check = Mock()
    d.check.read.return_value = view
    d.writer = Mock()
    d.writer.call.return_value = dict(status="submitted", commandId="test")
    d.actions = {"attack", "move"}
    return d


ORDERS = [dict(action="board", unit="1", target="2"), dict(action="unload", unit="3", target="4"),
          dict(action="harvest", unit="3", cell={"x": 7, "y": 9})]


@pytest.mark.parametrize("params", ORDERS)
def test_typed_click_at_final_read_and_receipt(params):
    v = world()
    rt = driver(v)
    s = Sample("same", 3, deepcopy(v))
    job = dict(method="act", params=deepcopy(params))
    assert ra2_crew.owner(job) == "front"
    r = rt.execute(job, s, s)
    assert r["status"] == "submitted" and r["verified"] is False
    assert r["requestedInteractions"] == [{**params, "requestedOrder": 1}]
    assert job["params"] == params
    session, method, op = rt.writer.call.call_args.args
    review = rt.writer.call.call_args.kwargs["review"]
    assert session == "same" and method == "order-group" and review(v)
    assert op["action"] == ("move" if "cell" in params else "attack")
    assert op["units"] == [params["unit"]]
    target = params.get("target")
    dest = (7, 9) if not target else None
    def verify(receipt):
        return _native(op, params["action"], op["units"], dest, target, params, receipt)
    assert verify(r) and not verify({}) and not verify(dict(r, verified=True))
    assert not verify(dict(r, requestedInteractions=[dict(r["requestedInteractions"][0],requestedOrder=True)]))
    assert not _native(op, params["action"], op["units"], dest, target, dict(params,units=[]), r)
    other = dict(params, target="9") if target else dict(params,cell={"x":3,"y":1})
    assert not _native(op, params["action"], op["units"], dest, target, other, r)
    assert not verify(dict(r, requestedInteractions=[dict(r["requestedInteractions"][0], unit="33")]))
    assert not review(dict(v, sessionId="other")) and not review(dict(v, frame=2))
    changed = deepcopy(v)
    changed["entities"][int(target or params["unit"])-1]["owner"] = 1
    assert not review(changed)
    assert not review(dict(v, entities=[]))


@pytest.mark.parametrize("params", [
    {"action":"board","unit":"1","target":"4"}, {"action":"board","unit":"3","target":"2"},
    {"action":"unload","unit":"1","target":"4"}, {"action":"harvest","unit":"3","cell":[True, 2]},
    {"action":"harvest","unit":"3","cell":[0, 700]}, {"action":"move","unit":"1","target":"2"},
    {"action":"unload","unit":"3","target":"4","cell":[0, 2]},
])
def test_invalid_pair_does_not_touch_native(params):
    s = Sample("same", 3, world())
    d = driver(s.world)
    for method, payload in [("act", params), ("batch", {"orders":[params]}), ("order-group", params)]:
        assert d.execute(dict(method=method, params=payload), s, s)["status"] == "not-sent"
    assert not d.writer.call.called


@pytest.mark.parametrize("edge", ["lost", "hidden", "older", "owner", "during", "valid", "queued"])
def test_unprivileged_context_click_obeys_fresher_sampler_before_and_after_review(edge):
    def sample(tick):
        return Sample("same", tick, dict(world(), frame=tick))
    first = sample(2)
    d = driver(sample(3).world)
    d.diff = lambda *_: []
    d.withdraw_current = Mock()
    rt = Runtime(d, lambda *_: None)
    rt.publish(first)
    job = rt.enqueue("1.1",dict(method="act",params=deepcopy(ORDERS[0])),first)
    assert job.clearance is None
    newer = sample(5)
    if edge in ("lost","during","queued"):
        newer.world["owned"].pop(1)
        newer.world["entities"][1]["relation"] = "enemy"
    if edge == "hidden":
        newer.world["entities"] = []
    if edge == "owner":
        newer.world["player"] = 2
    if edge == "queued":
        rt.publish(newer)
        rt.publish(sample(6))
    sent = []
    def native(session, method, params, *, review, still_current, **kw):
        if edge not in ("during","valid"):
            rt.publish(newer)
        ok = review(sample(4).world)
        if edge == "during":
            assert ok
            rt.publish(newer)
        if ok and still_current():
            sent.append((session,method,params))
            return dict(status="submitted",frame=4)
        return dict(status="not-sent",reason="request withdrawn")
    d.writer.call.side_effect = native
    rt.execute_one()
    assert job.receipt["status"] == ("submitted" if edge=="valid" else "not-sent")
    assert bool(sent) == (edge=="valid")
    if edge in ("lost","hidden","owner","during"):
        d.withdraw_current.assert_called_once()
    if edge=="queued":
        d.writer.call.assert_not_called()


def test_unrelated_camera_check_can_veto_a_queued_click_without_delegation():
    a = Sample("same", 2, dict(world(), frame=2))
    invalid = dict(world(), frame=3)
    invalid["owned"].pop(1)
    invalid["entities"][1]["relation"] = "enemy"
    d = driver(invalid)
    d.diff = lambda *_: []
    rt = Runtime(d, lambda *_: None)
    rt.publish(a)
    rt.enqueue("1.1",dict(method="look",params={"cell":{"x":4,"y":4}}),a)
    click = rt.enqueue("2.1",dict(method="act",params=deepcopy(ORDERS[0])),a)
    rt.execute_one()
    assert d.writer.call.call_count==1 and click.withdrawn
    rt.publish(Sample("same",4,dict(world(),frame=4)))
    d.check.read.return_value=dict(world(),frame=5)
    rt.execute_one()
    assert d.writer.call.call_count==1 and click.receipt["status"]=="not-sent"


def test_never_guess_or_substitute_interaction_or_fire_on_a_changed_object():
    s = Sample("same", 3, world())
    d = driver(world())
    for name in ("act", "batch"):
        p = ORDERS[0] if name == "act" else {"orders":ORDERS[:2]}
        d.check.read.return_value["entities"][1]["relation"] = "enemy"
        assert d.execute(dict(method=name, params=p), s, s)["status"] == "not-sent"
    d.check.read.return_value = world()
    d.actions.remove("attack")
    assert d.execute(dict(method="act", params=ORDERS[0]), s, s)["status"] == "not-sent"
    assert "board" not in ra2_interactions.tools(d.actions)
    assert not d.writer.call.called

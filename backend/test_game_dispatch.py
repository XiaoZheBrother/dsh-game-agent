"""A small unrelated workshop checks the scheduling contract without a model."""
import json
from types import SimpleNamespace
from threading import Event, Thread

import pytest

from game_dispatch import Plan
from game_loop import parse_choice
from game_realtime import Runtime, Sample, check_journal
from ra2_crew import roles
from ra2_realtime import dispatch_plan, sanitize


def test_camera_pan_is_not_the_time_of_a_player_ui_order():
    from game_response_review import _accepted
    job={"request":{"method":"order-group","params":{"action":"move","units":["u"]}}}
    rec={"at":10,"receipt":{"via":"player-ui","status":"submitted","request":"click",
                            "settled":[{"id":"pan","action":"camera","state":"submitted"}]}}
    sent={"pan":{"at":4,"params":{"action":"camera"}}}
    assert list(_accepted(job,rec,sent))==[(10,job,rec)]


def op(machine, count=1, **extra):
    return {"method": "run", "params": {"ids": machine.split(), "count": count}, **extra}


def workshop():
    events, sent = [], []

    def plan(order, sample):
        p = order["params"]
        ids = frozenset(p["ids"])
        unit = dict(order, params={"ids": p["ids"], "count": 1})
        return Plan(ids, (unit,) * p["count"] if p["count"] > 1 else (), ids)

    def run(req, origin, now):
        assert req["params"]["count"] == 1
        sent.append(" ".join(req["params"]["ids"]))
        return dict(status="submitted", checkedFrame=now.tick, settled=[{"id": str(len(sent))}])

    api = SimpleNamespace(dispatch_plan=plan, execute=run, facts=lambda s: s.world, diff=lambda *_: [])
    rt = Runtime(api, lambda kind, item: events.append((kind, item)))
    rt.publish(Sample("a", 1, {"light": False}))
    return rt, sent, events


def enqueue(rt, name, item, **kw):
    return rt.enqueue(name, item, rt.latest, **kw)


def drain(rt):
    while rt.execute_one():
        pass


def test_unrelated_work_runs_between_pieces_and_same_machine_stays_ordered():
    rt, sent, events = workshop()
    first = enqueue(rt, "1", op("wood", 3))
    enqueue(rt, "2", op("wood"))
    enqueue(rt, "3", op("metal"))
    enqueue(rt, "4", op("iron", after="1"))
    drain(rt)
    assert sent == ["wood", "metal", "wood", "wood", "iron", "wood"]
    assert first.receipt["settled"] == [{"id": n} for n in "134"]
    assert first.receipt["accepted"] == 3
    assert first.receipt["remaining"] == 0
    check_journal([e for k, e in events if k == "dispatch"])


def test_reaction_sensed_while_writer_busy_withdraws_only_stale_claim():
    rt, sent, events = workshop()
    first = enqueue(rt, "1", op("oven", 3))
    stale = enqueue(rt, "2", op("red blue"), observed_cursor=0)
    enqueue(rt, "3", op("green"), observed_cursor=0)
    group = parse_choice(json.dumps(dict(
        method="parallel", when={"test": {"path": ["light"], "eq": True}}, react=True,
        params={"steps": [op("red"), op("yellow")]})), play=True)
    for i, req in enumerate(group["steps"]):
        enqueue(rt, "4." + str(i), req, observed_cursor=0)
    started, release = Event(), Event()
    apply = rt.driver.execute

    def busy(*a):
        started.set()
        assert release.wait(3)
        return apply(*a)

    rt.driver.execute = busy
    worker = Thread(target=rt.execute_one)
    worker.start()
    try:
        assert started.wait(2)
        rt.publish(Sample("a", 2, {"light": True}))
        rt.publish(Sample("a", 3, {"light": True}))
        assert not rt.execute_one() and not first.finished.is_set()
    finally:
        release.set()
        worker.join(3)
    drain(rt)
    assert sent[:3] == ["oven", "red", "yellow"]
    assert sent.count("oven") == 3 and sent.count("green") == 1 and len(sent) == 6
    assert [e["readyTick"] for k, e in events if k == "triggers"] == [2, 2]
    assert stale.receipt["status"] == "not-sent"
    assert enqueue(rt, "1", op("oven", 3)) is first
    assert not rt.execute_one()


@pytest.mark.parametrize("reason", ["end", "cancel", "viewer", "reject", "timeout", "lost"])
def test_mid_batch_termination_does_not_claim_the_rest_or_repeat(reason):
    rt, sent, events = workshop()
    now = [2.0]
    rt.clock = lambda: now[0]
    first = enqueue(rt, "1", op("mill", 4, expiresMs=600))
    second = enqueue(rt, "2", op("box", after="1"))
    assert rt.execute_one()
    assert not first.finished.is_set()
    if reason == "cancel":
        rt.cancel({"1"})
    elif reason == "viewer":
        rt.priority_input({"id": "fresh"})
    elif reason == "end":
        rt.finish(result="done")
    elif reason == "timeout":
        now[0] += 1
    else:
        rt.driver.execute = lambda *_: {"status": "unknown" if reason == "lost" else "rejected"}
    drain(rt)
    assert sent == ["mill"]
    result = first.receipt
    assert result["accepted"] == 1 and result["status"] == ("unknown" if reason == "lost" else "partial")
    assert result["settled"] == [{"id": "1"}]
    assert result["remaining"] == 3 - int(reason == "lost")
    assert second.receipt["status"] == "not-sent"
    journal = [e for k, e in events if k == "dispatch"]
    if reason == "lost":
        assert rt.end.is_set()
        with pytest.raises(RuntimeError):
            check_journal(journal)
    else:
        check_journal(journal)


def test_suspended_rule_does_not_hold_an_independent_order_or_use_old_state():
    rt, sent, _ = workshop()
    pending = enqueue(rt, "1", op("x", when={"test": {"path": ["light"], "eq": True}}, react=True))
    rt.publish(Sample("a", 2, {"light": True}))
    rt.publish(Sample("a", 3, {"light": False}))
    enqueue(rt, "2", op("z"))
    drain(rt)
    assert not pending.finished.is_set() and sent == ["z"]
    rt.publish(Sample("a", 4, {"light": True}))
    drain(rt)
    assert sent == ["z", "x"] and pending.ready_tick == 4


def test_parallel_members_cannot_escape_ownership_or_embed_hidden_continuations():
    fleet = roles({"move", "produce"}, False)
    move = {"method": "act", "params": {"action": "move", "unit": "u1", "cell": [2, 3]}}
    make = {"method": "act", "params": {"action": "produce", "type": "new"}}
    def parse(child):
        return parse_choice(json.dumps({"steps": [{"method": "parallel",
                            "params": {"steps": [move, child]}}]}), play=True)
    with pytest.raises(ValueError, match="scope"):
        fleet.check(fleet.members["front"], parse(make), lambda _: True)
    for child in [dict(move, after="previous"), {"method": "follow"}, {"method": "parallel"},
                  dict(move, when={"test": {}}), {"method": "guide"}]:
        with pytest.raises(ValueError):
            parse(child)


def test_ra2_uses_subjects_not_targets_and_only_splits_native_quantities():
    s = Sample("s", 13, {"sidebar": [{"type": "x", "tab": 0}, {"type": "y", "tab": 1}]})
    def intent(**kw):
        return dispatch_plan(dict(method="act", params=kw), s)
    assert intent(action="produce", type="x", count=9).claims == {"queue:0"}
    assert len(intent(action="produce", type="y", count=4).pieces) == 4
    assert not intent(action="produce", type="x", count=33).pieces
    assert not intent(action="produce", type="x", count=4, commandId="spoof").pieces
    target = intent(action="attack", units=["a", "b"], target="c")
    assert target.claims == target.replaces == {"entity:a", "entity:b"}
    assert not intent(action="camera", unit="a").claims
    a = dict(action="produce", type="x", count=3)
    assert not dispatch_plan(dict(method="batch", params={"orders": [a], "onRejected": "continue"}), s).pieces
    assert not dispatch_plan(dict(method="batch", params={"orders": [a] * 33}), s).pieces
    one = {"action": "produce", "type": "x"}
    assert not dispatch_plan(dict(method="batch", params={"orders": [one] * 33}), s).pieces
    assert not dispatch_plan(dict(method="batch", params={"orders": [one, dict(one, count=32)]}), s).pieces


@pytest.mark.parametrize("dependency", ["previous", "observed", "arrived"])
def test_parallel_cannot_accidentally_release_a_followup_on_the_last_child(dependency):
    group = {"method": "parallel", "params": {"steps": [op("a"), op("b")]}}
    with pytest.raises(ValueError, match="ambiguous"):
        parse_choice(json.dumps({"steps": [group, {"method": "history"}, op("c", after=dependency)]}), play=True)


@pytest.mark.parametrize("toggle", ["while-sending", "while-queued", "persistent"])
def test_interrupted_guard_finishes_partly_and_does_not_rearm(toggle):
    rt, sent, _ = workshop()
    test = {"path": ["light"], "eq": True}
    order = enqueue(rt, "a", op("press", 3, when={"test": test}, react=True))
    rt.publish(Sample("a", 2, {"light": True}))
    def trigger():
        rt.publish(Sample("a", 3, {"light": False}))
        rt.publish(Sample("a", 4, {"light": True}))
    if toggle == "while-sending":
        send = rt.driver.execute
        def run(*args):
            result = send(*args)
            trigger()
            return result
        rt.driver.execute = run
    assert rt.execute_one()
    if toggle == "while-queued":
        trigger()
    elif toggle == "persistent":
        rt.publish(Sample("a", 3, {"light": False}))
        drain(rt)
        rt.publish(Sample("a", 4, {"light": True}))
    drain(rt)
    assert sent == ["press"] and order.receipt["status"] == "partial"
    assert order.receipt["accepted"] == 1


@pytest.mark.parametrize("method,params", [
    ("repair-bridge", {"unit": "a", "units": ["b"], "target": "t"}),
    ("repair-bridge", {"action": "camera", "unit": "x", "target": "t"}),
    ("evacuate", {"building": "a", "unit": "b"}),
    ("garrison", {"unit": "a", "units": ["b"], "target": "t"}),
])
def test_conflicting_objects_do_not_get_misclassified_or_written(method, params):
    with pytest.raises(ValueError):
        sanitize(method, params, {"camera", "attack"})
    with pytest.raises(ValueError):
        dispatch_plan(dict(method=method, params=params), Sample("s", 4, {}))


def test_an_explicit_chain_can_continue_past_the_first_reaction():
    rt, sent, _ = workshop()
    enqueue(rt, "a", op("press", react=True, when={"event": "go"}), observed_cursor=0)
    enqueue(rt, "b", op("press", after="a"), observed_cursor=0)
    end = enqueue(rt, "c", op("press", after="b"), observed_cursor=0)
    stale = enqueue(rt, "d", op("press"), observed_cursor=0)
    rt.emit("go")
    drain(rt)
    assert sent == ["press"] * 3 and end.receipt["status"] == "submitted"
    assert stale.receipt["status"] == "not-sent"


def test_blocked_continuation_does_not_delay_other_objects():
    rt, sent, _ = workshop()
    enqueue(rt, "a", op("press", 8))
    enqueue(rt, "b", op("packing", after="a"))
    enqueue(rt, "c", op("unrelated"))
    drain(rt)
    assert sent[1] == "unrelated" and sent[-1] == "packing"


@pytest.mark.parametrize("before", [0, 1])
@pytest.mark.parametrize("settled", ["submitted", "rejected", "unknown"])
def test_recovered_receipt_is_counted_exactly_once(before, settled):
    rt, sent, _ = workshop()
    batch = enqueue(rt, "a", op("press", 3))
    if before:
        assert rt.execute_one()
    rt.driver.execute = lambda *_: {
        "status": "partial" if settled == "submitted" else settled, "commandId": "X",
        "settled": [{"id": "X", "state": settled}] if settled != "unknown" else [],
    }
    drain(rt)
    result = batch.receipt
    assert len(sent) == before
    assert result["accepted"] == before + int(settled == "submitted")
    assert result["remaining"] + result["uncertain"] + result["accepted"] == result["requested"] == 3

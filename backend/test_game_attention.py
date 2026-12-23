"""Cross-game regression cases: no RA2 process, models or platform sessions required."""

import copy
import json
import threading
import time
from types import SimpleNamespace as NS

import game_attention
import pytest
import ra2_attention
from game_crew import assemble
from game_local_advice import Advisory, LocalChoice
from game_loop import Loop, parse_choice
from game_realtime import Runtime, Sample
from game_turn import Turn
from ra2_campaign import CampaignTools
from ra2_realtime import Ra2, dispatch_plan
from test_game_crew import toy
from test_realtime_delivery import Table, eventually, frame


@pytest.fixture()
def desk(tmp_path):
    t = Table()
    log = []
    rt = Runtime(t, lambda name, row: log.append((name, row)))
    rt.publish(frame())
    t.continuous_signals = {"damage"}
    t.fast_signals = {"damage"}
    t.facts = lambda sample: {"position": sample.tick}
    t.wake = {"change", "damage", "production-ready"}
    calls = []
    actors = {n: NS(thread=n) for n in toy().members}
    for name, actor in actors.items():

        def decide(msg, *a, name=name):
            calls.append((name, json.loads(msg.splitlines()[-1])))
            return '{"screen":true}'

        actor.run = decide
    crew = assemble(rt, toy(), actors, t, tmp_path, "same match", rt.log, event_driven=True)
    try:
        yield NS(rt=rt, crew=crew, log=log, calls=calls, loop=crew.loops["left"])
    finally:
        rt.finish()
        crew.join()


def test_idle_no_image_poll_and_new_events_resume(desk):
    rt = desk.rt
    runner = threading.Thread(target=desk.crew.play, daemon=True)
    runner.start()
    eventually(lambda: len(desk.calls) >= 4)
    for tick in range(2, 65):
        rt.publish(frame(tick))
    time.sleep(0.075)
    assert len(desk.calls) == 4
    rt.emit("change", tick=65)
    eventually(lambda: len(desk.calls) >= 8)
    time.sleep(0.03)
    assert len(desk.calls) == 8
    rt.finish()
    runner.join(1)
    assert not rt.fault and not rt.by_id


def test_damage_during_thinking_and_new_member(desk):
    loop, rt = desk.loop, desk.rt
    event = rt.emit("damage", tick=1, ids=["old"])
    loop.watch.sleep({"durationMs": 60000, "stopOn": ["other"]}, 0, [])
    assert loop.watch.wake["event"] == event["index"]
    rt.emit("damage", tick=1, ids=["old"])
    more = rt.emit("damage", tick=1, ids=["new"])
    loop.watch.sleep({"durationMs": 1000}, 1, [])
    assert loop.watch.wake["event"] == more["index"]


def test_actor_chooses_predicate_and_review_without_event(desk):
    loop, rt = desk.loop, desk.rt
    worker = threading.Thread(target=loop.watch.sleep, args=({"until": {"path": ["position"], "gte": 8}}, 0, []))
    worker.start()
    rt.publish(frame(7))
    time.sleep(0.03)
    assert worker.is_alive()
    rt.publish(frame(8))
    worker.join(1)
    assert loop.watch.wake["reason"] == "until"
    loop.watch.sleep({"reviewMs": 10}, 0, [])
    assert loop.watch.wake["checkProgress"] and not rt.by_id


def test_stale_success_does_not_wake_another_controller(desk):
    rt, loop = desk.rt, desk.loop
    desk.crew.loops["right"].begin_cycle(rt.latest)
    rt.emit("receipt", key="1.1", status="submitted")
    loop.begin_cycle(rt.latest)
    actual = rt.emit("receipt", key="2.1", status="not-sent")
    loop.watch.sleep({"durationMs": 1000, "stopOn": ["change"]}, 0, [])
    assert loop.watch.wake["event"] == actual["index"]


def test_only_addressed_handoff_wakes_and_no_passive_write(desk):
    rt = desk.rt
    desk.loop.tools.supported_events = {"damage", "receipt"}
    # Cross-role events come from the shared runtime, never from the game adapter.
    desk.loop.watch.validate({"stopOn": ["damage", "handoff"]})
    with pytest.raises(ValueError):
        desk.loop.watch.validate({"stopOn": ["made-up-handoff"]})
    event = rt.emit("handoff", to=["right"], sender="eyes", step=1)
    for role in ("left", "right"):
        watch = desk.crew.loops[role].watch
        watch.sleep({"durationMs": 0, "stopOn": ["handoff"]}, 0, [])
        assert watch.wake.get("event") == (event["index"] if role == "right" else None)
    eyes = desk.crew.loops["eyes"]
    eyes.begin_cycle(rt.latest)
    eyes.act({"steps": [{"method": "roll"}]}, rt.latest, 1)
    assert not rt.by_id


def test_first_matching_branch_consumes_choice_even_if_refused(desk):
    rt = desk.rt
    rt.driver.execute = lambda *a: {"status": "not-sent", "reason": "blocked"}
    for n in (1, 2):
        rt.enqueue(
            f"8.{n}", {"method": "roll", "branch": "one", "react": True, "when": {"event": "change"}}, rt.latest
        )
    rt.emit("change", tick=2)
    assert rt.execute_one()
    assert not rt.execute_one()
    assert "alternate branch" in rt.by_id["8.2"].receipt["reason"]
    assert len([row for ch, row in desk.log if ch == "dispatch" and row["status"] == "checking"]) == 1


def test_unknown_wait_invalid_before_blocking(desk):
    with pytest.raises(ValueError):
        game_attention.validate({"until": {"nonsense": 1}}, desk.rt.driver, desk.rt.driver)
    with pytest.raises(ValueError):
        game_attention.validate({"reviewMs": 0}, desk.rt.driver, desk.rt.driver)


@pytest.mark.parametrize("clause", [{"when": {"event": "handoff"}}, {"stopOn": ["handoff"]}])
def test_handoff_cannot_be_a_command_trigger_on_unrestricted_adapter(desk, clause):
    desk.loop.tools.supported_events = None
    with pytest.raises(ValueError):
        desk.loop.executable_steps([dict(method="roll", **clause)])
    translated = {"cancelOn": clause["stopOn"]} if "stopOn" in clause else clause
    with pytest.raises(ValueError):
        desk.rt.enqueue("1.1", dict(method="roll", **translated), desk.rt.latest)
    assert not desk.rt.by_id


def test_slow_local_review_never_owns_control(desk):
    rt = desk.rt
    stuck, release = threading.Event(), threading.Event()

    def stalled(_):
        stuck.set()
        release.wait(2)
        return "A2"

    model = Advisory(stalled, NS(observe=lambda *args: (None, [{"id": "one"}]), valid=lambda *a: True), rt.log)
    model.connect(
        lambda old, cur: (
            (rt.latest, len(rt.events), rt.events[cur:]) if old is None else (time.sleep(0.01) or (old, cur, []))
        ),
        lambda sample: {},
        rt.end.is_set,
    )
    model.start()
    try:
        assert stuck.wait(1)
        rt.enqueue("5.1", {"method": "roll"}, rt.latest)
        assert rt.execute_one() and not release.is_set()
        assert list(rt.by_id) == ["5.1"] and not model.current(rt.latest)
        release.set()
        eventually(lambda: model.current(rt.latest))
        assert model.current(rt.latest)["opinionOnly"]["subject"] == "one"
        assert model.current(frame(session="other")) == {}
        model.ttl = 0
        time.sleep(0.02)
        assert model.current(rt.latest) == {}
    finally:
        release.set()
        model.close()


def test_failed_local_review_never_retries_an_order(desk):
    rt = desk.rt
    choose = LocalChoice(1, "offline", timeout=0.05)
    side = Advisory(choose, NS(observe=lambda *a: (None, [{"id": "one"}])), rt.log)
    side.connect(lambda old, cur: time.sleep(0.01) or (rt.latest, 0, []), lambda s: {}, rt.end.is_set)
    side.start()
    try:
        eventually(lambda: any(n == "local-advice" and row["status"] == "failed" for n, row in desk.log))
        assert not rt.by_id and not rt.fault and not side.current(rt.latest)
    finally:
        side.close()


def world(tick, visible=True):
    a = {
        "id": "a",
        "kind": "building",
        "type": "A",
        "owner": 1,
        "relation": "self",
        "cell": {"x": 1, "y": 1},
        "health": 25,
    }
    return Sample(
        "game",
        tick,
        {"sessionId": "game", "frame": tick, "player": 1, "owned": [a], "entities": [a] if visible else []},
    )


def test_permitted_locate_rechecks_after_pan():
    game = Ra2.__new__(Ra2)
    game.actions = {"repair"}
    game.player_ui = True
    item = {
        "method": "act",
        "params": {"unit": "a", "action": "repair"},
        "locate": True,
        "when": {"test": {"path": ["mine", "a", "health"], "lt": 50}},
    }
    origin = world(1, False)
    for actual in ("ok", "lost", "healed", "identity", "foreign", "stale"):
        calls = []

        def write(session, method, params, *_, calls=calls):
            calls.append(method)
            return {"status": "confirmed" if method == "look" else "submitted", "frame": 3}

        game._write = write
        latest = world(2, False)
        after = world(3).world
        if actual == "lost":
            after["owned"] = []
        if actual == "healed":
            after["owned"][0]["health"] = 90
        if actual == "identity":
            after["owned"][0]["type"] = "B"
        if actual == "foreign":
            after["sessionId"] = "other"
        if actual == "stale":
            after["frame"] = 1
        source = iter([latest.world, after])
        game.check = NS(read=lambda _, source=source: next(source))
        r = game.execute_until(item, origin, latest, lambda: 5000)
        assert calls == (["look", "act"] if actual == "ok" else ["look"])
        assert r["status"] == ("submitted" if actual == "ok" else "partial")
        if actual != "ok":
            assert r["operation"]["status"] == "not-sent"


def test_public_prior_members_and_no_predicted_spawn():
    old, here = world(1), world(5)
    unit = {"id": "m", "kind": "infantry", "type": "M", "owner": 1, "relation": "self"}
    old.world["owned"].append(unit)
    source = NS(
        request={"method": "garrison", "params": {"unit": "m", "target": "a"}}, origin=old, last_known_tick=3
    )
    prior = {"method": "evacuate", "params": {"unit": "a"}}
    step = {
        "method": "order-group",
        "params": {"action": "move", "cell": [3, 4]},
        "membersFrom": "2.1",
        "after": "observed",
        "expiresMs": 1000,
    }
    ra2_attention.validate_extensions(step)
    compiled = ra2_attention.bind_members(step, prior, source, here)
    assert compiled["params"]["units"] == ["m"]
    with pytest.raises(ValueError):
        ra2_attention.check_members(compiled, here.world)
    current = copy.deepcopy(here.world)
    current["owned"].append(unit)
    current["entities"].append(unit)
    ra2_attention.check_members(compiled, current)
    unit["type"] = "new"
    with pytest.raises(ValueError):
        ra2_attention.check_members(compiled, current)
    with pytest.raises(ValueError):
        ra2_attention.bind_members(step, prior, source, Sample("different", 6, here.world))


@pytest.mark.parametrize("change", ["none", "hostile", "member", "hidden", "target", "player"])
def test_last_native_garrison_review_cannot_become_an_attack(change):
    actual = world(3)
    unit = {"id": "m", "kind": "infantry", "type": "M", "owner": 1, "relation": "self"}
    actual.world["owned"].append(unit)
    actual.world["entities"].append(unit)
    game = Ra2.__new__(Ra2)
    game.actions = {"attack"}
    game.garrisoned = set()
    game.check = NS(read=lambda _: actual.world)
    def write(*a, review):
        last = copy.deepcopy(actual.world)
        last["frame"] = 5
        if change=="hostile":
            last["entities"][0].update(owner=7,relation="enemy")
        elif change=="target":
            last["entities"][0]["type"]="other"
        elif change=="member":
            last["owned"][-1]["type"]="other"
        elif change=="hidden":
            last["entities"]=[e for e in last["entities"] if e["id"]!="m"]
        elif change=="player":
            last["player"]=9
        return {"status":"submitted" if review(last) else "not-sent"}
    game._write=write
    req={"method":"garrison","params":{"units":["m"],"target":"a"}}
    result=game.execute_until(req,actual,actual,lambda:2500)
    if change=="none":
        assert result["status"]=="submitted"
        assert result["checkedFrame"]==result["checkedRoster"]["frame"]==5
    else:
        assert result["status"]=="not-sent" and not game.garrisoned


def test_binding_uses_verified_dispatch_identities_if_intent_preceded_their_return():
    # A player authorized an entry before the previous exit had become visible.
    draft, actual, later = world(1), world(3), world(6)
    unit = {"id": "m", "kind": "infantry", "type": "M", "owner": 1, "relation": "self"}
    actual.world["owned"].append(unit)
    actual.world["entities"].append(unit)
    game = Ra2.__new__(Ra2)
    game.actions = {"attack"}
    game.garrisoned = set()
    game.check = NS(read=lambda _: actual.world)
    def write(*args, review):
        assert review(game.check.read("observe"))
        return {"status": "submitted", "commandId": "receipt"}
    game._write = write
    entered = {"method": "garrison", "params": {"units": ["m"], "target": "a"}}
    receipt = game.execute_until(entered, draft, actual, lambda: 2500)
    assert receipt["status"] == "submitted"
    # A delay can straddle a takeover. Entry must never silently turn
    # into a hostile attack. A vacated, visibly neutral building is valid.
    for relation in ("enemy", "unknown", "neutral"):
        during = copy.deepcopy(actual)
        during.world["owned"] = [unit]
        during.world["entities"][0].update(owner=7, relation=relation)
        game.check = NS(read=lambda _, sample=during: sample.world)
        result = game.execute_until(entered, draft, during, lambda: 2500)
        assert result["status"] == ("submitted" if relation == "neutral" else "not-sent")
    game.check = NS(read=lambda _: actual.world)
    for changed in ("player", "cell", "type"):
        invalid = copy.deepcopy(draft)
        if changed == "player":
            invalid.world["player"] = 9
        elif changed == "cell":
            invalid.world["entities"][0]["cell"] = {"x": 70, "y": 50}
        else:
            invalid.world["owned"].append(dict(unit, type="a-different-unit"))
        assert game.execute_until(entered, invalid, actual, lambda: 2500)["status"] == "not-sent"
    origin = NS(origin=draft, last_known_tick=4, request=entered, receipt=receipt)
    previous = {"method": "evacuate", "params": {"building": "a"}}
    step = {
        "method": "order-group",
        "params": {"action": "move", "cell": [8, 9]},
        "membersFrom": "1.1",
        "after": "observed",
        "expiresMs": 2000,
    }
    bound = ra2_attention.bind_members(step, previous, origin, later)
    assert bound["params"]["units"] == ["m"]
    with pytest.raises(ValueError):
        ra2_attention.check_members(bound, later.world)
    ra2_attention.check_members(bound, actual.world)
    for field, value in [("id", "not-m"), ("owner", 2), ("type", "other")]:
        different = copy.deepcopy(actual.world)
        different["owned"][-1][field] = value
        with pytest.raises(ValueError):
            ra2_attention.check_members(bound, different)
    with pytest.raises(ValueError):
        ra2_attention.bind_members(step, previous, NS(**{**vars(origin), "receipt": {}}), later)
    receipt["checkedFrame"] += 1
    with pytest.raises(ValueError):
        ra2_attention.bind_members(step, previous, origin, later)
    for state in (actual, draft):
        del state.world["entities"][0]["cell"]
    origin.receipt = game.execute_until(entered, draft, actual, lambda: 2500)
    assert origin.receipt["status"] == "submitted" and origin.receipt["checkedRoster"] is None
    with pytest.raises(ValueError):
        ra2_attention.bind_members(step, previous, origin, later)


def test_offer_only_reusable_groups_in_receipt_order(desk):
    old, later = world(1), world(7)
    old.world["owned"].append({"id": "m", "kind": "infantry", "type": "M", "owner": 1})
    source = NS(
        key="1.1",
        request={"method": "garrison", "params": {"target": "a", "unit": "m"}},
        receipt={"status": "submitted"},
        origin=old,
        last_known_tick=4,
        completed_cursor=11,
    )
    left = NS(
        key="2.1",
        request={"method": "evacuate", "params": {"building": "a"}},
        receipt={"status": "submitted"},
        origin=old,
        last_known_tick=3,
        completed_cursor=10,
    )
    adapter = NS(
        rt=NS(cv=desk.rt.cv, by_id={source.key: source, left.key: left}),
        role=NS(camera=True),
        mine=lambda key: True,
    )

    def available():
        p = {}
        ra2_attention.continuations(adapter, later, p)
        return [z["source"] for z in p.get("reservations", [])]

    assert available() == ["1.1"]
    later.world["entities"][0]["relation"] = "enemy"
    assert available() == []
    later.world["entities"][0]["relation"] = "self"
    source.receipt["checkedRoster"] = None
    assert available() == []
    del source.receipt["checkedRoster"]
    source.last_known_tick = 7
    assert available() == []
    source.last_known_tick = 4
    left.completed_cursor = 12
    assert available() == []
    assert not Ra2.current_member_source(source, adapter.rt.by_id.values())


def test_route_only_branches_at_first_waypoint(desk):
    rt = desk.rt
    rt.driver.ready = lambda *args: True
    loop = Loop(rt, NS(thread="x"), None, "test", CampaignTools, rt.log)
    loop.step = 101
    cmd = {
        "method": "route",
        "params": {"action": "move", "units": ["m"], "cells": [[2, 5], [3, 6]]},
        "branch": "left-or-right",
        "when": {"event": "joined"},
        "react": True,
    }
    alternative = dict(cmd, when={"event": "damage"})
    jobs, _, _ = loop.issue({"steps": [cmd, alternative]}, rt.latest)
    assert len(jobs) == 4
    assert [x.request.get("branch") for x in jobs] == ["left-or-right", None, "left-or-right", None]
    assert jobs[1].request["after"] == jobs[0].key and jobs[3].request["after"] == jobs[2].key
    rt.emit("damage")
    assert rt.execute_one()
    assert jobs[2].receipt["status"] == "submitted"
    assert not rt.execute_one()
    assert jobs[0].receipt["status"] == jobs[1].receipt["status"] == "not-sent"


@pytest.mark.parametrize("new_batch", [True, False])
def test_opaque_orders_supersede_old_branches(desk, new_batch):
    rt = desk.rt
    rt.driver.dispatch_plan = dispatch_plan
    single = {"method": "act", "params": {"action": "stop", "unit": "one"}}
    group = {"method": "batch", "params": {"orders": [{"action": "move", "unit": "one", "cell": [2, 3]}]}}
    old, new = (single, group) if new_batch else (group, single)
    pending = rt.enqueue("1.1", dict(old, react=True, when={"event": "change"}), rt.latest)
    rt.enqueue("2.1", new, rt.latest)
    assert rt.execute_one()
    rt.emit("change")
    assert not rt.execute_one()
    assert pending.receipt["status"] == "not-sent" and "newer" in pending.receipt["reason"]


def test_commit_handoff_is_information_only():
    delivered = []
    line = '{"commit":7,"steps":[{"method":"roll"}]}\n'
    turn = Turn(
        7, lambda text: parse_choice(text, play=True), lambda *args: delivered.append(args), control_only=True
    )
    turn.feed("item", line)
    choice = turn.finish(line + '{"note":"changed","notify":["right"]}')
    assert choice["notify"] == ["right"] and len(delivered) == 1


def test_invalid_deferred_step_does_not_commit_first_or_cancel_existing(desk):
    rt, loop = desk.rt, desk.loop
    loop.begin_cycle(rt.latest)
    waiting = rt.enqueue("1.7", {"method": "roll", "when": {"event": "change"}}, rt.latest)
    with pytest.raises(ValueError):
        loop.issue(
            {
                "steps": [{"method": "roll"}, {"method": "roll", "branch": "b", "when": {"event": "change"}}],
                "cancel": ["1.7"],
            },
            rt.latest,
        )
    assert list(rt.pending) == [waiting] and not waiting.withdrawn
    with pytest.raises(ValueError):
        loop.issue({"steps": [{"method": "roll"}], "wait": {"reviewMs": -1}, "cancel": ["1.7"]}, rt.latest)
    assert list(rt.pending) == [waiting] and not waiting.withdrawn


def test_subscribed_event_repeats_and_reentry_are_not_lost(desk):
    rt, loop = desk.rt, desk.loop
    rt.emit("damage", ids=["d"])
    loop.watch.mark(rt.latest, 1)
    e = rt.emit("damage", ids=["d"])
    loop.watch.sleep({"stopOn": ["damage"], "durationMs": 0}, 1, [])
    assert loop.watch.wake["event"] == e["index"]
    edges = game_attention.Edges()
    event = {"kind": "contact", "ids": ["h"], "at": 7}
    assert edges.new(event) and not edges.new(event)
    edges.new(dict(event, kind="left-view"))
    assert edges.new(event)


def test_unknown_camera_receipt_is_not_downgraded():
    game = Ra2.__new__(Ra2)
    game.actions = {"repair"}
    calls = []

    def focus(session, method, *args):
        calls.append(method)
        return {"status": "unknown", "commandId": "cmd"}

    game._write = focus
    game.check = NS(read=lambda _: world(2, False).world)
    req = {"method": "act", "params": {"action": "repair", "unit": "a"}, "locate": True}
    reply = game.execute_until(req, world(1, False), world(2, False), lambda: 2000)
    assert reply["status"] == "unknown" and reply["commandId"] == "cmd"
    assert reply["operation"]["status"] == "not-sent" and calls == ["look"]


def test_partial_submission_fences_older_conditional(desk):
    rt = desk.rt
    rt.driver.dispatch_plan = dispatch_plan
    rt.driver.execute = lambda *_: {"status": "partial", "settled": [{"id": "cmd", "state": "submitted"}]}
    item = {"method": "act", "params": {"unit": "m", "action": "stop"}}
    old = rt.enqueue("2.1", dict(item, react=True, when={"event": "change"}), rt.latest)
    rt.enqueue("3.1", {"method": "batch", "params": {"orders": [item["params"]]}}, rt.latest)
    assert rt.execute_one()
    rt.emit("change")
    assert not rt.execute_one() and old.receipt["status"] == "not-sent"


def test_branch_evaluates_current_state_when_writer_becomes_free(desk):
    rt = desk.rt
    for i, event in enumerate(("damage", "contact"), 1):
        rt.enqueue(f"8.{i}", {"method": "roll", "branch": "b", "react": True, "when": {"event": event}}, rt.latest)
    rt.emit("contact", tick=1)
    rt.publish(frame(2))
    rt.emit("damage", tick=2)
    rt.publish(frame(3))
    assert rt.execute_one()
    assert not rt.execute_one()
    assert rt.by_id["8.1"].receipt["status"] == "submitted"
    assert rt.by_id["8.2"].receipt["status"] == "not-sent"

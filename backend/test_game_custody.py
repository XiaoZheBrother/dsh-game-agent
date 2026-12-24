"""A longer mandate changes neither its membership nor who can send commands."""
import json

import pytest
from test_game_delegation import lab as lab  # noqa: PLC0414
from test_game_delegation import news, permit
from test_game_mandate import battle, cast, grant, hostile
from test_game_mission import mission, outcome


def standing(*members, **fields):
    item = grant(members or ("u",), **fields)
    del item["durationMs"], item["uses"]
    return dict(item, lifetime="session")


def test_explicit_standing_grant_outlives_old_lease_and_never_polls(lab):
    lab.submit(tasks=[standing()])
    for n in range(10):
        lab.clock[0] += 150
        scene = battle(2 + n, hostile(str(n)))
        object.__setattr__(scene, "clock", lab.clock[0])
        lab.rt.publish(scene)
        cast(lab)
    state = lab.local.view()["active"][0]
    assert state["leftMs"] is None and state["leftUses"] is None and state["issued"] == 10
    json.dumps(lab.local.view(), allow_nan=False)
    lab.rt.publish(battle(12, hostile("9")))
    assert len(lab.writes) == 10 and not lab.local.pending
    lab.submit(revoke=["edge"])
    assert not lab.local.active


def test_standing_caps_and_shutdown(lab):
    lab.submit(tasks=[dict(standing(), uses=1)])
    lab.rt.publish(battle(2, hostile()))
    cast(lab)
    assert not lab.local.active
    lab.submit(tasks=[standing()])
    lab.rt.publish(battle(3, hostile("n")))
    lab.local.close()
    cast(lab)
    assert len(lab.writes) == 1 and not lab.local.active


@pytest.mark.parametrize("bad", [
    {"lifetime": True}, {"lifetime": "persistent"}, {"lifetime": None},
    {"durationMs": 100}, {"uses": 0}, {"when": {"event": "damage"}},
    {"when": {"event": "opportunity", "reconsiderOn": ["typo"]}},
    {"when": {"event": "opportunity", "reconsiderOn": ["contact"]}},
])
def test_no_implicit_standing_grants(lab, bad):
    with pytest.raises(ValueError):
        lab.submit(tasks=[{**standing(), **bad}])
    assert not lab.local.active


def limited_task(mode, **kwargs):
    raw = mission() if mode == "scope" else permit(intent="原始意图")
    if mode == "do":
        raw["do"] = raw.pop("options")[0]
    del raw["durationMs"]
    return dict(raw, lifetime="session", **kwargs)


@pytest.mark.parametrize("mode", ["do", "options", "scope"])
def test_bounded_session_responses_survive_idle_time_and_do_not_poll_or_reset(lab, mode):
    lab.submit(tasks=[limited_task(mode, uses=2)])
    for n, hp in enumerate((90, 88, 88, 84, 83), start=2):
        lab.clock[0] += 180
        lab.rt.publish(news(n, hp=hp, clock=lab.clock[0]))
        if lab.local.pending:
            assert mode != "do"
            cast(lab)
        else:
            lab.rt.execute_one()
        assert len(lab.writes) == {2: 0, 3: 1, 4: 1, 5: 2, 6: 2}[n]
        if n == 4:
            active = lab.local.view()["active"][0]
            assert active["leftMs"] is None and active["leftUses"] == 1
            json.dumps(active, allow_nan=False)
    assert not lab.local.active and len(outcome(lab, "exhausted")) == 1


@pytest.mark.parametrize("mode", ["do", "options", "scope"])
def test_session_response_requires_finite_uses_and_cannot_change_plain_delegate(lab, mode):
    raw = limited_task(mode)
    for patch in ({"uses": None}, {"uses": True}, {"durationMs": 9}, {"lifetime": "hour"}):
        with pytest.raises(ValueError):
            lab.submit(tasks=[{**raw, **patch}])
    del raw["uses"]
    with pytest.raises(ValueError):
        lab.submit(tasks=[raw])
    with pytest.raises(ValueError):
        lab.submit(delegate=[limited_task("options")])
    assert not lab.local.active


@pytest.mark.parametrize("reason", ["revoke", "until", "lost-control", "end"])
@pytest.mark.parametrize("mode", ["scope", "options"])
def test_cancel_bounded_session_response_during_local_choice(lab, reason, mode):
    raw = limited_task(mode, uses=3, until={"event": "contact"})
    lab.submit(tasks=[raw])
    lab.rt.publish(news(2, hp=84))
    assert lab.local.pending
    if reason == "revoke":
        lab.submit(revoke=[raw["id"]])
    elif reason == "until":
        lab.rt.publish(news(3, hp=80, extra=[hostile()]))
    elif reason == "lost-control":
        lab.rt.publish(news(3, hp=80, owner=2))
        lab.rt.publish(news(4, hp=70))
    else:
        lab.local.close()
    cast(lab)
    assert not lab.writes and not lab.local.active


@pytest.mark.parametrize("mode", ["scope", "options"])
def test_bounded_response_returns_one_decision_only(lab, mode):
    lab.submit(tasks=[limited_task(mode, uses=1)])
    lab.rt.publish(news(2, hp=88))
    cast(lab, "Y")
    assert not lab.writes and lab.local.view()["active"][0]["leftUses"] == 1
    lab.rt.publish(news(3, hp=81))
    cast(lab)
    assert len(lab.writes) == 1 and not lab.local.active


def test_fresh_order_cancels_queued_session_action_until_a_new_event(lab):
    lab.submit(tasks=[limited_task("do", uses=2)])
    lab.rt.publish(news(2, hp=88))
    assert lab.rt.pending
    lab.submit(steps=[dict(method="order-group", params=permit()["options"][1])])
    while lab.rt.execute_one():
        pass
    lab.rt.publish(news(3, hp=88))
    assert not lab.rt.execute_one()
    assert [p["action"] for _, _, p in lab.writes] == ["move"]
    lab.rt.publish(news(4, hp=82))
    assert lab.rt.execute_one()
    assert [p["action"] for _, _, p in lab.writes] == ["move", "guard"]


def test_refresh_only_on_explicit_events_of_this_team(lab):
    lab.rt.publish(battle(2))
    spec = standing("u")
    spec["when"]["reconsiderOn"] = ["damage"]
    lab.submit(tasks=[spec])
    lab.rt.publish(battle(3, hostile()))
    cast(lab, "X")
    later = battle(4, hostile())
    for key in ("entities", "owned"):
        later.world[key][1]["health"] = 75
    lab.rt.publish(later)
    assert not lab.local.pending
    lab.rt.publish(battle(5, hostile(), first=72))
    cast(lab, "X")
    import ra2_delegation
    from game_local_ballot import authorization

    packet = outcome(lab, "pass")[-1]["packet"]
    event = {"kind": "damage", "members": ["u"], "tick": 5}
    assert packet["event"]["trigger"] == event
    assert authorization(packet, ra2_delegation.present).scene["现场"]["托管重判事件"] == event
    lab.rt.publish(battle(6, hostile(), first=72))
    assert not lab.local.pending and not lab.writes


def test_handoff_losing_damage_event_does_not_consume_a_new_contact():
    from game_mandate import Monitor

    state = Monitor(True, reconsider=frozenset({"damage"}))
    state.advance({"a": ("u",)}, battle(23), False)
    state.advance({"a": ("u",), "b": ("v",)}, battle(24), True, [{"kind": "damage", "ids": ["u"]}])
    state.detach(["u"])
    assert state.advance({"b": ("v",)}, battle(25), False) == {"kind": "opportunity", "ids": ["b"], "tick": 25}


def test_filter_gap_is_observable_but_not_permission(lab):
    lab.submit(tasks=[standing(targetKinds=["vehicle"], targetTypes=["Z"])])
    lab.rt.publish(battle(2, dict(hostile(), type="other")))
    assert not lab.local.pending and not lab.writes
    view = lab.local.view()["active"][0]
    assert view["filterGap"] == {"other": "vehicle"}
    lab.rt.publish(battle(3, hostile()))
    lab.driver.check.read = lambda *_: battle(4, dict(hostile(), kind="building")).world
    cast(lab)
    assert not lab.writes


def test_each_covered_contact_can_belong_to_a_different_team(lab):
    lab.rt.publish(battle(2))
    lab.submit(tasks=[
        standing("u", targetTypes=["Z"]),
        dict(standing("v", targetTypes=["B"]), id="other"),
    ])
    lab.rt.publish(battle(3, hostile(), dict(hostile("x"), type="B")))
    event = {"kind": "contact", "ids": ["e", "x"], "tick": 3}
    assert lab.local.covers("front", event)
    assert not lab.local.covers("front", dict(event, ids=["e", "x", "outside"]))
    assert not lab.local.covers("intel", event)
    lab.submit(revoke=["edge"])
    assert not lab.local.covers("front", event)


@pytest.mark.parametrize("preflight_only", [False, True])
def test_separation_then_rejoin_cannot_inherit_a_late_mandate(lab, preflight_only):
    from types import SimpleNamespace

    from test_game_delegation import news

    snap, cursor = lab.rt.snapshot()
    lab.actor.begin_cycle(snap)
    old_step = lab.actor.step
    lost = news(2, owner=9)
    if preflight_only:
        lab.local.preflight(SimpleNamespace(clearance=None), snap, lost)
    else:
        lab.rt.publish(lost)
    lab.rt.publish(news(3))
    with pytest.raises(ValueError, match="interrupted"):
        lab.local.update(lab.actor.role, {"tasks": [standing()]}, snap, old_step, cursor)
    assert not lab.local.active
    lab.submit(tasks=[standing()])
    assert "edge" in lab.local.active


def test_preflight_only_narrows_coverage_and_never_offers(lab):
    from types import SimpleNamespace

    from test_game_delegation import news

    lab.rt.publish(battle(2))
    lab.submit(tasks=[standing("u", "v")])
    lab.rt.publish(battle(3, hostile()))
    pending = lab.local.pending[0]
    lab.local.preflight(SimpleNamespace(clearance=None), lab.rt.latest, news(4, extra=[hostile("other")]))
    assert not lab.local.covers("front", {"kind":"contact", "ids":["e"], "tick":3})
    assert lab.local.view()["active"][0]["eligibleNow"] == {}
    assert lab.local.pending[0] is pending and len(lab.local.pending) == 1
    cast(lab)
    assert not lab.writes


def test_direct_preflight_also_protects_first_grant_in_flight(lab):
    start = battle(2)
    lab.rt.publish(start)
    lab.submit(method="order-group", params={"action": "guard", "units": ["v"]})
    step, cursor = lab.actor.step, lab.actor.observed_cursor
    only_v = battle(3).world
    for name in ("entities", "owned"):
        only_v[name] = [unit for unit in only_v[name] if unit["id"] == "v"]
    lab.driver.check.read = lambda *_: only_v
    assert lab.rt.execute_one() and lab.writes
    lab.rt.publish(battle(4))
    with pytest.raises(ValueError, match="interrupted"):
        lab.local.update(lab.actor.role, {"tasks": [standing()]}, start, step, cursor)
    assert not lab.local.active


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("change", [{"perspective": "spectator"}, {"player": 8}, {"perspective": None}, {}])
def test_neither_writer_read_can_change_the_scope_of_vision(lab, index, change):
    lab.submit(tasks=[standing()])
    start = battle(2, hostile())
    start.world["perspective"] = "viewport"
    lab.rt.publish(start)
    reads = [dict(start.world, frame=t) for t in (3, 4)]
    reads[index].update(change)
    lab.driver.check.read = lambda *_: reads.pop(0)
    cast(lab)
    assert bool(lab.writes) == (not change)


def test_unrelated_focus_cannot_hide_a_roster_break(lab):
    factory = {"id": "base", "kind": "building", "owner": 1, "type": "NAHAND", "cell": {"x": 32, "y": 40}}
    first = battle(2)
    first.world["owned"].append(factory)
    lab.rt.publish(first)
    lab.submit(tasks=[standing()])
    lab.submit(role="base", method="set-primary", params={"building": "base"})
    after = battle(3).world
    for name in ("owned", "entities"):
        after[name] = [factory]
    reads = [first.world, after]
    lab.driver.check.read = lambda *_: reads.pop(0)
    lab.driver._write = lambda *_, **kw: {"status": "confirmed", "frame": 3}
    assert lab.rt.execute_one()
    assert not reads
    lab.rt.publish(battle(4, hostile()))
    assert not lab.local.active and not lab.local.pending

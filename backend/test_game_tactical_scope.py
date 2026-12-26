"""Local decisions reuse real roles, independent observations and the single writer."""
from copy import deepcopy
import pytest
from test_game_custody import standing
from test_game_delegation import lab as lab, news
from test_game_mandate import cast, battle, hostile
from test_game_mission import outcome, position


def task(*units, verbs=("move","attack"), **fields):
    g = standing(*units)
    g["when"]["reconsiderOn"] = ["damage"]
    g["scope"].update(actions=list(verbs), **fields)
    return g


@pytest.mark.parametrize("source", ["sampler", "writer", "late-writer"])
@pytest.mark.parametrize("opens_at", [4, 5])
def test_arrival_gate_applies_on_first_sighting_even_without_phases(lab, source, opens_at):
    from types import SimpleNamespace
    from test_game_formation import scene, unit

    u, w = unit("u", 2, model="T"), unit("w", 3)
    lab.rt.publish(scene(2, u))
    spec = task(includeNew=dict(types=["Unit"], center={"x": 2, "y": 3}, radius=2, limit=1))
    spec["when"]["test"] = {"path": ["frame"], "gte": opens_at}
    lab.submit(tasks=[spec])
    first = scene(4, u, w)

    def observe_native():
        with lab.rt.cv:
            lab.local.preflight(SimpleNamespace(clearance=None), lab.rt.latest, first)

    if source == "sampler":
        lab.rt.publish(first)
    elif source == "writer":
        observe_native()
        assert lab.local.view()["active"][0]["scope"]["units"] == ["u"]
    lab.rt.publish(scene(5, u, w, targets=(hostile(),)))
    if source == "late-writer":
        observe_native()
    allowed = ["u", "w"] if opens_at == 4 else ["u"]
    assert lab.local.view()["active"][0]["scope"]["units"] == allowed
    while lab.local.pending:
        cast(lab)
    if source != "late-writer":
        assert lab.writes and lab.writes[0][2]["units"] == allowed
    assert all(set(entry[2]["units"]) <= set(allowed) for entry in lab.writes)


def test_unseen_attacker_never_grants_attack_but_can_reconsider_movement(lab):
    lab.submit(tasks=[task(targetTypes=["OTHER"])])
    lab.rt.publish(news(2, extra=[hostile()]))
    assert not lab.local.pending
    lab.rt.publish(news(3, hp=63, extra=[hostile()]))
    q, = lab.local.pending
    assert q.event["trigger"] == dict(kind="damage", members=["u"], tick=3)
    assert q.event["ids"] == []
    assert {cmd["params"]["action"] for _,cmd,_ in q.commands.values()} == {"move"}
    cast(lab)
    assert lab.writes[0][2]["action"] == "move"
    lab.rt.publish(news(4, hp=63))
    assert not lab.local.pending


def test_no_implicit_move_no_poll_and_revoke_pending_response(lab):
    lab.submit(tasks=[task(verbs=["attack"])])
    lab.rt.publish(news(2, hp=75))
    assert not lab.local.pending
    lab.submit(tasks=[task(verbs=["move"])])
    lab.rt.publish(news(3, hp=75))
    assert not lab.local.pending
    lab.rt.publish(news(4, hp=72))
    assert lab.local.pending
    lab.submit(revoke=["edge"])
    cast(lab)
    assert not lab.writes and not lab.local.active


def test_trigger_is_not_permission_to_steer_the_whole_formation(lab):
    lab.rt.publish(battle(2))
    lab.submit(tasks=[task("u", "v", eventMembers="affected")])
    lab.rt.publish(battle(3, hostile(), first=61))
    q, = lab.local.pending
    assert all(cmd["params"]["units"] == ["u"] for _,cmd,_ in q.commands.values())
    lab.rt.publish(battle(4, hostile(), visible=False, first=61))
    cast(lab)
    assert not lab.writes


def test_area_rejects_mobile_targets_and_native_motion_outside(lab):
    region=dict(center=dict(x=1,y=2), radius=3)
    lab.submit(tasks=[task(area=region)])
    lab.rt.publish(news(2,extra=[hostile(x=6)]))
    assert not lab.local.pending
    lab.rt.publish(news(3, hp=44, extra=[hostile(x=6)]))
    q, = lab.local.pending
    assert q.commands
    for _,cmd,_ in q.commands.values():
        assert "target" not in cmd["params"]
        pos=cmd["params"]["cell"]
        assert max(abs(pos["x"]-1),abs(pos["y"]-2))<=3
    lab.driver.check.read=lambda *_:position(5,tick=4).world
    cast(lab)
    assert not lab.writes


def test_reinforcement_only_by_explicit_selector_can_make_later_choices(lab):
    selector=dict(types=["T"],center=dict(x=1,y=2),radius=10,limit=1)
    lab.submit(tasks=[task(includeNew=selector)])
    def scene(f, hp):
        x=news(f)
        row=dict(deepcopy(x.world["owned"][0]), id="new", health=hp)
        for k in ("owned","entities"):
            x.world[k].append(deepcopy(row))
        return x
    lab.rt.publish(scene(2,90))
    assert outcome(lab,"intake-bound")[-1]["members"]==["new"]
    lab.rt.publish(scene(3,72))
    cast(lab,"X")
    lab.rt.publish(scene(4,61))
    cast(lab)
    assert "new" in lab.writes[-1][2]["units"]
    assert not outcome(lab,"intake-released")
    lab.rt.publish(news(5))
    lab.rt.publish(scene(6,90))
    assert lab.local.view()["active"][0]["scope"]["units"]==["u"]


@pytest.mark.parametrize("f", [dict(area=dict(center=dict(x=0,y=0),radius=-1)),
                                dict(eventMembers="allies"),dict(includeNew={"types":["T"]})])
def test_invalid_fields_do_not_arm(lab,f):
    with pytest.raises(ValueError):
        lab.submit(tasks=[task(**f)])
    assert not lab.local.active


def test_actor_order_dismisses_an_older_deferred_hit_but_not_future_hits(lab):
    lab.submit(tasks=[task(verbs=["move"])])
    lab.rt.publish(news(2,hp=85))
    lab.rt.publish(news(3,hp=80))
    lab.rt.enqueue("99.1", {"method":"order-group","params":{"action":"guard","units":["u"]}},lab.rt.latest)
    assert lab.rt.execute_one()
    cast(lab,"X")
    lab.rt.publish(news(4,hp=80))
    assert not lab.local.pending and lab.writes[-1][2]["action"] == "guard"
    lab.rt.publish(news(5,hp=79))
    assert lab.local.pending[0].event["trigger"]["tick"] == 5


def test_latched_member_signals_have_independent_deadlines_and_preserve_other_contact():
    from game_mandate import Monitor
    from dataclasses import replace
    m = Monitor(True, reconsider=frozenset(["joined","damage"]))
    opponents = {"e":("v",)}
    def next_event(f, now, busy=False, events=()):
        return m.advance(opponents,replace(battle(f),clock=now),busy,events,
                         independent={"u","w","v"},lifetime=4,affected_only=True)
    assert not next_event(2,10,True,[dict(kind="damage",ids=["u"]),dict(kind="joined",ids=["w"])])
    assert next_event(3,11)["trigger"]["members"] == ["u"]
    assert next_event(4,12)["trigger"]["members"] == ["w"]
    assert next_event(5,13) == dict(kind="opportunity",ids=["e"],tick=5)
    assert not next_event(6,14,True,[dict(kind="damage",ids=["u"])])
    assert not next_event(7,15,True,[dict(kind="damage",ids=["v"])])
    assert next_event(8,18)["trigger"]["members"] == ["v"]
    assert not next_event(9,19)


def test_formation_wide_vote_already_includes_the_other_members_opportunity():
    from game_mandate import Monitor
    m = Monitor(True,reconsider=frozenset(["damage"]))
    opponents = {"e":("v",)}
    first = m.advance(opponents,battle(2),False,[dict(kind="damage",ids=["u"])],independent={"u"})
    assert first["ids"] == ["e"] and first["trigger"]["members"] == ["u"]
    assert not m.advance(opponents,battle(3),False,independent={"u"})


@pytest.mark.parametrize("contact", [True,False])
def test_rejected_preset_cannot_resurrect_a_vote_overridden_by_the_player(lab,contact):
    from test_game_handoff import preset
    late=dict(preset(),when={"test":{"path":["frame"],"gte":3}})
    lab.submit(tasks=[task() if contact else task(verbs=["move"]),late])
    def hit(n):
        return news(n,hp=83,extra=[hostile()] if contact else [])
    lab.rt.publish(hit(2))
    assert len(lab.local.pending)==1
    lab.rt.enqueue("99.1",{"method":"order-group","params":{"action":"guard","units":["u"]}},lab.rt.latest)
    assert lab.rt.execute_one()
    lab.driver._write=lambda *a,**k: {"status":"not-sent"}
    lab.rt.publish(hit(3))
    assert lab.rt.execute_one()
    cast(lab,"X")
    lab.rt.publish(hit(4))
    assert not lab.local.pending and len(lab.writes)==1


def test_new_command_also_dismisses_contact_that_was_waiting_behind_a_vote(lab):
    lab.submit(tasks=[task()])
    lab.rt.publish(news(2,hp=83))
    lab.rt.publish(news(3,hp=83,extra=[hostile()]))
    lab.rt.enqueue("99.1",{"method":"order-group","params":{"action":"guard","units":["u"]}},lab.rt.latest)
    assert lab.rt.execute_one()
    cast(lab,"X")
    lab.rt.publish(news(4,hp=83,extra=[hostile()]))
    assert not lab.local.pending and len(lab.writes)==1
    lab.rt.publish(news(5,hp=80,extra=[hostile()]))
    assert len(lab.local.pending)==1


@pytest.mark.parametrize("same_tick", [True,False])
def test_no_inherited_grant_when_last_controller_lost(lab,same_tick):
    selector=dict(types=["T"],center=dict(x=1,y=2),radius=10,limit=1)
    lab.submit(tasks=[task(includeNew=selector)])
    if not same_tick:
        lab.rt.publish(news(2,owner=2))
    scene=news(3)
    for key in ("owned","entities"):
        scene.world[key][0]["id"]="new"
    lab.rt.publish(scene)
    assert not lab.local.active and not outcome(lab,"intake-bound")


@pytest.mark.parametrize("layout", ["first","last","later"])
def test_unsubmitted_conditional_does_not_take_over_intake_members(lab,layout):
    from test_game_handoff import preset
    selector=dict(types=["T"],center=dict(x=1,y=2),radius=10,limit=1)
    p=task(includeNew=selector,verbs=["move"])
    lab.submit(tasks={"first":[preset(),p],"last":[p,preset()],"later":[p]}[layout])
    if layout == "later":
        lab.submit(tasks=[preset()])
    assert lab.local.active["edge"].bindings[0][0]["units"] == ["u"]
    lab.driver._write=lambda *a,**k: {"status":"not-sent"}
    lab.rt.publish(news(2,hp=70))
    assert lab.rt.execute_one()
    while lab.local.pending:
        cast(lab,"X")
    lab.rt.publish(news(3,hp=70))
    assert len(lab.local.pending)==1 and lab.local.pending[0].event["trigger"]["tick"] == 2
    assert not outcome(lab,"handoff")

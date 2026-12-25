"""Owner-authored task branches. Tests use public samples and a recording writer only."""

from types import SimpleNamespace

import pytest

from test_game_delegation import lab as lab
from test_game_mandate import battle, cast, grant, hostile
from test_game_mission import outcome
from test_game_formation import scene, unit


def program():
    return dict(
        grant(),
        phases=[
            dict(name="watch", actions=["guard"], test={"count": "seen", "eq": 0}, intent="one"),
            dict(name="check", actions=["attack"], test={"count": "seen", "gt": 0}, intent="two"),
        ],
        scope=dict(units=["u"], mode="available", actions=["guard", "attack"], radius=7),
    )


def test_one_decision_per_branch_entry_can_continue_without_contact(lab):
    t = lab
    t.submit(tasks=[program()])
    for start, rows, action, intent in [(2, [], "guard", "one"), (6, [hostile()], "attack", "two"),
                                        (10, [], "guard", "one")]:
        t.rt.publish(battle(start, *rows))
        assert len(t.local.pending) == 1
        q = t.local.pending[0]
        assert q.scope["actions"] == [action]
        assert [item[1]["params"]["action"] for item in q.commands.values()] == [action]
        cast(t)
        assert t.writes[-1][2]["action"] == action
        assert outcome(t, "selected")[-1]["packet"]["intent"].endswith(intent)
        assert t.local.view()["active"][0]["activePhase"] == q.event["phase"]
        for tick in range(start+1, start+4):
            t.rt.publish(battle(tick, *rows))
        assert not t.local.pending
    assert len(t.writes) == 3
    assert t.local.active["edge"].remaining == 5
    assert set(t.local.active["edge"].spec["scope"]["actions"]) == {"attack", "guard"}


@pytest.mark.parametrize("invalid", ["missing", "overlap", "gap", "empty"])
def test_uncertainty_never_grants_or_hides_a_contact(lab, invalid):
    spec = program()
    if invalid == "missing":
        spec["phases"][0]["test"] = {"path": ["mine","absent","health"], "lt": 8}
    if invalid == "overlap":
        spec["phases"][0]["test"] = {"count":"seen", "gt": 0}
    if invalid == "gap":
        spec["phases"].pop()
    if invalid == "empty":
        spec["phases"][1]["actions"] = []
    lab.submit(tasks=[spec])
    lab.rt.publish(battle(2, hostile()))
    assert not lab.local.pending and not lab.writes
    assert not lab.local.covers("front", {"kind":"contact", "ids":["e"], "tick":2})


@pytest.mark.parametrize("bad", ["direct", "no-scope", "event", "unknown", "extra", "duplicate", "empty", "malformed"])
def test_invalid_task_never_changes_old_rights(lab, bad):
    spec = program()
    lab.submit(tasks=[spec])
    old = lab.local.active["edge"]
    spec = program()
    if bad == "direct":
        spec["do"] = {"action":"guard","units":["u"]}
    if bad == "no-scope":
        spec.pop("scope")
        spec["options"] = [{"action":"guard","units":["u"]}]
    if bad == "event":
        spec["when"] = {"event":"contact"}
    if bad == "unknown":
        spec["phases"][0]["actions"].append("move")
    if bad == "extra":
        spec["phases"][1]["units"] = ["v"]
    if bad == "duplicate":
        spec["phases"][1]["name"] = "watch"
    if bad == "empty":
        spec["phases"] = []
    if bad == "malformed":
        spec["phases"][1]["test"] = {}
    with pytest.raises(ValueError):
        lab.submit(tasks=[spec])
    assert lab.local.active["edge"] is old


@pytest.mark.parametrize("when", ["before-vote", "writer", "after-vote", "revoked"])
def test_fresh_branch_required_even_when_the_same_command_is_legal_again(lab, when):
    t = lab
    spec = program()
    spec["phases"][1]["actions"] = ["guard"]
    t.submit(tasks=[spec])
    t.rt.publish(battle(2))
    q = t.local.pending.popleft()
    t.local.choose = lambda packet: "A"
    if when == "before-vote":
        t.rt.publish(battle(3, hostile()))
        t.rt.publish(battle(4))
    t.local.resolve(q)
    if when == "after-vote":
        t.rt.publish(battle(3, hostile()))
        t.rt.publish(battle(4))
    if when == "writer":
        t.driver.check.read = lambda *_: battle(3, hostile()).world
    if when == "revoked":
        t.submit(revoke=["edge"])
    t.rt.execute_one()
    assert not t.writes
    if when == "revoked":
        assert not t.local.active
    else:
        t.rt.publish(battle(5))
        assert len(t.local.pending) == 1 and t.local.pending[0] is not q


def test_movement_only_phase_cannot_bypass_parent_area_or_consult(lab):
    spec = dict(program(), autonomy={"actions":[]}, scope=dict(
        units=["u"], actions=["move"], radius=8, area=dict(center={"x":1,"y":2},radius=3),
        destinations=[{"x":2,"y":3},{"x":6,"y":5}]))
    spec["phases"] = [dict(name="a", actions=["move"],test={"count":"seen","eq":0})]
    lab.submit(tasks=[spec])
    lab.rt.publish(battle(2))
    q = lab.local.pending[0]
    assert [v[1]["params"]["cell"] for v in q.commands.values()] == [{"x":2,"y":3}]
    cast(lab)
    assert outcome(lab, "consult") and not lab.writes
    lab.rt.publish(battle(3))
    assert not lab.local.pending
    lab.rt.publish(battle(4, hostile()))
    lab.rt.publish(battle(5))
    cast(lab, "Y")
    assert not lab.local.active and not lab.writes


def test_sampling_vetoes_active_writer_before_journal_io(lab):
    spec = program()
    spec["phases"][1]["actions"] = ["guard"]
    lab.submit(tasks=[spec])
    lab.rt.publish(battle(2))
    lab.local.choose = lambda packet: "A"
    lab.local.resolve(lab.local.pending.popleft())
    job = lab.rt.select()[0]
    calls = []
    lab.driver.withdraw_current = lambda: calls.append("withdraw")
    lab.local.board.log = lambda *args: calls.append("journal")
    lab.rt.publish(battle(3, hostile()))
    assert calls[0] == "withdraw" and job.withdrawn and not lab.writes


def test_late_writer_observing_a_phase_gap_vetoes_prior_ballot_even_after_reentry(lab):
    spec = program()
    spec["phases"][1]["actions"] = ["guard"]
    lab.submit(tasks=[spec])
    lab.rt.publish(battle(2))
    q = lab.local.pending.popleft()
    lab.rt.publish(battle(4))
    with lab.rt.cv:
        lab.local.preflight(SimpleNamespace(clearance=None), q.sample, battle(3, hostile()))
    assert lab.local.active["edge"].phase["name"] == "watch"
    assert q.invalid == set(q.commands)
    lab.local.choose = lambda packet: "A"
    lab.local.resolve(q)
    assert not lab.rt.pending and not lab.writes
    lab.rt.publish(battle(5))
    assert len(lab.local.pending) == 1 and lab.local.pending[0] is not q


@pytest.mark.parametrize("open_now", [True, False])
def test_first_sighting_intake_uses_current_not_prior_branch(lab, open_now):
    u, w = unit("u", 2, model="T"), unit("w", 3)
    lab.rt.publish(scene(2, u))
    spec = program()
    spec["scope"]["includeNew"] = dict(types=["Unit"], center={"x":2,"y":3}, radius=2, limit=1)
    spec["phases"] = spec["phases"][:1]
    lab.submit(tasks=[spec])
    if not open_now:
        lab.rt.publish(scene(3, u))
        cast(lab,"X")
    lab.rt.publish(scene(4, u, w, targets=() if open_now else (hostile(),)))
    lab.rt.publish(scene(5, u, w))
    members = lab.local.view()["active"][0]["scope"]["units"]
    assert ("w" in members) == open_now


@pytest.mark.parametrize("closed_first", [True, False])
def test_writer_observations_only_veto_first_sightings(lab, closed_first):
    u, w = unit("u", 2, model="T"), unit("w", 3)
    lab.rt.publish(scene(2, u))
    spec = program()
    spec["scope"]["includeNew"] = dict(types=["Unit"], center={"x":2,"y":3}, radius=2, limit=1)
    spec["phases"] = spec["phases"][:1]
    lab.submit(tasks=[spec])
    lab.rt.publish(scene(3, u))
    cast(lab, "X")
    native = scene(5, u, w, targets=(hostile(),) if closed_first else ())
    with lab.rt.cv:
        lab.local.preflight(SimpleNamespace(clearance=None), lab.rt.latest, native)
        assert "w" not in lab.local.view()["active"][0]["scope"]["units"]
    if not closed_first:
        lab.rt.publish(scene(4, u, w))
    lab.rt.publish(scene(6, u, w))
    assert ("w" in lab.local.view()["active"][0]["scope"]["units"]) != closed_first

"""Receipt-based handoff between one owner's preset actions and continuous scopes."""

from copy import deepcopy

import pytest
from test_game_delegation import lab as lab  # noqa: PLC0414 - pytest fixture
from test_game_mandate import battle, cast, grant, hostile
from test_game_mission import outcome


def preset():
    return {
        "id": "prior",
        "intent": "执行先前约定",
        "durationMs": 13000,
        "uses": 1,
        "when": {"test": {"path": ["mine", "u", "health"], "lt": 80}},
        "do": {"action": "move", "units": ["u"], "cell": {"x": 6, "y": 6}},
    }


def setup(t, mode="available", policy=None, same_frame=False):
    t.rt.publish(battle(2))
    permit = grant(("u", "v"), mode)
    if policy is not None:
        permit["when"]["afterDirect"] = policy
    t.submit(tasks=[permit, preset()])
    t.rt.publish(battle(3, *([hostile()] if same_frame else []), first=75))
    assert t.rt.execute_one()
    return permit


def test_preset_yields_only_covered_members_until_fresh_grant(lab):
    t = lab
    permit = setup(t)
    assert t.writes[-1][2] == preset()["do"]
    t.rt.publish(battle(4, hostile(), first=75))
    cast(t)
    assert t.writes[-1][2]["units"] == ["v"]
    row = outcome(t, "handoff")[0]
    assert row["removed"] == ["u"] and row["by"] == [outcome(t, "receipt")[0]["key"]]
    assert t.local.view()["active"][0]["scope"]["units"] == ["v"]
    t.rt.publish(battle(5, hostile("new"), first=95))
    cast(t)
    assert t.writes[-1][2]["units"] == ["v"]
    t.submit(tasks=[deepcopy(permit)])
    t.rt.publish(battle(6, hostile("new")))
    cast(t)
    assert t.writes[-1][2]["units"] == ["u", "v"]


def test_whole_group_is_not_split_by_preset(lab):
    t = lab
    setup(t, "group")
    t.rt.publish(battle(4, hostile()))
    assert not t.local.active and not t.local.pending
    assert any(e["kind"] == "local-return" for e in t.rt.events)


def test_owner_can_explicitly_allow_continuation_and_see_intent(lab):
    t = lab
    setup(t, policy="continue")
    t.rt.publish(battle(4, hostile(), first=75))
    cast(t)
    assert t.writes[-1][2]["units"] == ["u", "v"]
    prior = outcome(t, "selected")[-1]["packet"]["lastOrders"][0]
    assert prior["actors"] == ["u"] and prior["order"]["intent"] == preset()["intent"]
    assert prior["order"]["source"] == "direct-task"


def test_unsubmitted_preset_does_not_revoke(lab):
    t = lab
    writer = t.driver._write
    t.driver._write = lambda *args, **kwargs: {"status": "not-sent"}
    setup(t, policy="yield")
    t.driver._write = writer
    t.rt.publish(battle(4, hostile(), first=75))
    cast(t)
    assert not outcome(t, "handoff")
    assert t.writes[-1][2]["units"] == ["u", "v"]


def test_same_frame_preserves_other_independent_members(lab):
    t = lab
    setup(t, same_frame=True)
    while t.local.pending:
        cast(t)
    assert len(t.writes) == 1
    t.rt.publish(battle(4, hostile(), first=75))
    cast(t)
    assert len(t.writes) == 2 and t.writes[-1][2]["units"] == ["v"]


def test_unstarted_ballot_yields_to_explicit_preset_without_losing_sibling(lab):
    t = lab
    t.rt.publish(battle(2))
    t.submit(tasks=[dict(grant(("u", "v")), uses=1), preset()])
    t.rt.publish(battle(3, hostile()))
    t.local.choose = lambda _: "A"
    t.local.resolve(t.local.pending.popleft())
    original = t.rt.pending[0]
    t.rt.publish(battle(4, hostile(), first=75))
    assert t.rt.execute_one()
    assert t.writes[-1][2] == preset()["do"]
    assert original.receipt["status"] == "not-sent"
    t.rt.publish(battle(5, hostile(), first=75))
    cast(t)
    assert len(t.writes) == 2 and t.writes[-1][2]["units"] == ["v"]
    assert not t.local.active


@pytest.mark.parametrize("reverse", [True, False])
def test_same_frame_failed_preset_does_not_consume_opportunity(lab, reverse):
    t = lab
    t.rt.publish(battle(2))
    tasks = [grant(("u", "v")), preset()]
    t.submit(tasks=tasks[::-1] if reverse else tasks)
    t.rt.publish(battle(3, hostile(), first=75))
    writer = t.driver._write
    t.driver._write = lambda *a, **kw: {"status": "not-sent"}
    assert t.rt.execute_one()
    t.driver._write = writer
    while t.local.pending:
        t.local.choose = lambda _: pytest.fail("new observation needed after a failed preset")
        t.local.resolve(t.local.pending.popleft())
    t.rt.publish(battle(4, hostile(), first=75))
    cast(t)
    assert t.writes[-1][2]["units"] == ["u", "v"]
    t.rt.publish(battle(5, hostile(), first=75))
    assert not t.local.pending and len(t.writes) == 1


def split(tick, hp):
    s = battle(tick, hostile("left"), hostile("right", x=17), first=hp)
    for k in ("entities", "owned"):
        s.world[k][1]["cell"] = {"x": 17, "y": 3}
    return s


def test_old_menu_never_displays_yielded_options_or_replays_the_other_target(lab):
    t = lab
    t.rt.publish(battle(2))
    t.submit(tasks=[grant(("u", "v")), preset()])
    t.rt.publish(split(3, 75))
    assert t.rt.execute_one()
    active = t.local.view()["active"][0]
    assert all("u" not in ids for ids in active["eligibleNow"].values())
    while t.local.pending:
        t.local.choose = lambda _: pytest.fail("stale menu")
        t.local.resolve(t.local.pending.popleft())
    t.rt.publish(split(4, 75))
    cast(t)
    t.rt.publish(split(5, 75))
    assert not t.local.pending
    assert [x[2]["units"] for x in t.writes] == [["u"], ["v"]]
    assert list(outcome(t, "selected")[-1]["packet"]["options"].values()) == [t.writes[-1][2]]


def test_rearm_from_pre_receipt_context_cannot_recapture(lab):
    t = lab
    t.rt.publish(battle(2))
    t.submit(tasks=[preset()])
    origin, cursor = t.rt.snapshot()
    actor = t.actor
    actor.observed_cursor = cursor
    actor.begin_cycle(origin)
    t.rt.publish(battle(3, first=75))
    assert t.rt.execute_one()
    actor.issue({"tasks": [grant(("u", "v"))]}, origin)
    t.rt.publish(battle(4, hostile()))
    cast(t)
    assert t.writes[-1][2]["units"] == ["v"]


@pytest.mark.parametrize("bad", ["yes", True, {}, None])
def test_invalid_handoff_policy_is_rejected(lab, bad):
    permit = grant()
    permit["when"]["afterDirect"] = bad
    with pytest.raises(ValueError):
        lab.submit(tasks=[permit])
    assert not lab.local.active

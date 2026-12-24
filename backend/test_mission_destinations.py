"""Optional destination constraints belong to the actor, never to tactical prose."""

import pytest

import game_task_rules
import ra2_mission
from test_game_delegation import lab as _lab
from test_game_mission import mission, outcome, position

lab = _lab


def travel(*cells):
    return mission(units=["u"], actions=["move"], radius=6, destinations=list(cells))


def test_only_offered_positions_in_range_can_be_sent(lab):
    origin = travel({"x": 13, "y": 3}, {"x": 24, "y": 3})
    origin["intent"] = "move somewhere else (9,4)"
    lab.submit(tasks=[origin])
    origin["scope"]["destinations"][0]["x"] = 12
    lab.rt.publish(position(10))
    group = lab.local.pending.popleft()

    def choose(packet):
        assert [v["cell"] for v in packet["options"].values()] == [{"x": 13, "y": 3}]
        return next(iter(packet["options"]))

    lab.local.choose = choose
    lab.local.resolve(group)
    assert not lab.writes
    lab.rt.execute_one()
    assert lab.writes == [
        (
            "match",
            "order-group",
            {"units": ["u"], "action": "move", "cell": {"x": 13, "y": 3}},
        )
    ]


def test_no_substitution_when_all_authorized_destinations_are_out_of_range(lab):
    lab.submit(tasks=[travel([24, 3])])
    lab.rt.publish(position(10))
    assert not lab.local.pending and not lab.writes
    assert outcome(lab, "unavailable")
    lab.rt.publish(position(19, tick=3, hidden=False))
    lab.rt.execute_one()
    assert not lab.writes


def test_recheck_rejects_other_location_or_changed_range_at_dispatch(lab):
    spec = travel([13, 3])
    lab.submit(tasks=[spec])
    lab.rt.publish(position(10))
    q = lab.local.pending.popleft()
    cmd = next(iter(q.commands.values()))[1]
    scope, _ = q.permit.bindings[0]
    before = position(10)
    assert ra2_mission.contains(scope, cmd, q.event, before.world)
    forged = dict(cmd, params=dict(cmd["params"], cell={"x": 9, "y": 3}))
    assert not ra2_mission.contains(scope, forged, q.event, before.world)
    assert not ra2_mission.contains(scope, cmd, q.event, position(6).world)
    lab.local.choose = lambda _: "A"
    lab.local.resolve(q)
    assert len(lab.rt.pending) == 1
    lab.driver.check.read = lambda *_: position(6, 3).world
    lab.rt.execute_one()
    assert not lab.writes


@pytest.mark.parametrize(
    "bad",
    [None, [], [False], [[1, True]], [[-1, 3]], ["(1,2)"], [[1, 2], {"x": 1, "y": 2}]],
)
def test_ambiguous_destinations_fail_closed(lab, bad):
    spec = travel()
    spec["scope"]["destinations"] = bad
    with pytest.raises(ValueError):
        lab.submit(tasks=[spec])
    assert not lab.local.pending and not lab.local.active


def test_ambiguous_commands_require_owner_instead_of_dropping_chosen_positions(lab):
    spec = travel(*([x, y] for x in range(6, 10) for y in range(4)))
    spec["scope"]["actions"].append("guard")
    lab.submit(tasks=[spec])
    lab.rt.publish(position(10))
    assert not lab.local.pending and not lab.writes
    assert outcome(lab, "ambiguous")


def test_only_movement_actions_accept_destinations(lab):
    spec = travel([3, 7])
    spec["scope"]["actions"] = ["attack"]
    with pytest.raises(ValueError):
        lab.submit(tasks=[spec])


def test_rejected_multi_grant_locates_the_error_without_arming_the_other_group(lab):
    second = dict(travel([3, 2]), id="b")
    second.pop("intent")
    with pytest.raises(ValueError, match=r"tasks\[1\].*intent"):
        lab.submit(tasks=[mission(), second])
    assert not lab.local.active and not lab.writes
    second["intent"] = "actor's task"
    second["when"]["afterDirect"] = "continue"
    with pytest.raises(ValueError, match=r"tasks\[1\].*afterDirect.*opportunity"):
        lab.submit(tasks=[mission(), second])
    assert not lab.local.active and not lab.writes


def test_other_adapters_can_scope_named_destinations():
    def zone(name):
        if name not in {"north", "south"}:
            raise ValueError(name)
        return name

    assert game_task_rules.destinations({}, zone, 3) is None
    assert game_task_rules.destinations({"destinations": ["south"]}, zone, 3) == [
        "south"
    ]
    with pytest.raises(ValueError):
        game_task_rules.destinations({"destinations": ["home"]}, zone, 3)
    with pytest.raises(ValueError):
        game_task_rules.destinations({"destinations": ["north", "south"]}, zone, 1)


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (
            {"until": {"test": {"path": ["mine", "u", "health"], "lte": 100}}},
            "already observed",
        ),
        (
            {
                "trialOf": "response-note-missing",
                "expect": {"path": ["frame"], "gte": 2},
                "checkMs": 100,
            },
            "recalled",
        ),
    ],
)
def test_failed_replacement_distinguishes_kept_grants_from_revoked_ones(
    lab, extra, reason
):
    lab.submit(tasks=[mission()])
    batch = [dict(mission(), id="other"), dict(travel([2, 4]), **extra)]
    with pytest.raises(ValueError, match=rf"tasks\[1\].*{reason}.*edge"):
        lab.submit(tasks=batch)
    assert list(lab.local.active) == ["edge"]
    with pytest.raises(ValueError, match=rf"tasks\[1\].*{reason}") as error:
        lab.submit(revoke=["edge"], tasks=batch)
    assert "edge" not in str(error.value)
    assert not lab.local.active and not lab.writes

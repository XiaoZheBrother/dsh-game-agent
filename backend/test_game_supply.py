"""Regressions exercise an RTS and an unrelated production game with one observer."""

from copy import deepcopy
from types import SimpleNamespace as NS
import json

import pytest

from game_advisor import parse_advice
from game_operations import Operations
from game_supply import validate
from ra2_operations import public_line


def sample(t, *, site=True, carrier=False, cash=100, offers=True, session="s", mapped=False):
    names = ["NAREFN"] * int(site) + ["HARV"] * int(carrier)
    members = [dict(type=k, owner=1, id=i, health=9) for i, k in enumerate(names)]
    if mapped:
        members = {str(o["id"]): o for o in members}
    world = dict(player=1, production=[], cash=cash, owned=members, sidebar=[])
    if offers:
        world["sidebar"].append(dict(tab=1, type="HARV"))
    return NS(clock=t, tick=int(10 * t) + 1, world=world, session=session)


def test_replay_and_live_show_same_roster_and_one_credit_does_not_close_gap():
    for mapped in (False, True):
        desk = Operations(public_line, window=12)

        def advance(t, **kwargs):
            s = sample(t, mapped=mapped, **kwargs)
            events = desk.observe(s)
            return desk.read(s)["supply"], [e for e in events if e["kind"] == "supply-review"]

        assert not advance(0)[1]
        assert not advance(3, cash=1500)[1]
        info, events = advance(12)
        assert info["riseCount"] == 1
        assert info["open"][0]["missing"] == ["carrier"] and events[0]["status"] == "unresolved"
        assert not advance(16, cash=1300)[1]
        assert not advance(17, cash=1700)[1]
        info, events = advance(19, carrier=True)
        assert "open" not in info and events[0]["status"] == "complete"
        assert info["rosterOffered"] == ["HARV"]
        assert not advance(19.1)[1]
        assert not advance(19.3, carrier=True)[1]
        assert desk.observe(sample(22, session="different")) == []
        assert desk.read(sample(22, session="different")) is None


def test_no_invented_shortage_on_unknown_observations_or_scripted_maps():
    ops = Operations(public_line, window=5)
    for t in (0, 5, 10, 15):
        s = sample(t, site=False, offers=False)
        assert not ops.observe(s)
        assert not ops.read(s)["supply"]["capacity"]
    ops.observe(sample(16))
    unknown = sample(19)
    unknown.world.pop("owned")
    ops.observe(unknown)
    later = sample(22)
    ops.observe(later)
    assert "open" not in ops.read(later)["supply"]
    assert ops.observe(sample(27))[0]["kind"] == "supply-review"
    unknown = sample(30)
    unknown.world.pop("owned")
    ops.observe(unknown)
    assert ops.read(unknown)["supply"]["open"][0]["unknown"]
    assert not ops.observe(sample(31))
    assert ops.observe(sample(32, site=False))[0]["status"] == "changed"


def test_accepting_a_tradeoff_only_silences_that_instance():
    desk = Operations(public_line, window=5)
    desk.observe(sample(0))
    row = desk.observe(sample(5))[0]
    ticket = row["ids"][0]
    reply = {"dismiss": [{"id": ticket, "reason": "自愿把剩余资源留给目标"}]}
    desk.supply.adopt(reply, set(), 51)
    desk.observe(sample(6))
    assert desk.read(sample(6))["supply"]["open"]
    desk.supply.adopt(reply, {ticket}, 61)
    desk.observe(sample(7))
    assert "open" not in desk.read(sample(7))["supply"]
    assert not desk.observe(sample(8, carrier=True))
    desk.observe(sample(9))
    new = desk.observe(sample(14))[0]
    assert new["ids"] != [ticket]


def test_nonrecurring_credit_expires_and_unknown_money_is_not_a_missing_roster():
    desk = Operations(public_line, window=5)
    for t, cash in [(0, 10), (1, 14), (3, 7), (5, 10)]:
        desk.observe(sample(t, cash=cash))
    info = desk.read(sample(5))["supply"]
    assert info["windowFlow"] == dict(up=7, down=7, ups=2, downs=1)
    desk.observe(sample(6, cash=10))
    assert desk.read(sample(6))["supply"]["windowFlow"] == dict(up=3, down=7, ups=1, downs=1)
    desk.observe(sample(7, cash=None))
    info = desk.read(sample(7))["supply"]
    assert "windowFlow" not in info and info["open"][0]["observedSec"] == 7
    absent = sample(8)
    absent.world.pop("owned")
    assert desk.observe(absent) == []
    assert "departed" not in desk.read(absent)
    assert not desk.observe(sample(9))
    assert not desk.read(sample(9))["joined"]


def test_complete_roster_can_prove_zero_but_a_missing_one_cannot():
    desk = Operations(public_line, window=5)
    desk.observe(sample(1, carrier=True))
    desk.supply.adopt(
        dict(follow=[dict(id="carrier", question="None left?", until={"path": ["counts", "HARV"], "eq": 0})]),
        set(),
        11,
    )
    unknown = sample(2)
    unknown.world.pop("owned")
    assert not desk.observe(unknown)
    assert desk.read(unknown)["follow"][0]["observed"] is None
    events = desk.observe(sample(3))
    assert [event["ids"] for event in events if event["kind"] == "focus-met"] == [["carrier"]]


def test_missing_balance_is_not_zero_and_recovery_is_not_new_income():
    desk = Operations(public_line, window=5)
    desk.observe(sample(1, cash=20))
    desk.observe(sample(2, cash=25))
    desk.supply.adopt(
        dict(
            follow=[
                dict(
                    id="quiet", question="No observed rises?", until={"path": ["supply", "riseCount"], "eq": 0}
                )
            ]
        ),
        set(),
        2,
    )
    assert not desk.observe(sample(3, cash=None))
    row = desk.read(sample(3))
    assert row["supply"]["balanceUnknown"] and "riseCount" not in row["supply"]
    assert row["follow"][0]["observed"] is None
    assert not desk.observe(sample(4, cash=40))
    restored = desk.read(sample(4))["supply"]
    assert "windowFlow" not in restored and restored["riseCount"] == 1
    desk.observe(sample(5, cash=45))
    assert desk.read(sample(5))["supply"]["riseCount"] == 2


def test_gap_does_not_resurrect_expired_arrivals_or_closed_questions():
    desk = Operations(public_line, window=5)
    desk.observe(sample(0))
    desk.observe(sample(1, carrier=True))
    assert desk.read(sample(1))["joined"] == {"HARV": 1}
    condition = dict(follow=[dict(id="join", question="joined?", until={"path": ["joined", "HARV"], "gt": 0})])
    desk.supply.adopt(condition, set(), 11)
    absent = sample(8)
    absent.world.pop("owned")
    assert not desk.observe(absent)
    assert "joined" not in desk.read(absent) and not desk.entries
    assert not desk.observe(sample(9))
    assert any(e["kind"] == "focus-met" for e in desk.observe(sample(10, carrier=True)))
    desk.supply.adopt(condition, set(), 91)
    assert not desk.supply.follow
    desk.supply.adopt(condition, set(), 102)
    assert desk.supply.follow["join"]["fromFrame"] == 102


def test_follow_may_use_all_visible_fields_including_the_pressure_type():
    desk = Operations(public_line, window=5)
    desk.supply.adopt(
        {
            "follow": [
                dict(
                    id="risk",
                    question="any harm?",
                    until={
                        "all": [
                            {"path": ["pressure", "type"], "eq": "HARV"},
                            {"path": ["pressure", "offered"], "eq": True},
                            {"path": ["supply", "windowSec"], "eq": 5},
                        ]
                    },
                )
            ]
        },
        set(),
        0,
    )
    for t in range(2):
        s = sample(t, carrier=True)
        s.world["owned"][1].update(health=10 - t, cell={"x": 2, "y": 5})
        events = desk.observe(s)
    assert events[0]["kind"] == "focus-met"


def test_independent_actor_question_spans_reports_and_is_released_by_evidence():
    def kitchen(world):
        return dict(
            cash=world["cash"],
            members={},
            active={},
            lanes={"oven": {"bread"}},
            supply={"mode": "finite", "links": {}},
        )

    desk = Operations(kitchen, window=6)
    watch = NS(supply=desk.supply, validate=lambda *args: None)
    condition = dict(id="bread", question="Enough money?", until={"path": ["cash"], "gte": 200})
    reply = parse_advice(json.dumps(dict(goal="ready", follow=[condition])), watch)
    desk.supply.adopt(reply, set(), 1)
    desk.supply.adopt(dict(goal="other"), set(), 2)
    assert not desk.observe(sample(4, cash=None))
    assert desk.read(sample(4))["follow"][0]["observed"] is None
    assert not desk.observe(sample(5, cash=170))
    assert desk.read(sample(5))["follow"][0]["fromFrame"] == 1
    assert desk.observe(sample(6, cash=210)) == [
        dict(kind="focus-met", ids=["bread"], sinceFrame=1, question="Enough money?", until=condition["until"])
    ]
    assert not desk.observe(sample(7, cash=210))
    desk.supply.adopt(reply, set(), 72)
    desk.supply.adopt({"follow": []}, set(), 72)
    assert not desk.observe(sample(8, cash=220))
    for malformed in (
        dict(follow={}),
        dict(follow=[condition, condition]),
        dict(follow=[dict(condition, until={"code": "exec"})]),
        dict(dismiss=[{"id": "x"}]),
        dict(follow=[dict(condition, do={})]),
    ):
        with pytest.raises(ValueError):
            validate(deepcopy(malformed))
    with pytest.raises(ValueError):
        parse_advice(json.dumps(reply))

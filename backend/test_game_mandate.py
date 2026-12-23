"""No native game input. Exercise the same dispatcher, owner loop and last writer check."""

from copy import deepcopy
from types import SimpleNamespace as NS

import pytest
from test_game_delegation import contact, news
from test_game_delegation import lab as lab  # noqa: PLC0414 - pytest fixture
from test_game_mission import mission, outcome, pair


def grant(units=("u",), mode="available", **fields):
    spec = mission(units=list(units), actions=["attack"], radius=7, mode=mode, **fields)
    return dict(spec, when={"event": "opportunity", "exceptionsOnly": True}, uses=8)


def battle(tick, *enemies, visible=True, first=90):
    s = pair(tick, first, 90, visible)
    s.world["entities"].extend(deepcopy(enemies))
    return s


def hostile(uid="e", x=4, side="enemy"):
    return dict(contact(uid), relation=side, cell={"x": x, "y": 3})


def cast(t, choice="A"):
    t.local.choose = lambda packet: choice
    t.local.resolve(t.local.pending.popleft())
    t.rt.execute_one()


def test_existing_contact_becomes_eligible_after_entry_only(lab):
    t = lab
    t.rt.publish(battle(2, hostile(x=20)))
    t.submit(tasks=[grant()])
    for f in range(3, 7):
        t.rt.publish(battle(f, hostile(x=20)))
    assert not t.local.pending
    t.rt.publish(
        battle(7, hostile(), hostile("a", side="ally"), hostile("n", side="neutral"), contact("x"))
    )
    assert len(t.local.pending[0].commands) == 1
    cast(t)
    for f in range(8, 65):
        t.rt.publish(battle(f, hostile(x=(f % 3) + 3)))
    assert not t.local.pending and len(t.writes) == 1
    assert t.writes[-1][2] == {"action": "attack", "target": "e", "units": ["u"]}
    t.rt.publish(battle(65, hostile("second")))
    cast(t)
    assert t.writes[-1][2]["target"] == "second"


def test_subset_requires_explicit_scope_respects_range_and_roster(lab):
    t = lab
    t.rt.publish(battle(2, hostile()))
    t.submit(tasks=[grant(("u", "v"), "group")])
    t.rt.publish(battle(3, hostile(), visible=False))
    assert not t.local.pending
    t.submit(tasks=[grant(("u", "v"))])
    t.rt.publish(battle(4, hostile(), visible=False))
    cast(t)
    assert t.writes[-1][2]["units"] == ["v"]
    t.rt.publish(news(5, owner=2))
    assert not t.local.active
    t.rt.publish(battle(6, hostile("n")))
    assert not t.local.pending


def test_partial_loss_permanently_unbinds_id_and_old_query(lab):
    t = lab
    t.rt.publish(battle(2))
    t.submit(tasks=[grant(("u", "v"))])
    t.rt.publish(battle(3, hostile()))
    t.rt.publish(news(4, extra=[hostile()]))
    cast(t)
    assert not t.writes
    t.rt.publish(battle(5, hostile("n")))
    cast(t)
    assert t.writes[-1][2]["units"] == ["u"]
    assert t.local.view()["active"][0]["scope"]["units"] == ["u"]
    assert outcome(t, "selected")[-1]["packet"]["scope"]["units"] == ["u"]
    assert outcome(t, "armed")[0]["scope"]["scope"]["units"] == ["u", "v"]


def test_separate_members_per_target_and_filter(lab):
    t = lab
    t.rt.publish(battle(2))
    t.submit(tasks=[grant(("u", "v"), targetTypes=["Z"])])
    s = battle(3, hostile("left"), hostile("right", x=17), dict(hostile("other"), type="other"))
    for k in ("entities", "owned"):
        s.world[k][1]["cell"] = {"x": 17, "y": 3}
    t.rt.publish(s)
    assert {
        o[1]["params"]["target"]: o[1]["params"]["units"] for o in t.local.pending[0].commands.values()
    } == {"left": ["u"], "right": ["v"]}


def test_busy_coalesces_latest_never_replays_gone_contact(lab):
    t = lab
    t.submit(tasks=[grant()])
    t.rt.publish(battle(2, hostile("1")))
    t.rt.publish(battle(3, hostile("2")))
    t.rt.publish(battle(4, hostile("3")))
    cast(t)
    assert not t.writes
    t.rt.publish(battle(5, hostile("3")))
    cast(t)
    assert len(t.writes) == 1 and t.writes[0][2]["target"] == "3"


def test_source_order_is_recent_receipt_for_actual_actor_only(lab):
    t = lab
    t.submit(steps=[{"method": "order-group", "params": {"action": "guard", "units": ["u"]}}])
    t.rt.execute_one()
    t.submit(tasks=[grant()])
    t.rt.publish(battle(2, hostile()))
    cast(t, "X")
    last = outcome(t, "pass")[0]["packet"]["lastOrders"]
    assert len(last) == 1 and last[0]["actors"] == ["u"]
    assert last[0]["order"]["action"] == "guard" and last[0]["order"]["status"] == "submitted"
    assert len(t.writes) == 1


@pytest.mark.parametrize(
    "exit_by", ["control", "expiry", "revoked", "lost", "until", "return", "direct", "relation"]
)
def test_delegation_exit_wins_over_inference(lab, exit_by):
    t = lab
    task = dict(grant(), until={"event": "contact", "subject": "stop"})
    t.submit(tasks=[task])
    t.rt.publish(battle(2, hostile()))
    if exit_by == "control":
        t.rt.publish(news(3, owner=9))
    if exit_by == "expiry":
        t.clock[0] += 20
    if exit_by == "revoked":
        t.submit(revoke=["edge"])
    if exit_by == "lost":
        t.rt.publish(battle(3, hostile(), visible=False))
    if exit_by == "until":
        t.rt.publish(battle(3, hostile(), hostile("stop")))
    if exit_by == "direct":
        t.submit(steps=[{"method": "order-group", "params": {"action": "guard", "units": ["u"]}}])
        t.rt.execute_one()
    if exit_by == "relation":
        t.driver.check = NS(read=lambda *_: battle(3, hostile(side="ally")).world)
    cast(t, "Y" if exit_by == "return" else "A")
    assert all(p["action"] != "attack" for _, _, p in t.writes)
    if exit_by == "return":
        assert outcome(t, "returned") and not t.local.active
        assert any(e["kind"] == "local-return" for e in t.rt.events)


def test_only_covered_default_contact_is_deferred(lab):
    t = lab
    t.submit(tasks=[grant()])
    t.rt.publish(battle(2, hostile()))
    e = next(e for e in t.rt.events if e["kind"] == "contact")
    front = t.actor.watch
    assert not front._event(e, t.rt.latest, {}, set())
    assert front._event(e, t.rt.latest, {"stopOn": ["contact"]}, set())
    assert front._event(dict(e, ids=["e", "other"]), t.rt.latest, {}, set())
    assert front._event(dict(e, kind="roster-left", ids=["u"]), t.rt.latest, {}, set())
    assert front._event(dict(e, kind="damage", ids=["u"]), t.rt.latest, {}, set())
    assert t.crew.loops["intel"].watch._event(e, t.rt.latest, {}, set())
    cast(t, "Y")
    assert front._event(e, t.rt.latest, {}, set())


@pytest.mark.parametrize("replace", [True, False])
def test_return_is_not_an_order_and_cannot_cancel_successor(lab, replace):
    t = lab
    t.submit(tasks=[grant()])
    t.rt.publish(battle(2, hostile("a")))

    def change(_):
        t.rt.publish(battle(3, hostile("b")))
        if replace:
            t.submit(tasks=[grant()])
        return "Y"

    t.local.choose = change
    t.local.resolve(t.local.pending.popleft())
    t.rt.publish(battle(4, hostile("b")))
    assert bool(t.local.active) is replace and bool(t.local.pending) is replace
    assert bool(outcome(t, "returned")) is not replace
    assert not t.writes
    assert bool([e for e in t.rt.events if e["kind"] == "local-return"]) is not replace


def test_unsent_order_is_not_covered(lab):
    t = lab
    t.submit(tasks=[grant()])
    t.rt.publish(battle(2, hostile()))
    t.driver.check = NS(read=lambda *_: battle(3, hostile(side="ally")).world)
    cast(t)
    assert not t.writes
    assert not t.local.view()["active"][0]["covered"]


def test_busy_front_is_not_interrupted_for_owned_contact_only(lab):
    t = lab
    t.submit(tasks=[grant()])
    initial, cursor = t.rt.snapshot()
    t.actor.tools = NS(state=lambda s, _: {"frame": s.tick})
    t.actor.prepare_supplement = lambda packet, _sample: packet
    poll = t.actor.updates(initial, cursor, kinds={"hud"}, fast={"contact", "damage"})
    t.rt.publish(battle(2, hostile()))
    assert poll() is None
    t.rt.publish(battle(3, hostile(), first=60))
    update = poll()
    assert update and update["transitions"].get("damage")


def test_invalid_scope_watch_cannot_change_direct_permissions(lab):
    t = lab
    task = grant()
    for bad in (
        {**mission(), "when": task["when"]},
        dict(task, when={"event": "contact", "exceptionsOnly": True}),
        dict(task, when={"event": "opportunity", "subject": "anything"}),
        dict(task, when={"event": "opportunity", "exceptionsOnly": 1}),
        {**task, "scope": dict(task["scope"], mode="affected")},
        grant(targetTypes=[]),
        grant(targetTypes="Z"),
    ):
        with pytest.raises(ValueError):
            t.submit(tasks=[bad])
    assert not t.local.active

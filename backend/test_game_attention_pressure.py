"""Bursts of bookkeeping and read-only advice must not monopolize a live turn."""

from types import SimpleNamespace as NS

import game_attention
from ra2_realtime import Ra2, own_projectiles
from test_game_delegation import lab as _lab
from test_game_delegation import news

lab = _lab


def real_diff(lab, before, after):
    driver = lab.driver
    driver.event_driven = True
    driver.timeline = NS(add=lambda *args: None)
    driver.log = NS(sample=lambda s: None)
    return Ra2.diff(driver, before, after)


def fleet(tick, *objects):
    sample = news(tick)
    for uid, kind, name in objects:
        obj = dict(sample.world["owned"][0], id=uid, type=name, kind=kind)
        sample.world["owned"].append(obj)
        sample.world["entities"].append(obj)
    return sample


def test_spent_ordnance_is_observed_but_does_not_keep_interrupting_an_actor(
    lab, monkeypatch
):
    a = lab.actor
    monkeypatch.setattr(a.tools, "state", staticmethod(lambda s, p: {"frame": s.tick}))
    a.begin_cycle(lab.rt.latest)
    watch = game_attention.Watch(a)
    poll = a.updates(
        lab.rt.latest, len(lab.rt.events), kinds={"hud"}, fast={"roster-left", "damage"}
    )
    for index in range(41):
        event = real_diff(lab, fleet(2, (str(index), "aircraft", "DMISL")), news(3))[0]
        assert event["kind"] == "roster-left"
        logged = lab.rt.emit(tick=3, **event)
        assert poll() is None
        assert (
            watch._scan(
                lab.rt.latest, len(lab.rt.events), logged["index"] - 1, {}, set()
            )
            is None
        )
        assert watch._event(logged, lab.rt.latest, {"stopOn": ["roster-left"]}, set())
    assert len([x for x in lab.rt.events if x["kind"] == "roster-left"]) == 41
    # Mixed removals, real aircraft, and unrecognised types retain their own fast path.
    for unit in [
        ("a", "aircraft", "JET"),
        ("b", "vehicle", "SUB"),
        ("c", "vehicle", "DMISL"),
    ]:
        event = real_diff(lab, fleet(3, ("m", "aircraft", "DMISL"), unit), news(4))[0]
        logged = lab.rt.emit(tick=4, **event)
        assert poll()["transitions"]["roster-left"]["n"] == 1
        assert watch._event(logged, lab.rt.latest, {}, set())
    lab.rt.emit("damage", ids=["u"], tick=5)
    assert poll()["transitions"]["damage"]["n"] == 1
    assert not lab.rt.pending and not lab.writes


def test_transient_members_cannot_mask_material_events_or_explicit_subscriptions(lab):
    a = lab.actor
    a.begin_cycle(lab.rt.latest)
    watch = game_attention.Watch(a)
    unit = ("p", "aircraft", "DMISL")
    change = real_diff(lab, news(5), fleet(6, unit))[0]
    assert change["kind"] == "joined" and change["observationOnly"]
    mixed = real_diff(lab, news(5), fleet(6, unit, ("ship", "vehicle", "real")))[0]
    assert "observationOnly" not in mixed
    prior = watch.last_progress
    first = lab.rt.emit(tick=6, **change)
    assert not watch._scan(lab.rt.latest, len(lab.rt.events), 0, {}, set())
    assert watch.last_progress == prior and watch.last_material == 0
    assert not watch._event(first, lab.rt.latest, {}, set())
    second = lab.rt.emit(tick=7, **change)
    assert (
        watch._scan(
            lab.rt.latest,
            len(lab.rt.events),
            first["index"],
            {"stopOn": ["joined"]},
            set(),
        )["event"]
        == second["index"]
    )
    row = fleet(8, unit).world["owned"][-1]
    assert not own_projectiles(change, {}, 1)
    assert not own_projectiles(change, {"p": row}, 2)
    assert not own_projectiles(change, {"p": row}, None)
    assert not own_projectiles(dict(change, kind="damage"), {"p": row}, 1)
    for kind in ("damage", "hud", "result"):
        assert watch._event(dict(first, kind=kind), lab.rt.latest, {}, set())


def test_repeated_advice_joins_the_next_observation_without_restarting_the_turn(lab):
    a = lab.actor
    origin = lab.rt.latest
    a.begin_cycle(origin)
    raw = {
        "id": 1,
        "subject": "u",
        "signal": "damage",
        "urgent": True,
        "action": "stop",
        "because": "90 → 80",
        "suggest": "hold",
        "suggestion": "hold",
        "expect": "steady",
        "target": "a",
    }
    lab.crew.board.sidecar = NS(
        current=lambda _: {"opinionOnly": raw.copy()}, close=lambda: None
    )
    assert a.new_advice(origin)
    raw.update(id=2, because="80 → 70", sourceFrame=2, ageMs=90)
    assert a.new_advice(origin) is None
    assert (
        a.prepare_supplement({"now": {"frame": 2}}, origin)["localAttention"][
            "opinionOnly"
        ]["id"]
        == 2
    )
    for n, delta in enumerate(
        [
            {"target": "b"},
            {"action": "continue"},
            {"action": "stop"},
            {"expect": "move"},
            {"subject": "v"},
            {"signal": "effect-check"},
        ],
        3,
    ):
        raw.update(id=n, **delta)
        assert a.new_advice(origin), (n, delta)
    raw.update(id=10)
    assert a.new_advice(origin) is None
    a.begin_cycle(origin)
    assert a.new_advice(origin)
    raw.update(id=11, signal="contact", because="contact A")
    assert a.new_advice(origin)
    raw.update(id=12, because="contact B")
    assert a.new_advice(origin)
    raw.update(id=13, action="stop", signal="damage", urgent=False)
    assert a.new_advice(origin)
    raw.update(id=14, urgent=True)
    assert a.new_advice(origin)
    raw.update(id=15, action=None)
    assert a.new_advice(origin)
    raw.update(id=16)
    assert a.new_advice(origin)
    raw.update(id=17, action="stop", because="attacker A")
    assert a.new_advice(origin)
    raw.update(id=18, because="attacker B")
    assert a.new_advice(origin)
    raw.update(id=19, because="生命 500→470")
    assert a.new_advice(origin)
    raw.update(id=20, because="生命 470→440")
    assert a.new_advice(origin) is None
    raw.update(id=21, because="生命 440→410，attacker C")
    assert a.new_advice(origin)
    assert not lab.rt.pending and not lab.writes

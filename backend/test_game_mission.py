"""A task can grant a bounded decision, not a preselected argument or a strategy."""

from copy import deepcopy
from types import SimpleNamespace as NS

import pytest

import game_delegation
import game_dispatch
from game_crew import assemble
from game_realtime import Runtime
from game_local_advice import LocalChoice
from game_local_ballot import authorization
from test_game_crew import toy
from test_game_delegation import lab as lab, news, contact
from test_realtime_delivery import Table, frame


def mission(**opts):
    return dict(
        id="edge",
        intent="原始意图",
        when={"event": "damage", "subject": "u"},
        durationMs=18000,
        uses=1,
        scope=opts or dict(units=["u"], actions=["move", "guard"], radius=2),
    )


def outcome(t, kind):
    return [v for k, v in t.messages if k == "local-control" and v["status"] == kind]


def position(x, tick=2, **kwargs):
    s = news(tick, hp=87, **kwargs)
    for key in ("owned", "entities"):
        s.world[key][0]["cell"]["x"] = x
    return s


def test_reference_is_observation_only_and_does_not_authorize_a_new_destination(lab):
    from ra2_delegation import present

    t = lab
    anchor = {"x": 50, "y": 20}
    spec = mission(units=["u"], actions=["move"], radius=2,
                   destinations=[{"x": 12, "y": 2}, {"x": 8, "y": 2}], reference=anchor)
    t.submit(tasks=[spec])
    t.rt.publish(position(10))

    def choose(packet):
        allowed = deepcopy(packet["options"])
        scene, labels = present(packet)
        assert scene["现场"]["测距参照点"] == "(50,20)"
        assert all("格" in s for s in labels.values())
        assert packet["options"] == allowed and len(allowed) == 2
        assert all(o["cell"] != anchor for o in allowed.values())
        return "X"

    t.local.choose = choose
    t.local.resolve(t.local.pending.popleft())
    assert outcome(t, "pass") and not t.writes


def test_event_live_positions_and_no_static_options(lab):
    t = lab
    assert "scope" in t.actor.reply_format()
    spec = mission()
    t.submit(tasks=[spec])
    assert not t.local.pending and not t.writes
    t.rt.publish(position(10))
    q = t.local.pending.popleft()

    def decide(packet):
        assert packet["intent"] == spec["intent"]
        positions = [
            o["cell"] for o in packet["options"].values() if o["action"] == "move"
        ]
        assert positions and all(
            8 <= p["x"] <= 12 and 0 <= p["y"] <= 4 for p in positions
        )
        return next(
            k for k, v in packet["options"].items() if v.get("cell") == dict(x=12, y=2)
        )

    t.local.choose = decide
    t.local.resolve(q)
    assert not t.writes
    t.rt.execute_one()
    assert t.writes == [
        (
            "match",
            "order-group",
            dict(units=["u"], action="move", cell={"x": 12, "y": 2}),
        )
    ]
    assert outcome(t, "receipt")[0]["via"] == "qwen-mission"
    assert t.local.cooperation.summary()["qwen"]["submitted"] == 1
    assert not t.local.active


@pytest.mark.parametrize(
    "why",
    (
        "lost",
        "drift",
        "preflight",
        "late",
        "revoked",
        "pass",
        "handback",
        "viewer",
        "other-order",
    ),
)
def test_no_late_scope_or_unauthorized_write(lab, why):
    t = lab
    t.submit(tasks=[mission(units=["u"], actions=["move"], radius=2)])
    t.rt.publish(position(10))
    q = t.local.pending.popleft()

    def choose(packet):
        if why == "late":
            t.clock[0] += 12
        if why == "drift":
            t.rt.publish(position(9, 3))
            t.rt.publish(position(10, 4))
        if why == "lost":
            t.rt.publish(news(3, owner=5))
        if why == "revoked":
            t.submit(revoke=["edge"])
        if why == "viewer":
            t.rt.priority_input({"id": "viewer"})
        if why == "other-order":
            t.submit(
                steps=[
                    dict(method="order-group", params=dict(action="stop", units=["u"]))
                ]
            )
        if why in ("pass", "handback"):
            return "X" if why == "pass" else "Y"
        return next(
            k for k, v in packet["options"].items() if v.get("cell") == dict(x=12, y=2)
        )

    t.local.choose = choose
    t.local.resolve(q)
    if why == "preflight":
        assert len(t.rt.pending) == 1
        t.driver.check = NS(read=lambda *_: position(9, 3).world)
    t.rt.execute_one()
    assert not [x for x in t.writes if x[2]["action"] != "stop"]
    assert not t.local.cooperation.summary()["qwen"].get("submitted")


@pytest.mark.parametrize(
    "bad",
    [
        dict(scope={"units": ["u"], "actions": []}),
        dict(scope={"units": ["u"], "actions": ["move"]}),
        dict(scope={"units": ["u"], "actions": ["camera"]}),
        dict(scope={"units": ["u"], "actions": ["stop"], "role": "front"}),
        dict(scope={"units": ["u"], "actions": ["move"], "radius": True}),
        dict(scope={"units": ["nobody"], "actions": ["guard"]}),
        dict(do={"action": "guard", "units": ["u"]}),
        dict(options=[]),
        dict(scope=None),
        dict(intent=""),
        dict(uses=0),
        dict(when={}),
    ],
)
def test_scope_rejects_ambiguous_grant(lab, bad):
    with pytest.raises(ValueError):
        lab.submit(tasks=[{**mission(), **bad}])
    assert not lab.local.active and not lab.writes


def test_visible_relation_change_is_not_an_attack(lab):
    t = lab
    target = contact()
    target["relation"] = "enemy"
    t.submit(tasks=[mission(units=["u"], actions=["attack"], radius=10)])
    t.rt.publish(position(2, extra=[target, contact("maybe")]))
    q = t.local.pending.popleft()
    assert [v[1]["params"]["target"] for v in q.commands.values()] == ["e"]
    t.local.choose = lambda p: "A"
    t.local.resolve(q)
    t.driver.check = NS(read=lambda *_: position(2, 3, extra=[contact()]).world)
    t.rt.execute_one()
    assert not t.writes


def pair(tick, first, second, visible=True):
    b = news(tick, hp=first, hidden=not visible)
    v = dict(b.world["owned"][0], id="v", health=second, cell={"x": 2, "y": 3})
    b.world["owned"].append(v)
    b.world["entities"].append(deepcopy(v))
    return b


@pytest.mark.parametrize("mode", ("group", "affected"))
def test_subsets_respect_trigger_and_command_members(lab, mode):
    t = lab
    t.rt.publish(pair(2, 90, 90))
    task = mission(units=["u", "v"], actions=["guard", "move"], mode=mode, radius=3)
    task["when"] = {"event": "damage", "subjects": ["u", "v"]}
    t.submit(tasks=[task])
    t.rt.publish(pair(3, 90, 75))
    q = t.local.pending.popleft()
    units = ["u", "v"] if mode == "group" else ["v"]
    assert all(cmd["params"]["units"] == units for _, cmd, _ in q.commands.values())
    t.local.choose = lambda p: next(
        k for k, opt in p["options"].items() if opt["action"] == "guard"
    )
    t.local.resolve(q)
    t.rt.execute_one()
    assert t.writes == [("match", "order-group", dict(units=units, action="guard"))]


def test_multi_hit_ballot_has_no_unrelated_or_reappeared_members(lab):
    t = lab
    t.rt.publish(pair(2, 90, 90))
    task = mission(
        units=["u", "v"], actions=["guard", "move"], mode="affected", radius=3
    )
    task["when"] = {"event": "damage"}
    t.submit(tasks=[task])
    t.rt.publish(pair(3, 85, 75))
    q = t.local.pending.popleft()
    assert len(q.commands) <= 16 and {
        cmd["params"]["units"][0] for _, cmd, _ in q.commands.values()
    } == {"u", "v"}
    t.rt.publish(pair(4, 85, 75, visible=False))
    t.rt.publish(pair(5, 85, 75))
    t.local.choose = lambda p: next(
        k for k, opt in p["options"].items() if opt["units"] == ["u"]
    )
    t.local.resolve(q)
    assert outcome(t, "ignored")[-1]["reason"] == "invalid-scope"
    assert not t.rt.pending


def test_wrong_controller_cannot_issue_tasks(lab):
    with pytest.raises(ValueError):
        lab.submit("base", tasks=[mission()])
    assert not lab.local.active


def test_one_task_witnesses_another_end_condition(lab):
    t = lab
    task = mission(units=["u"], actions=["guard"])
    task.update(id="other", when={"event": "joined"}, until={"event": "contact"})
    t.submit(tasks=[mission(units=["u"], actions=["stop"]), task])
    t.rt.publish(news(2, hp=69))
    t.local.choose = lambda _: "A"
    t.local.resolve(t.local.pending.popleft())
    t.driver.check = NS(read=lambda *_: news(3, hp=69, extra=[contact()]).world)
    t.rt.execute_one()
    assert "other" not in t.local.active and len(t.writes) == 1
    assert outcome(t, "until")[0]["id"] == "other"


@pytest.mark.parametrize("stop", ("loss", "until"))
def test_preflight_only_termination_cannot_revive_permit(lab, stop):
    t = lab
    spec = mission(units=["u"], actions=["guard"])
    spec.update(uses=2, until={"event": "contact"})
    t.submit(tasks=[spec])
    t.rt.publish(news(2, hp=80))
    t.local.choose = lambda _: "A"
    t.local.resolve(t.local.pending.popleft())
    at_write = (
        news(3, owner=5) if stop == "loss" else news(3, hidden=True, extra=[contact()])
    )
    t.driver.check = NS(read=lambda *_: at_write.world)
    t.rt.execute_one()
    assert not t.writes
    t.rt.publish(news(4, hp=70))
    assert not t.local.pending and not t.local.active
    assert outcome(t, "lost-control" if stop == "loss" else "until")


def test_one_overloaded_event_does_not_cancel_a_task(lab):
    def big(i, hp, hp2):
        s = news(i, hp=hp)
        for k in ("entities", "owned"):
            s.world[k].extend(
                [dict(s.world[k][0], id=str(x), health=hp2) for x in range(6)]
            )
        return s

    t = lab
    t.rt.publish(big(2, 90, 90))
    task = mission(
        units=["u", *map(str, range(6))],
        actions=["stop", "scatter", "guard"],
        mode="affected",
    )
    task["when"] = {"event": "damage"}
    t.submit(tasks=[task])
    t.rt.publish(big(3, 80, 80))
    assert not t.local.pending and outcome(t, "ambiguous")
    t.rt.publish(big(4, 70, 80))
    assert t.local.pending and len(t.local.pending[0].commands) == 3


def test_preflight_drops_only_lost_members_for_affected(lab):
    t = lab
    t.rt.publish(pair(2, 90, 90))
    spec = mission(units=["u", "v"], actions=["guard"], mode="affected")
    spec.update(uses=3, when={"event": "damage"})
    t.submit(tasks=[spec])
    t.rt.publish(pair(3, 80, 90))
    t.local.choose = lambda _: "A"
    t.local.resolve(t.local.pending.popleft())
    t.driver.check = NS(read=lambda *_: news(4, hp=80).world)
    t.rt.execute_one()
    assert len(t.writes) == 1 and t.local.active["edge"].dropped == {1}
    t.rt.publish(pair(5, 80, 70))
    assert not t.local.pending


def test_scoped_tasks_in_a_non_rts_adapter(tmp_path):
    t = Table()
    t.facts = lambda s: dict(turn=s.tick)
    t.dispatch_plan = lambda *_: game_dispatch.Plan(
        frozenset(["piece"]), replaces=frozenset(["piece"])
    )
    calls = []

    def write(cmd, origin, now, ttl):
        assert ttl() > 0
        calls.append(cmd["params"])
        return {"status": "submitted"}

    t.execute_until = write
    adapter = NS(
        events={"change"},
        help="roll",
        scope_help="sides",
        bind_scope=lambda s, *args: [deepcopy(s)],
        owned=lambda *a: True,
        valid=lambda *a: True,
        expand_scope=lambda b, e, s, before: [
            dict(method="roll", params=dict(action="roll", die=s.tick))
        ],
        within_scope=lambda b, cmd, event, s: cmd["params"]["die"] <= b["sides"],
        project=lambda s, *a: {"turn": s.tick},
    )
    rt = Runtime(t, lambda *_: None)
    rt.publish(frame())
    fake = LocalChoice(1, "unused")
    def pick(scene, *_, **kw):
        menu = scene["可选操作"]
        return next(k for k, v in menu.items() if v == {"action": "roll", "die": 2})
    fake._pick = pick
    local = game_delegation.Delegation(fake.choose_authorized, adapter)
    crew = assemble(
        rt,
        toy(),
        {r: NS(thread=r) for r in toy().members},
        t,
        tmp_path,
        "",
        rt.log,
        event_driven=True,
        local_control=local,
    )
    try:
        left = crew.loops["left"]
        left.begin_cycle(rt.latest)
        left.observed_cursor = 0
        left.issue(
            dict(
                tasks=[
                    {**mission(sides=6), "when": {"test": {"path": ["turn"], "gte": 2}}}
                ]
            ),
            rt.latest,
        )
        rt.publish(frame(2))
        local.resolve(local.pending.popleft())
        assert rt.execute_one() and calls == [{"action": "roll", "die": 2}]
    finally:
        rt.close()
        crew.join()


def test_complete_actions_rotate_without_a_blind_verb_vote():
    options = {k: dict(action="move", cell=n) for n, k in enumerate("ABCDE")}
    options["F"] = dict(action="guard")
    ballots = authorization(dict(scope={"actions": ["move", "guard"]}, options=options))
    phases = []

    def choose(scene, instruction, grammar, choices):
        menu = scene["可选操作"]
        assert set(menu) == set(choices) and set(choices.values()) == set("ABCDEFXY")
        assert all(options[k] in menu.values() for k in options)
        key = next(k for k, v in menu.items() if v == options["B"])
        phases.append(key)
        return key

    assert ballots.balanced(choose) == "B" and len(set(phases)) == 2
    for letter in "ABCDEFGH":
        vote = ballots.balanced(lambda *_, k=letter: k)
        assert vote == "Y" and not vote.audit["agreement"]
    with pytest.raises(ValueError):
        ballots.balanced(lambda *_: "move")


@pytest.mark.parametrize("case", ["reader", "writer"])
def test_preflight_between_observations_preserves_end_edges(lab, case):
    t = lab
    t.rt.publish(news(2, extra=[contact()]))
    spec = mission(units=["u"], actions=["guard"])
    spec.update(until={"event": "contact"}, when={"event": "damage"})
    t.submit(
        tasks=[spec],
        steps=[dict(method="order-group", params=dict(action="stop", units=["u"]))] * 2,
    )
    t.driver.check = NS(read=lambda *_: news(3).world)
    t.rt.execute_one()
    if case == "writer":
        t.driver.check = NS(read=lambda *_: news(4, extra=[contact()]).world)
        t.rt.execute_one()
        assert not t.local.active
    t.rt.publish(news(5, hp=76, extra=[contact()]))
    assert not t.local.pending and not t.local.active and outcome(t, "until")


def test_native_review_does_not_use_an_older_observation(lab):
    t = lab
    t.submit(tasks=[mission(units=["u"], actions=["stop"])])
    t.rt.publish(news(2, hp=80))
    t.local.choose = lambda _: "A"
    t.local.resolve(t.local.pending.popleft())
    checks = []

    def write(*a, review):
        checks.extend([review(news(i, hp=80).world) for i in (9, 4)])
        return {"status": "not-sent"}

    t.driver._write = write
    t.rt.execute_one()
    assert checks == [True, False]


def test_only_evidence_after_final_native_review_can_verify_an_expectation(lab):
    t = lab
    spec = mission(units=["u"], actions=["guard"])
    spec.update(expect={"path": ["frame"], "gte": 4}, checkMs=1000)
    t.submit(tasks=[spec])
    t.rt.publish(news(2, hp=80))
    t.local.choose = lambda _: "A"
    t.local.resolve(t.local.pending.popleft())

    def write(*a, review):
        assert review(news(9, hp=80).world)
        return {"status": "submitted"}

    t.driver._write = write
    t.rt.execute_one()
    assert outcome(t, "receipt")[0]["receipt"]["checkedFrame"] == 9
    for i in (4, 9):
        t.rt.publish(news(i, hp=80))
        assert not t.local.checks.recent
    t.rt.publish(news(10, hp=80))
    assert t.local.checks.recent[-1]["result"] == "observed"

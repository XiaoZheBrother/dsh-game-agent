import pytest
from game_admission import Admission, Ticket
from game_advisor import parse_advice
from game_attention import Briefings
from game_campaign import Archive
from game_contingency import StrategyWatch
from game_mandate import Waypoints
from game_mission_course import CampaignGoals, MissionCourse
from game_tactical_memory import Comparisons, Tactics
from ra2_campaign import CampaignTools
from test_game_delegation import lab as lab  # noqa: PLC0414 - pytest fixture
from test_game_delegation import news
from test_game_mandate import cast, hostile
from test_game_mission import mission, outcome, position


def send(course, key, status, **opts):
    course.dispatch({"key": key, "status": "queued", "request": {"params": {"units": ["our"], **opts}}})
    course.dispatch({"key": key, "status": "closed", "receipt": {"status": status}})


def test_mission_keeps_disappeared_target_across_successful_orders_and_new_plans():
    c, goals = MissionCourse(), CampaignGoals()

    def see(tick, x, seen=False):
        c.observe(
            tick, {"unit": ("type", "enemy", 3, 9, tick)} if seen else {}, (), {"our": (x, 9)}, {"our": "b"}
        )

    def facts(tick):
        return goals.snapshot(c, tick, 2, tick, 900, ["b"], [], full=True)

    see(1, 1, True)
    goals.adopt(
        1,
        parse_advice('{"goal":"try","milestone":"check","trackTypes":["type"]}', course=True),
        facts(1)["totals"],
    )
    send(c, "1.1", "submitted", target="unit", action="interact")
    send(c, "2.1", "submitted", cell=[20, 9], action="retreat")
    see(2, 2)
    see(3, 13)
    goals.adopt(3, {"goal": "reconsider"}, facts(3)["totals"])
    see(4, 3)
    info = facts(4)
    case = info["unresolved"][0]
    assert case["issued"] == "1.1" and case["nextOrder"][0] == "2.1"
    assert case["turnedBack"] == 4 and case["best"] == [0, 4]
    assert info["stage"]["since"] == 1 and info["change"]["new"] == 0
    assert info["change"]["ordered"] == 2 and info["change"]["lost"] == 1
    assert info["resources"]["roster"] == [["b", 1, 0, 0, True]]
    assert not c.confirm_eliminated("unit", 4, None)
    assert not facts(3)
    see(5, 1, True)
    assert not facts(5)["unresolved"] and facts(5)["change"]["resighted"] == 1
    assert c.confirm_eliminated("unit", 5, "native-7")
    see(6, 1)
    assert not facts(6)["offscreen"] and facts(6)["change"]["eliminated"] == 1
    assert facts(6)["native"]["evidence"] == "native-7"


def test_later_identity_cannot_inherit_target_or_consume_future_receipt():
    c = MissionCourse()
    c.observe(1, {"u": ("a", "enemy", 2, 7, 1)}, (), {}, {})
    c.dispatch({"key": "n", "status": "queued", "request": {"params": {"target": "u"}}})
    c.observe(2, {"u": ("b", "enemy", 2, 7, 2)}, ("u",), {}, {})
    c.dispatch({"key": "n", "status": "closed", "receipt": {"status": "submitted", "checkedFrame": 4}})
    assert c.view(2) == {}
    c.observe(5, {}, (), {}, {})
    assert "attempt" not in c.view(5)["unresolved"][0]
    for bad in ('{"goal":"m","trackTypes":"x"}', '{"goal":"m","milestone":1}'):
        with pytest.raises(ValueError):
            parse_advice(bad, course=True)


@pytest.mark.parametrize("field", ["frame", "clickFrame"])
def test_actor_reuse_does_not_reach_past_team_order(field):
    c = MissionCourse()
    c.observe(10, {"e": ("x", "enemy", 6, 2, 10)}, (), {"our": (3, 2)}, {"our": "s"})

    def queue(key):
        c.dispatch(
            {"key": key, "status": "queued", "request": {"params": {"units": ["our"], "target": "e"}}}
        )

    queue("1")
    c.dispatch(
        {"key": "1", "status": "closed", "receipt": {"status": "submitted", "checkedFrame": 10, field: 14}}
    )
    c.observe(11, {}, (), {"our": (6, 2)}, {"our": "s"})
    assert not c.view(11)
    c.observe(15, {}, (), {"our": (2, 2)}, {"our": "s"})
    assert c.view(15)["unresolved"][0]["best"] == [4, 15]
    queue("2")
    c.observe(16, {}, (), {}, {})
    c.observe(17, {}, (), {"our": (6, 2)}, {"our": "s"})
    assert c.view(17)["unresolved"][0]["best"] == [4, 15]
    c.dispatch({"key": "2", "status": "closed", "receipt": {"status": "submitted"}})
    send(c, "3", "submitted", action="move")
    c.observe(18, {}, (), {"our": (6, 2)}, {"our": "s"})
    item = c.view(18)["unresolved"][0]
    assert "best" not in item and "nextOrder" not in item


def test_interrupted_replays_require_matching_session_receipt_and_batch_origin(monkeypatch):
    import ra2_tactical_memory as rm

    req = {"method": "order-group", "params": {"action": "move", "units": ["u"], "cell": {"x": 2, "y": 1}}}
    rows, events = [], []
    for k, start, end, observed in [("ok", 2, 3, 3), ("dup", 2, 3, 3), ("old", 0, 3, 3), ("back", 2, 3, 2)]:
        rows.extend(
            [
                {"key": k, "at": start, "origin": 1, "status": "queued", "request": req},
                {"key": k, "at": end, "status": "closed", "receipt": {"status": "not-sent"}},
            ]
        )
        events.append({"key": k, "kind": "receipt", "at": observed, "tick": 3, "status": "not-sent"})
    events.append(events[1])
    rows.append({"key": "2.1", "at": 3, "origin": 1, "status": "queued", "request": req})
    monkeypatch.setattr(
        rm, "read_stream", lambda _, name: {"events": events, "dispatch": rows}.get(name, [])
    )
    r = rm.Recorder(
        None,
        "g",
        [
            (4, "2.1/1", "move", 4, ["u"], None, (7, 1), False),
            (5, "3.1", "move", 5, ["u"], None, (3, 1), True),
        ],
        start={"frame": 1, "at": 1},
        ended=20,
        last=20,
    )
    for t in range(1, 8):
        r.sample(
            {"frame": t, "at": t},
            {
                "player": 1,
                "entities": {},
                "owned": {"u": {"type": "X", "owner": 1, "cell": {"x": t, "y": 1}}},
            },
            False,
        )
    rr = r.finish({"orders": [{"step": "2.1/1"}, {"step": "3.1"}]})
    assert [v["step"] for v in rr] == ["ok", "2.1/1", "3.1"]
    assert rr[1]["observed"] == 1 and rr[1]["end"] == "nextOrder"
    bound = r.finish({"orders": [{"step": "2.1/1"}, {"step": "3.1", "untracked": 1}]})
    assert [v["step"] for v in bound] == ["ok", "2.1/1"]
    assert bound[1]["end"] == "nextOrder"


def test_mid_turn_sighting_and_never_submitted_not_a_failed_tactic():
    log = Tactics()
    team = {"alpha": ("ship", (2, 3), 50)}
    other = {"bravo": ("boat", (9, 3), ("opponent", "boat"))}
    log.observe(1, 1, team, {})
    start = log.origin(["alpha"], "bravo")
    log.submit("1.1", 1, 1.1, "move", ["alpha"], None, (1, 2))
    log.observe(2, 3, team, other)
    log.observe(3, 6, team, {})
    log.submit(
        "0.1",
        7,
        3.1,
        "attack",
        ["alpha"],
        "bravo",
        None,
        status="not-sent",
        origin=start,
        interrupted="1.1",
    )
    log.observe(5, 12, {"alpha": ("ship", (1, 2), 37)}, other)
    go, interrupted = log.finish({"1.1"})
    assert interrupted["seenAt"] == 3 and interrupted["observed"] == 1
    assert interrupted["interruptedBy"] == "1.1" and interrupted["seenAgain"] == [12, 9, 3]
    assert "after" not in interrupted
    assert go["after"]["drop"] == 13 and go["after"]["bestMaxGap"] == 0
    assert "alpha" not in str(go) and "bravo" not in str(interrupted)


def test_immutable_tactical_supplement_is_profile_and_attempt_local(tmp_path):
    archive = Archive(tmp_path / "game.db", "mine")
    item = {"scope": "m", "session": "1", "version": 1, "started": 1, "ended": 2, "outcome": "defeat"}
    record = {
        "step": "5.1",
        "action": "move",
        "frame": 4,
        "formation": {"X": 1},
        "receipt": "not-sent",
        "fromCell": [4, 5],
    }
    archive.save(item)
    assert archive.add_tactics(item, [record])
    assert not archive.add_tactics(item, [record])
    with pytest.raises(ValueError):
        archive.add_tactics(item, [dict(record, frame=9)])
    with pytest.raises(ValueError):
        archive.add_tactics(dict(item, outcome="win"), [record])
    items = archive.load("m", "other", 5)
    cases, pin = archive.load_tactics(items)
    assert pin.keys() == {"1"}
    comp = Comparisons({k: item for k in cases}, cases)
    assert comp.select(kinds=["X"])[0]["result"] == "defeat"
    assert comp.offer("front", 6, ["X"], (3, 5)) and not comp.offer("front", 8, ["X"], (4, 6))
    assert not comp.select(kinds=["Y"])
    assert archive.load_tactics(items, pin={}) == ({}, {})
    assert Archive(archive.path, "separate").load_tactics(items) == ({}, {})
    with pytest.raises(ValueError):
        archive.load_tactics(items, pin={"1": "changed"})


def journey(*actions):
    return dict(
        mission(
            units=["u"],
            actions=list(actions or ["move"]),
            radius=15,
            visitRadius=1,
            destinations=[[5, 2], [13, 2]],
        ),
        when={"event": "opportunity"},
        uses=6,
    )


def test_waypoint_selection_not_implicit_and_no_reoffer_during_transit(lab):
    lab.submit(tasks=[journey()])
    lab.rt.publish(position(1, 2))
    cast(lab, "B")
    assert lab.writes[-1][2]["cell"] == {"x": 13, "y": 2}
    for n in range(3, 10):
        lab.rt.publish(position(n, n))
        assert not lab.local.pending
    assert not outcome(lab, "visited")
    lab.rt.publish(position(12, 10))
    assert len(lab.local.pending) == 1
    assert len(lab.local.pending[0].commands) == 1
    assert outcome(lab, "visited")[-1]["point"] == {"x": 13, "y": 2}
    cast(lab)
    assert lab.writes[-1][2]["cell"] == {"x": 5, "y": 2}
    lab.rt.publish(position(5, 11))
    assert not lab.local.active and len(lab.writes) == 2 and outcome(lab, "itinerary-end")


def test_waypoints_revoke_before_send_and_never_grant_attack(lab):
    lab.submit(tasks=[journey()])
    lab.rt.publish(position(1, 2, extra=[hostile()]))
    q = lab.local.pending[0]
    assert all(opt[1]["params"]["action"] == "move" for opt in q.commands.values())
    lab.submit(revoke=["edge"])
    cast(lab)
    assert not lab.writes and not outcome(lab, "visited")


def test_visits_cannot_stitch_different_frames_or_survive_a_changed_order():
    path = Waypoints(((1, 3), (8, 1)), 1)

    def dist(a, b):
        return max(abs(a[0] - b[0]), abs(a[1] - b[1]))

    assert not path.observe(9, {"m": (1, 3)}, dist)
    path.acknowledge("s", 10, ["m", "n"], (1, 3))
    for tick, roster in ((10, {"m": (1, 3), "n": (1, 3)}), (11, {"m": (1, 3)}), (12, {"n": (1, 3)})):
        assert not path.observe(tick, roster, dist)
    path.acknowledge("t", 12, ["n"], None)
    assert not path.observe(13, {"m": (1, 3), "n": (1, 3)}, dist)
    assert len(path.offered()) == 2


def test_direct_replacement_and_loss_retire_route_without_inferred_visit(lab):
    lab.submit(tasks=[journey()])
    lab.rt.publish(position(1, 2))
    cast(lab)
    lab.submit(
        steps=[
            {
                "method": "order-group",
                "params": {"action": "move", "units": ["u"], "cell": {"x": 9, "y": 2}},
            }
        ]
    )
    lab.rt.execute_one()
    lab.rt.publish(position(5, 3))
    assert not outcome(lab, "visited") and outcome(lab, "itinerary-interrupted")
    assert not lab.local.active


def test_attack_does_not_confirm_waypoint_and_movement_needs_consent(lab):
    plan = journey("move", "attack")
    lab.submit(tasks=[plan])
    lab.rt.publish(position(1, 2))
    cast(lab)
    lab.rt.publish(position(2, 3, extra=[hostile()]))
    assert [row[1]["params"]["action"] for row in lab.local.pending[0].commands.values()] == ["attack"]
    cast(lab)
    lab.rt.publish(position(3, 4))
    assert not outcome(lab, "visited")
    assert {cmd[1]["params"]["cell"]["x"] for cmd in lab.local.pending[0].commands.values()} == {5, 13}
    for radius in (-1, True, 15, 30):
        plan["scope"]["visitRadius"] = radius
        with pytest.raises(ValueError):
            lab.submit(tasks=[plan])


def test_explicit_continue_keeps_mandate_but_does_not_claim_old_arrival(lab):
    from test_game_handoff import preset

    plan = journey()
    plan["when"]["afterDirect"] = "continue"
    lab.submit(tasks=[plan, preset()])
    lab.rt.publish(position(1, 2))
    cast(lab)
    lab.rt.publish(news(3, hp=72))
    lab.rt.execute_one()
    assert lab.writes[-1][2] == preset()["do"]
    lab.rt.publish(position(5, 4))
    assert "edge" in lab.local.active and outcome(lab, "leg-superseded")
    assert not outcome(lab, "visited")


def test_base_keeps_a_later_identical_hud_warning():
    from types import SimpleNamespace as NS

    from game_attention import Watch

    r = NS(clock=lambda: 0, events=[])
    loop = NS(
        rt=r,
        role=NS(name="base", controls=True),
        tools=NS(merge_briefings=True),
        board=NS(roles=NS(primary="front")),
    )
    watch = Watch(loop)
    for index in (1, 2):
        r.events.append({"kind": "hud", "at": 60 * index, "index": index, "lines": [{"text": "warning"}]})
        assert watch._scan(None, index, index - 1, {}, set())["reason"] == "hud"


def test_urgent_parallel_controller_priority_does_not_release_observers_or_same_retry(lab):
    rt = lab.rt
    pool = Admission(rt, "model", None, {"hud"}, primary="field", urgent_for=CampaignTools.urgent_for)
    pool.waiters["intel"] = Ticket("intel", 1, len(rt.events), False)
    pool.waiters["base"] = Ticket("base", 1, len(rt.events), True)
    pool.retry("field")
    rt.emit("damage", kinds=["vehicle"])
    assert pool._head() is None
    rt.emit("damage", kinds=["building"])
    assert pool._head().name == "base"
    pool.retry("base")
    assert pool._head() is None
    pool.done("field")
    assert pool._head() is None


def test_strategic_group_receipts_defer_but_urgent_signal_or_failed_receipt_preempts(lab):
    rt = lab.rt
    w = StrategyWatch(rt, lab.actor.board.roles, CampaignTools, 90, True, group_seconds=30)
    rules = [{"event": "receipt"}, {"event": "damage"}]
    w.validate([], rules)

    def start():
        w.arm(rt.latest, len(rt.events), {"requestId": "1", "advice": {"reviewOn": rules}})

    def fact(kind, **event):
        rt.emit(kind, **event)
        w.observe(rt.latest)
        return w.due(rt.latest, take=True)[1]

    start()
    assert not fact("receipt", status="submitted")
    assert fact("damage", ids=["u"])["when"] == rules[1]
    start()
    assert not fact("receipt", status="confirmed")
    assert fact("receipt", status="not-sent")["when"] == rules[0]
    start()
    assert not fact("receipt", status="submitted")
    rt.publish(news(2, clock=45))
    w.observe(rt.latest)
    assert w.due(rt.latest, take=True)[1]["grouped"]
    rules[0]["immediate"] = True
    w.validate([], rules)
    start()
    assert fact("receipt", status="submitted")["when"]["immediate"]


def test_briefings_leave_explicit_watches_and_changed_facts_alone():
    b = Briefings()
    first = {"kind": "hud", "lines": [{"text": "目标：二"}]}
    assert not b.repeat(first, None, None, passive=True)
    assert not b.repeat(first, None, None)
    assert b.repeat({"kind": "hud", "lines": [{"text": "目标:二"}]}, None, None, passive=True)
    assert not b.repeat(first, None, None, explicit=True, passive=True)
    assert not b.repeat({"kind": "damage"}, None, None, passive=True)
    assert not b.repeat(first, None, None, passive=True)
    assert not b.repeat({"kind": "hud", "lines": [{"text": "目标：三"}]}, None, None)
    c = {"kind": "contact", "ids": ["e"]}

    def viewed(x):
        return b.repeat(c, position(1, extra=[hostile(x=x)]), CampaignTools.contact_key, passive=True)

    assert not viewed(5) and viewed(5) and not viewed(6)
    assert not b.repeat({"kind": "damage"}, None, None)
    assert not viewed(6)


def test_quiet_window_survives_goal_changes_and_idle_orders():
    g = CampaignGoals()
    for at, goal in enumerate(("first", "second", "third")):
        data = {"totals": {"new": 3, "ordered": at, "crossings": at + 1}}
        g.adopt(at, {"milestone": goal}, data["totals"])
        g.compare("field", at * 12, data)
    assert data["unchanged"]["new"] == [24, 2, 2]
    assert g.start == 2

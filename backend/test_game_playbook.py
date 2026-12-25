"""Reusable sequences run through the production owner, queue and writer with an inert sink."""

import threading

import pytest

from test_game_delegation import lab as lab
from test_game_delegation import news, permit
from test_game_mandate import battle, grant, hostile
from test_game_mission import outcome
from test_realtime_delivery import eventually


def at(x, uid="u"):
    return {"path": ["mine", uid, "x"], "eq": x}


def scene(t, x=1, *, cash=0, **kw):
    obs = news(t, **kw)
    for u in [*obs.world["owned"], *obs.world["entities"]]:
        if u["id"] == "u":
            u["cell"]["x"] = x
    obs.world["cash"] = cash
    return obs


def leg(x, uid="u", **edits):
    return dict(
        {
            "name": str(x),
            "do": dict(action="move", units=[uid], cell={"x": x, "y": 2}),
            "expect": at(x, uid),
            "checkMs": 5000,
        },
        **edits,
    )


def plan(*stages, **edits):
    return dict(
        dict(id="plan", intent="custom", lifetime="session", sequence=list(stages or [leg(2), leg(3)])),
        **edits,
    )


def state(t):
    return t.local.view()["active"][0]["sequenceState"]


def write(t, observation):
    t.rt.publish(observation)
    assert t.rt.execute_one()


def test_owner_can_chain_distinct_commands_on_evidence_not_on_queue_or_receipt(lab):
    t = lab
    t.local.choose = lambda _: pytest.fail("no deputy permission")
    assert "sequence" in t.actor.reply_format()
    assert all("sequence" not in m.reply_format() for m in t.crew.loops.values() if m is not t.actor)
    packet = plan(leg(2), leg(3), leg(4))
    t.submit(tasks=[packet])
    packet["sequence"][1]["do"]["cell"]["x"] = 999
    assert outcome(t, "armed")[-1]["scope"]["sequence"][1]["do"]["cell"]["x"] == 3
    write(t, scene(2))
    assert state(t)["state"] == "verifying" and state(t)["next"] == "3"
    for tick in (2, 3, 4):
        # Neither an equal tick nor a newer observation without evidence is enough.
        t.rt.publish(scene(tick, 2 if tick == 2 else 1))
        assert not t.rt.execute_one()
    write(t, scene(5, 2))
    write(t, scene(6, 3))
    t.rt.publish(scene(7, 4))
    assert not t.local.active and not t.rt.execute_one()
    assert [w[2]["cell"]["x"] for w in t.writes] == [2, 3, 4]
    assert [r["frame"] for r in outcome(t, "stage-observed")] == [5, 6, 7]
    assert len(outcome(t, "plan-complete")) == 1
    assert [r["stage"] for r in outcome(t, "receipt")] == ["2", "3", "4"]


def test_scoped_model_only_receives_its_stage_then_local_owner_recovers(lab):
    t = lab
    g = grant()
    delegated = dict(
        name="second",
        intent="my envelope",
        when=g["when"],
        scope=g["scope"],
        expect=dict(count="seen", eq=0),
        checkMs=3000,
    )
    t.submit(tasks=[plan(leg(2), delegated, leg(4))])
    write(t, scene(2))
    assert not t.local.pending
    t.rt.publish(scene(3, 2, extra=[hostile()]))
    assert not t.rt.pending and len(t.local.pending) == 1
    calls = []
    t.local.choose = lambda packet: calls.append(packet) or "A"
    t.local.resolve(t.local.pending.popleft())
    assert t.rt.execute_one()
    assert [o["action"] for o in calls[0]["options"].values()] == ["attack"]
    assert calls[0]["intent"] == "my envelope" and calls[0]["scope"]["units"] == ["u"]
    t.rt.publish(scene(4, 2, extra=[hostile()]))
    assert not t.rt.execute_one()
    write(t, scene(5, 2))
    assert [w[2]["action"] for w in t.writes] == ["move", "attack", "move"]
    assert len(calls) == 1


@pytest.mark.parametrize("choice", ["X", "Y", "?", None])
def test_no_order_never_authorizes_a_fallback(lab, choice):
    t = lab
    delegated = dict(name="choice", options=permit()["options"], expect=at(3), checkMs=1000)
    t.submit(tasks=[plan(delegated, leg(5))])
    t.rt.publish(scene(2))
    t.local.choose = lambda _: choice
    t.local.resolve(t.local.pending.popleft())
    t.rt.publish(scene(3, 3))
    assert not t.local.active and not t.rt.pending and not t.writes


@pytest.mark.parametrize("status", ["not-sent", "unknown", "rejected"])
def test_rejection_or_missing_ack_is_not_an_execution(lab, status):
    t = lab
    t.submit(tasks=[plan()])
    t.driver._write = lambda *a, **kw: {"status": status}
    write(t, scene(2))
    t.rt.publish(scene(3, 2))
    assert not t.local.active and not t.rt.pending and not outcome(t, "stage-observed")
    assert outcome(t, "plan-stopped")


@pytest.mark.parametrize("missing", [False, True])
def test_expiration_hands_back_even_when_evidence_is_missing(lab, missing):
    t = lab
    t.submit(tasks=[plan(leg(2, expect=dict(path=["cash"], gt=2)), leg(4))])
    write(t, scene(2))
    t.rt.publish(news(3) if missing else scene(3))
    t.clock[0] = 16.0
    t.rt.publish(scene(4, cash=40, clock=16.0))
    assert not t.local.active and not t.rt.pending
    result = "unknown" if missing else "not-observed"
    assert outcome(t, result) and any(
        e["kind"] == "local-return" and e["status"] == result for e in t.rt.events
    )


@pytest.mark.parametrize("mode", ["replace", "withdraw", "direct", "viewer", "deadline", "until"])
def test_queued_authority_is_preempted_as_a_unit(lab, mode):
    t = lab
    spec = plan(until=dict(test=dict(path=["cash"], gt=50)))
    spec.pop("lifetime")
    t.submit(tasks=[dict(spec, durationMs=1000)])
    t.rt.publish(scene(2))
    assert t.rt.pending
    if mode == "replace":
        t.submit(tasks=[plan(leg(6))])
    elif mode == "withdraw":
        t.submit(revoke=["plan"])
    elif mode == "direct":
        t.submit(steps=[{"method": "order-group", "params": dict(action="guard", units=["u"])}])
    elif mode == "viewer":
        t.rt.priority_input({"id": "opt-out", "text": "接管"})
    elif mode == "deadline":
        t.clock[0] = 12.0
    t.rt.publish(scene(3, cash=70 if mode == "until" else 0, clock=t.clock[0]))
    if mode in ("replace", "direct"):
        assert t.rt.execute_one()
        assert t.writes[-1][2] == (leg(6)["do"] if mode == "replace" else dict(action="guard", units=["u"]))
    else:
        assert not t.local.active and not t.writes and not t.rt.execute_one()
    assert not outcome(t, "plan-complete")


def test_replacement_during_local_inference_cannot_affect_new_plan(lab):
    t = lab
    started, release = threading.Event(), threading.Event()

    def choose(_):
        started.set()
        release.wait(3)
        return "A"

    t.local.choose = choose
    t.local.start()
    delegated = dict(name="vote", options=permit()["options"], expect=at(9), checkMs=2500)
    t.submit(tasks=[plan(delegated, leg(5))])
    t.rt.publish(scene(2))
    assert started.wait(1)
    try:
        t.submit(tasks=[plan(leg(4))])
        write(t, scene(3))
    finally:
        release.set()
    eventually(lambda: bool(outcome(t, "ignored")))
    assert state(t)["name"] == "4"
    assert [w[2] for w in t.writes] == [leg(4)["do"]]
    assert not t.rt.execute_one()


def test_future_actor_loss_is_irreversible_even_on_native_only_view(lab):
    t = lab
    t.rt.publish(battle(2))
    other = next(u["id"] for u in t.rt.latest.world["owned"] if u["id"] != "u")
    t.submit(tasks=[plan(leg(2), leg(4, other))])
    t.rt.publish(battle(3))
    t.driver.check.read = lambda *_: news(4).world
    t.rt.execute_one()
    t.rt.publish(battle(5))
    assert not t.writes and not t.rt.pending and not t.local.active


@pytest.mark.parametrize("edge", ["preexisting", "native", "interrupted", "gap"])
def test_proof_must_be_new_and_attributable(lab, edge):
    t = lab
    t.submit(tasks=[plan()])
    t.rt.publish(scene(2, 2 if edge == "preexisting" else 1))
    if edge == "native":
        t.driver.check.read = lambda *_: scene(3, 2).world
    t.rt.execute_one()
    if edge == "interrupted":
        t.submit(steps=[{"method": "order-group", "params": dict(action="guard", units=["u"])}])
        t.rt.execute_one()
    if edge == "gap":
        t.rt.publish(scene(3, owner=2))
    t.rt.publish(scene(4, 2))
    assert not t.local.active and not t.rt.pending and not outcome(t, "stage-observed")
    assert not any(w[2] == leg(3)["do"] for w in t.writes)


@pytest.mark.parametrize(
    "error",
    [
        "bad-last",
        "no-evidence",
        "ambiguous",
        "duplicate",
        "conflict",
        "owner",
        "unbounded",
        "no-capability",
        "wrong-trigger",
    ],
)
def test_invalid_or_nonowner_plan_cannot_remove_valid_earlier_grant(lab, error):
    t = lab
    t.submit(tasks=[plan()])
    old = t.local.active["plan"]
    s = plan()
    if error == "bad-last":
        s["sequence"][-1]["do"]["units"] = ["unknown"]
    if error == "no-evidence":
        del s["sequence"][0]["expect"]
    if error == "ambiguous":
        s["sequence"][1]["options"] = permit()["options"]
    if error == "duplicate":
        s["sequence"][1]["name"] = "2"
    if error == "conflict":
        s["id"] = "overlap"
    if error == "unbounded":
        del s["lifetime"]
    if error == "no-capability":
        t.local.adapter.plan_claims = None
    if error == "wrong-trigger":
        s["sequence"][0]["when"] = {"event": "local-return"}
    with pytest.raises(ValueError):
        t.submit(role="base" if error == "owner" else "front", tasks=[s])
    assert t.local.active == {"plan": old} and not t.rt.pending


def test_wait_until_relevant_before_looking_for_a_result(lab):
    t = lab
    g = grant()
    delegated = dict(
        name="branch", when=g["when"], scope=g["scope"], expect={"count": "seen", "eq": 0}, checkMs=500
    )
    t.submit(tasks=[plan(delegated)])
    t.rt.publish(scene(2))
    assert not t.local.pending and t.local.active
    t.rt.publish(scene(3, extra=[hostile()]))
    assert len(t.local.pending) == 1
    t.local.resolve(t.local.pending.popleft())
    assert not t.writes


def test_early_evidence_during_ballot_and_autonomy_limits_do_not_leak_writes(lab):
    t = lab
    g = grant()
    branch = dict(
        name="branch", when=g["when"], scope=g["scope"], expect={"path": ["cash"], "gte": 3}, checkMs=500
    )
    t.local.choose = lambda _: "A"
    t.submit(tasks=[plan(dict(branch, autonomy={"maxChoices": 0}), leg(9))])
    t.rt.publish(scene(2, extra=[hostile()]))
    t.local.resolve(t.local.pending.popleft())
    assert outcome(t, "consult") and not t.local.active and not t.rt.execute_one()
    t.submit(tasks=[plan(branch, leg(9))])
    t.rt.publish(scene(3, extra=[hostile()]))
    vote = t.local.pending.popleft()
    t.rt.publish(scene(4, extra=[hostile()], cash=10))
    t.local.resolve(vote)
    assert not t.writes and not t.local.active and not t.rt.pending


def test_active_child_has_its_own_event_window(lab):
    t = lab
    t.submit(tasks=[plan(leg(2), leg(3, when={"event": "damage", "subject": "u"}))])
    write(t, scene(2))
    t.rt.publish(scene(3, 2, hp=80))
    assert state(t)["name"] == "3" and not t.rt.execute_one()
    write(t, scene(4, 2, hp=79))
    assert t.writes[-1][2] == leg(3)["do"]


def test_new_direct_command_on_a_later_member_also_cancels_the_current_link(lab):
    t = lab
    t.rt.publish(battle(2))
    other = next(u["id"] for u in t.rt.latest.world["owned"] if u["id"] != "u")
    t.submit(tasks=[plan(leg(2), leg(4, other))])
    t.rt.publish(battle(3))
    assert t.rt.pending
    t.submit(steps=[{"method": "order-group", "params": dict(action="guard", units=[other])}])
    assert not t.local.active and t.rt.execute_one()
    assert len(t.writes) == 1 and t.writes[0][2]["units"] == [other]


@pytest.mark.parametrize("lost", [True, False])
def test_next_escort_cannot_forget_disappearance_or_separation_before_its_turn(lab, lost):
    from test_game_formation import a, b, c, escort, scene as group, unit

    t = lab
    t.rt.publish(group(2, a, b, c))
    branch = dict(
        name="escort",
        when=grant()["when"],
        scope=escort(apartActions=[]),
        expect={"path": ["cash"], "gt": 0},
        checkMs=2000,
    )
    t.submit(tasks=[plan(leg(4, "c"), branch)])
    write(t, group(3, a, b, c))
    t.rt.publish(group(4, a, c) if lost else group(4, a, unit("b", 10), c))
    t.rt.publish(group(5, a, unit("b", 4), unit("c", 4), targets=[hostile()]))
    assert not t.local.pending and len(t.writes) == 1
    t.rt.publish(group(6, a, b, unit("c", 4), targets=[hostile()]))
    assert bool(t.local.pending) is not lost


def test_revoked_or_renewed_plan_rejects_stale_edits_even_after_its_slot_is_freed(lab):
    t = lab
    start, cursor = t.rt.snapshot()
    t.submit(tasks=[plan()])
    old = t.actor.step
    t.submit(revoke=["plan"])
    with pytest.raises(ValueError, match="stale"):
        t.local.update(t.actor.role, {"tasks": [plan()]}, start, old, cursor)
    assert not t.local.active
    t.submit(revoke=["*"], tasks=[plan(leg(9))])
    with pytest.raises(ValueError, match="stale"):
        t.local.update(t.actor.role, {"revoke": ["*"]}, start, old, cursor)
    write(t, scene(2))
    assert t.writes[0][2] == leg(9)["do"]


@pytest.mark.parametrize("lost", [True, False])
def test_late_sample_cannot_restore_a_future_escort_after_a_more_recent_writer_read(lab, lost):
    from test_game_formation import a, b, c, escort, scene as group, unit

    t = lab
    t.rt.publish(group(2, a, b, c))
    branch = dict(
        name="escort",
        when=grant()["when"],
        scope=escort(apartActions=[]),
        expect={"path": ["cash"], "gt": 0},
        checkMs=2000,
    )
    t.submit(tasks=[plan(leg(4, "c"), branch)])
    t.driver.check.read = lambda *_: group(5, a, unit("b", 10), c).world
    write(t, group(3, a, b, c))
    t.rt.publish(group(4, a, c) if lost else group(4, a, b, c))
    t.driver.check.read = lambda *_: t.rt.latest.world
    t.rt.publish(group(6, a, unit("b", 4), unit("c", 4), targets=[hostile()]))
    assert not t.local.pending
    t.rt.publish(group(7, a, b, unit("c", 4), targets=[hostile()]))
    assert bool(t.local.pending) is not lost


def scoped_stage(scope):
    return dict(
        name="local", when=grant()["when"], scope=scope, expect=dict(count="seen", eq=0), checkMs=3000
    )


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("case", ["single", "partial", "separation", "later-regroup"])
def test_late_observation_can_restrict_but_never_reactivate_an_escort(lab, active, case):
    from test_game_formation import a, b, c, escort, scene as group, unit

    t = lab
    extra = [unit("d", 13)] if case == "partial" else []
    peers = ["b", "d"] if extra else ["b"]
    branch = scoped_stage(escort(peers=peers, apartActions=[]))
    t.rt.publish(group(2, a, b, c, *extra))
    t.submit(tasks=[plan(branch) if active else plan(leg(4, "c"), branch)])
    if active:
        t.submit(steps=[dict(method="order-group", params=dict(action="guard", units=["c"]))])
    near = unit("b", 4)
    latest = b if case == "later-regroup" else near
    t.driver.check.read = lambda *_: group(5, a, latest, c, *extra).world
    write(t, group(3, a, b, c, *extra))
    late = [] if case in ("single", "partial") else [unit("b", 10)]
    t.rt.publish(group(4, a, *late, c, *extra))
    t.driver.check.read = lambda *_: t.rt.latest.world
    t.rt.publish(group(6, a, near, unit("c", 4), *extra, targets=[hostile()]))
    assert bool(t.local.pending) is (case == "later-regroup")
    t.rt.publish(group(7, a, b, unit("c", 4), *extra, targets=[hostile()]))
    assert bool(t.local.pending) is (case in ("separation", "later-regroup"))


@pytest.mark.parametrize("active", [True, False])
def test_late_roster_break_discards_distances_computed_with_the_missing_nearest_peer(lab, active):
    from test_game_formation import a, b, c, escort, scene as group, unit

    t = lab
    branch = scoped_stage(escort(peers=["b", "d"], apartActions=[]))
    d = unit("d", 3)
    t.rt.publish(group(2, a, b, c, d))
    t.submit(tasks=[plan(branch) if active else plan(leg(4, "c"), branch)])
    if active:
        t.submit(steps=[dict(method="order-group", params=dict(action="guard", units=["c"]))])
    t.driver.check.read = lambda *_: group(5, a, b, c, unit("d", 10)).world
    write(t, group(3, a, b, c, d))
    t.rt.publish(group(4, a, c, d))
    t.driver.check.read = lambda *_: t.rt.latest.world
    t.rt.publish(group(6, a, b, unit("c", 4), unit("d", 4), targets=[hostile()]))
    assert not t.local.pending
    t.rt.publish(group(7, a, b, unit("c", 4), d, targets=[hostile()]))
    assert len(t.local.pending) == 1
    assert t.local.pending[0].scope["cohesion"]["peers"] == ["d"]


def test_newer_regroup_cannot_rescue_a_vote_started_before_late_separation(lab):
    from test_game_formation import a, b, c, escort, scene as group, unit

    t = lab
    t.rt.publish(group(2, a, b, c))
    t.submit(tasks=[plan(scoped_stage(escort(apartActions=[])))])
    t.submit(steps=[dict(method="order-group", params=dict(action="guard", units=["c"]))])
    t.driver.check.read = lambda *_: group(5, a, b, c, targets=[hostile()]).world
    write(t, group(3, a, b, c, targets=[hostile()]))
    ballot = t.local.pending.popleft()
    t.rt.publish(group(4, a, unit("b", 10), c, targets=[hostile()]))
    t.driver.check.read = lambda *_: t.rt.latest.world
    t.rt.publish(group(6, a, unit("b", 4), c, targets=[hostile()]))
    t.local.choose = lambda _: "A"
    t.local.resolve(ballot)
    assert not t.rt.execute_one()
    assert [w[2]["action"] for w in t.writes] == ["guard"]


@pytest.mark.parametrize("step", ["do", "options"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_target_visibility_is_required_through_submission_but_not_for_proof_of_leaving_view(
    lab, step, when
):
    t = lab
    t.rt.publish(scene(2, extra=[hostile()]))
    cmd = dict(action="attack", units=["u"], target="e")
    action = {step: cmd if step == "do" else [cmd]}
    t.submit(
        tasks=[plan(dict(name="visible", expect=dict(count="seen", eq=0), checkMs=3000, **action), leg(4))]
    )
    t.rt.publish(scene(3, extra=[hostile()]))
    if step == "options":
        t.local.choose = lambda _: "A"
        t.local.resolve(t.local.pending.popleft())
    if when == "before":
        t.driver.check.read = lambda *_: scene(4).world
    t.rt.execute_one()
    t.rt.publish(scene(5))
    assert bool(t.rt.pending) is (when == "after")
    assert bool(outcome(t, "stage-observed")) is (when == "after")
    assert bool(t.writes) is (when == "after")


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("minimum", [2, 3])
def test_stage_respects_the_original_roster_quorum_without_readmission(lab, active, minimum):
    from test_game_formation import a, b, c, fire, scene as group, unit
    from test_game_mandate import cast

    t = lab
    d = unit("d", 2)
    t.rt.publish(group(2, a, b, c, d))
    branch = scoped_stage(fire(minMembers=minimum))
    t.submit(tasks=[plan(branch) if active else plan(leg(4, "d"), branch)])
    t.rt.publish(group(3, a, b, c, d))
    if not active:
        assert t.rt.execute_one()
    t.rt.publish(group(4, b, c, d))
    t.rt.publish(group(5, a, b, c, unit("d", 4), targets=[hostile()]))
    if minimum == 2:
        cast(t)
        assert t.writes[-1][2]["units"] == ["b", "c"]
    else:
        assert not t.local.active and not t.local.pending


def test_prior_receipt_after_new_queue_vetoes_a_different_first_member_without_another_sample(lab):
    from test_game_formation import a, b, c, scene as group

    t = lab
    t.rt.publish(group(2, a, b, c))
    t.submit(tasks=[plan(leg(6, "a"))])
    original = t.driver._write

    def sink(*args, **kw):
        result = original(*args, **kw)
        assert result["status"] == "submitted"
        t.submit(tasks=[plan(leg(4, "c"), leg(5, "a"))])
        t.rt.publish(group(4, a, b, c))
        assert t.rt.pending
        return dict(result, frame=4)

    t.driver._write = sink
    write(t, group(3, a, b, c))
    t.driver._write = original
    t.rt.execute_one()
    assert [w[2] for w in t.writes] == [leg(6, "a")["do"]]
    assert not t.local.active and not t.rt.pending


def test_new_step_cannot_overwrite_an_unseen_receipt_of_an_earlier_sequence(lab):
    t = lab
    t.submit(tasks=[plan()])
    obs, cursor = t.rt.snapshot()
    t.actor.begin_cycle(obs)
    step = t.actor.step
    write(t, scene(2))
    with pytest.raises(ValueError, match="newer reaction"):
        t.local.update(t.actor.role, {"tasks": [plan(leg(9))]}, obs, step, cursor)
    assert state(t)["name"] == "2"
    t.submit(tasks=[plan(leg(9))])
    write(t, scene(3))
    assert t.writes[-1][2] == leg(9)["do"]


@pytest.mark.parametrize(
    "mode", ["decline", "focus", "denied", "lost", "withdraw", "hidden", "later-loss", "tamper"]
)
def test_only_an_explicit_one_subject_travel_permit_may_reacquire_an_actor(lab, mode):
    t = lab
    t.submit(tasks=[plan(leg(2, locate=mode != "decline"), leg(4))])
    t.rt.publish(scene(2, hidden=True))
    observed = [t.rt.latest]
    t.driver.check.read = lambda *_: observed[-1].world
    calls = []

    def sink(session, method, params, remaining, *, review=None):
        calls.append(method)
        if method == "look":
            assert params == {"cell": {"x": 1, "y": 2}}
            if mode == "withdraw":
                t.submit(revoke=["plan"])
            observed.append(scene(3, hidden=mode == "hidden", owner=2 if mode == "lost" else 1))
            return dict(status="rejected" if mode == "denied" else "confirmed", frame=3)
        if not review(observed[-1].world):
            return {"status": "not-sent"}
        if mode == "later-loss":
            t.rt.publish(scene(4, hidden=True))
            assert remaining() <= 0
            return {"status": "not-sent"}
        assert method == "order-group" and params == leg(2)["do"] and mode == "focus"
        return dict(status="submitted", frame=3)

    t.driver._write = sink
    if mode == "tamper":
        t.rt.pending[0].request["params"]["cell"]["y"] = 5
    t.rt.execute_one()
    if mode == "focus":
        assert calls == ["look", "order-group"] and state(t)["state"] == "verifying"
        t.rt.publish(scene(4, 2))
        assert len(t.rt.pending) == 1
    else:
        if mode in ("decline", "tamper"):
            assert calls == []
        assert not t.local.active and not t.rt.pending and not outcome(t, "stage-observed")


@pytest.mark.parametrize(
    "extra",
    [
        dict(locate="true"),
        dict(do={"action": "guard", "units": ["u"]}, locate=True),
        dict(options=permit()["options"], locate=True),
    ],
)
def test_locate_is_not_a_general_camera_grant(lab, extra):
    s = leg(2, **extra)
    if "options" in s:
        del s["do"]
    with pytest.raises(ValueError, match="locate"):
        lab.submit(tasks=[plan(s)])
    assert not lab.local.active


def test_another_adapter_uses_its_own_facts_actions_and_control_keys(tmp_path):
    from types import SimpleNamespace

    from game_dispatch import Plan
    from game_delegation import Delegation
    from game_crew import assemble
    from game_realtime import Runtime
    from test_game_crew import toy
    from test_realtime_delivery import Table, frame

    commands = []
    votes = []
    piece = frozenset(["die"])
    table = Table()
    table.facts = lambda s: dict(turn=s.tick)
    table.dispatch_plan = lambda *_: Plan(piece, replaces=piece)

    def send(cmd, origin, latest, remaining):
        assert remaining() > 0
        commands.append(cmd["params"]["die"])
        return dict(status="submitted")

    table.execute_until = send
    adapter = SimpleNamespace(
        help="roll",
        events={"change"},
        continuous=(),
        bind=lambda opt, *_: opt,
        owned=lambda *_: True,
        valid=lambda *_: True,
        expand=lambda opt, *_: [dict(method="roll", params=opt)],
        plan_claims=lambda _: piece,
        project=lambda s, *_: dict(turn=s.tick),
    )
    rt = Runtime(table, lambda *_: None)
    rt.publish(frame())
    control = Delegation(lambda packet: votes.append(packet) or "B", adapter)
    team = toy()
    crew = assemble(
        rt,
        team,
        {r: SimpleNamespace(thread=r) for r in team.members},
        table,
        tmp_path,
        "",
        rt.log,
        event_driven=True,
        local_control=control,
    )
    try:
        actor = crew.loops["left"]
        obs, actor.observed_cursor = rt.snapshot()
        actor.begin_cycle(obs)
        first = dict(name="one", do=dict(die="green"), expect=dict(path=["turn"], gte=3), checkMs=5000)
        second = dict(
            name="two",
            options=[dict(die="red"), dict(die="blue")],
            expect=dict(path=["turn"], gte=4),
            checkMs=5000,
        )
        actor.issue(dict(tasks=[plan(first, second)]), obs)
        rt.publish(frame(2))
        assert rt.execute_one() and commands == ["green"] and not votes
        rt.publish(frame(3))
        control.resolve(control.pending.popleft())
        assert rt.execute_one() and commands == ["green", "blue"] and len(votes) == 1
        rt.publish(frame(4))
        assert not control.active
        assert control.view()["recent"][-1]["status"] == "plan-complete"
    finally:
        rt.close()
        crew.join()

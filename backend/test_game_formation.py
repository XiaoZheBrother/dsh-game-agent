"""Owner-published mandates run through the real controller and an isolated writer."""
from copy import deepcopy

import pytest

from test_game_delegation import lab as lab, news
from test_game_mandate import hostile, cast
from test_game_mission import mission, outcome


def order(scope, grant="team", **opts):
    spec = mission(**scope)
    return {**spec, "id": grant, "when": {"event": "opportunity"}, "uses": 4, **opts}


def unit(uid, x, model="Unit", **opts):
    return {**news(1).world["owned"][0], "id": uid, "type": model, "cell": {"x": x, "y": 3}, **opts}


def scene(tick, *actors, hidden=(), targets=()):
    s = news(tick)
    s.world["owned"] = deepcopy(list(actors))
    s.world["entities"] = deepcopy([r for r in actors if r["id"] not in hidden] + list(targets))
    return s


def fire(**fields):
    return dict(units=["a", "b", "c"], actions=["attack"], radius=8) | fields


def escort(**opts):
    link = dict(peers=["b"], maxGap=4, resumeGap=2, apartActions=["guard"])
    return dict(units=["a"], actions=["attack", "guard"], radius=12, escort={**link, **opts})


def draft(**opts):
    selector = dict(types=["Unit"], limit=2, center={"x": 2, "y": 3}, radius=2)
    return dict(reinforcements={**selector, **opts}, actions=["move"], radius=20,
                destinations=[{"x": 12, "y": 3}])


a, b, c = unit("a", 1), unit("b", 2), unit("c", 3)


def test_opted_in_quorum_preserves_original_survivors_not_substitutes(lab):
    t = lab
    t.rt.publish(scene(2, a, b, c))
    t.submit(tasks=[order(fire(minMembers=2))])
    t.rt.publish(scene(3, a, b, c, targets=[hostile()]))
    # The previous three-member ballot must never be silently rewritten to two.
    t.rt.publish(scene(4, b, c, hidden=["b"], targets=[hostile()]))
    t.local.resolve(t.local.pending.popleft())
    assert not t.writes and not t.local.pending
    t.rt.publish(scene(5, a, b, c, targets=[hostile()]))
    cast(t)
    assert t.writes[-1][2]["units"] == ["b", "c"]
    view = t.local.view()["active"][0]
    assert view["scope"]["units"] == ["b", "c"] and view["leftUses"] == 3
    assert outcome(t, "scope-reduced")[0]["removed"] == ["a"]
    t.rt.publish(scene(6, a, c))
    assert not t.local.active and outcome(t, "lost-control")


def test_contact_during_separation_restricts_live_ballot_until_regroup(lab):
    t = lab
    t.rt.publish(scene(2, a, b))
    t.submit(tasks=[order(escort())])
    t.rt.publish(scene(3, a, b, targets=[hostile()]))
    t.local.choose = lambda packet: "A"
    t.local.resolve(t.local.pending.popleft())
    t.rt.publish(scene(4, a, unit("b", 6), targets=[hostile()]))
    t.rt.execute_one()
    assert not t.writes
    t.rt.publish(scene(5, a, unit("b", 4), targets=[hostile()]))
    cast(t)
    assert t.writes[-1][2] == {"action": "guard", "units": ["a"]}
    assert outcome(t, "selected")[-1]["packet"]["scope"]["cohesion"]["state"] == "apart"
    t.rt.publish(scene(6, a, unit("b", 4), targets=[hostile()]))
    assert not t.local.pending
    t.rt.publish(scene(7, a, unit("b", 3), targets=[hostile()]))
    cast(t)
    assert t.writes[-1][2]["action"] == "attack"


def test_arrivals_are_future_only_visible_by_default_and_dispatched_once(lab):
    t = lab
    t.rt.publish(scene(2, a))
    t.submit(tasks=[order(draft())])
    t.rt.publish(scene(3, a, b, hidden=["b"]))
    info = t.local.view()["active"][0]["scope"]
    assert info["units"] == ["b"] and info["intake"]["awaitingView"] == ["b"]
    assert not t.local.pending and not t.writes
    t.rt.publish(scene(4, a, b))
    cast(t)
    assert t.writes[-1][2]["units"] == ["b"]
    t.rt.publish(scene(5, a, b, c))
    cast(t)
    assert [w[2]["units"] for w in t.writes] == [["b"], ["c"]]
    assert not t.local.active
    assert [r["status"] for r in outcome(t, "receipt")] == ["receipt"] * 2


@pytest.mark.parametrize("hidden", [True, False])
def test_member_disappearing_after_final_review_withdraws_even_if_locate_was_allowed(lab, hidden):
    t = lab
    t.rt.publish(scene(2, a))
    t.submit(tasks=[order(draft(locate=True))])
    t.rt.publish(scene(3, a, b, hidden=["b"] if hidden else []))
    view = [t.rt.latest.world]
    t.driver.check.read = lambda *_: view[0]
    stopped = []
    t.driver.withdraw_current = lambda: stopped.append(t.rt.active.key)

    def write(session, method, params, remaining, *, review=None):
        if method == "look":
            view[0] = scene(4, a, b).world
            return {"status": "confirmed", "frame": 4}
        if not review(view[0]) or remaining() <= 0:
            return {"status": "not-sent"}
        t.rt.publish(scene(5, a, b, hidden=["b"]))
        if remaining() > 0:
            t.writes.append(params)
        return {"status": "not-sent" if stopped else "submitted"}

    t.driver._write = write
    cast(t)
    assert stopped and not t.writes
    assert "entity:b" not in t.rt.last_change


@pytest.mark.parametrize("timing", ["vote", "queue", "submitted", "declined"])
def test_refresh_only_a_displaced_unwritten_rally_never_a_success_or_pass(lab, timing):
    t = lab
    t.rt.publish(scene(2, a, b))
    actions = ["move"] if timing == "submitted" else ["guard", "move"]
    s = dict(escort(apartActions=actions, rally=True), actions=actions)
    t.submit(tasks=[order(s, uses=1 if timing in ("queue", "vote") else 3)])
    t.rt.publish(scene(3, a, unit("b", 7)))
    q = t.local.pending.popleft()
    choice = next(k for k, (_, cmd, _) in q.commands.items() if cmd["params"]["action"] == "move")
    t.local.choose = lambda packet: "X" if timing == "declined" else choice
    changed = scene(4, a, unit("b", 8))
    if timing in ("vote", "declined"):
        t.rt.publish(changed)
        t.local.resolve(q)
    elif timing == "queue":
        t.local.resolve(q)
        t.rt.publish(changed)
    else:
        def write(session, method, params, remaining, *, review=None):
            if not review(t.rt.latest.world):
                return {"status": "not-sent"}
            t.writes.append(params)
            t.rt.publish(changed)
            return {"status": "submitted", "frame": 3}

        t.driver._write = write
        t.local.resolve(q)
        t.rt.execute_one()
    for tick in range(5, 10):
        t.rt.publish(scene(tick, a, unit("b", 8)))
    if timing in ("vote", "queue"):
        assert not t.writes and len(t.local.pending) == 1
        assert any(cmd["params"].get("cell") == {"x": 8, "y": 3}
                   for _, cmd, _ in t.local.pending[0].commands.values())
    else:
        assert len(t.writes) == int(timing == "submitted") and not t.local.pending


@pytest.mark.parametrize("earlier", ["enemy", "outside", "different"])
def test_native_ahead_of_sampler_cannot_hide_ineligible_initial_identity_or_cell(lab, earlier):
    t = lab
    t.rt.publish(scene(2, a))
    t.submit(tasks=[order(draft())])
    t.driver.check.read = lambda *_: scene(5, a, b).world
    t.rt.enqueue("80.1", {"method": "order-group", "params": {"action": "guard", "units": ["a"]}},
                 t.rt.latest)
    t.rt.execute_one()
    t.driver.check.read = lambda *_: t.rt.latest.world
    assert t.local.checked.tick == 5
    first = {"enemy": scene(4, a, targets=[hostile("b")]), "outside": scene(4, a, unit("b", 30)),
             "different": scene(4, a, unit("b", 2, model="Another"))}
    t.rt.publish(first[earlier])
    t.rt.publish(scene(6, a, b))
    assert not t.local.pending and not outcome(t, "intake-bound")


def test_only_the_active_controller_can_see_the_persistent_formation_tools(lab):
    t = lab
    names = ("reinforcements", "minMembers", "apartActions", "maxGap", "resumeGap", "rally", "locate")
    assert all(n in t.actor.reply_format() for n in names)
    for actor in t.crew.loops.values():
        if actor is not t.actor:
            assert all(n not in actor.reply_format() for n in names[:-1])
    assert not t.writes and not t.local.active


@pytest.mark.parametrize("earlier", [unit("b", 9), unit("b", 2, model="Other"), unit("b", 2, health=0)])
def test_late_native_read_can_disqualify_an_already_offered_arrival(lab, earlier):
    t = lab
    t.rt.publish(scene(2, a))
    t.submit(tasks=[order(draft(limit=1))])

    def slow_read(*_):
        stale = scene(4, a, earlier).world
        t.rt.publish(scene(5, a, b))
        assert t.local.pending
        return stale

    t.driver.check.read = slow_read
    t.rt.enqueue("100.1", {"method": "order-group", "params": {"action": "guard", "units": ["a"]}},
                 t.rt.latest)
    t.rt.execute_one()
    t.driver.check.read = lambda *_: t.rt.latest.world
    t.rt.publish(scene(6, a, b))
    cast(t)
    assert "team" not in t.local.active
    assert not any("b" in cmd["units"] for _, _, cmd in t.writes)
    assert outcome(t, "handoff")[-1]["by"] == ["earlier-evidence"]


@pytest.mark.parametrize("already_cast", [False, True])
def test_read_only_escort_notices_neither_clear_nor_duplicate_a_ballot(lab, already_cast):
    t = lab
    t.rt.publish(scene(2, a, b))
    s = escort()
    del s["escort"]["apartActions"]
    t.submit(tasks=[order(s)])
    t.rt.publish(scene(3, a, b, targets=[hostile()]))
    if already_cast:
        cast(t)
    t.rt.publish(scene(4, a, unit("b", 9), targets=[hostile()]))
    if not already_cast:
        cast(t)
    t.rt.publish(scene(5, a, unit("b", 10), targets=[hostile()]))
    assert len(outcome(t, "escort-changed")) == 1 and len(t.writes) == 1
    assert not t.local.pending and len(outcome(t, "offered")) == 1


def test_minimum_does_not_reactivate_a_stale_request_or_forgive_unknown_original_ids(lab):
    t = lab
    t.rt.publish(scene(2, a, b))
    with pytest.raises(ValueError):
        t.submit(tasks=[order(fire(minMembers=2))])
    assert not t.local.active
    t.rt.publish(scene(3, a, b, c))
    t.submit(tasks=[order(fire(minMembers=2))])
    t.rt.publish(scene(4, b, c, targets=[hostile()]))
    q = t.local.pending.popleft()
    t.submit(revoke=["team"])
    t.rt.publish(scene(5, a, b, c, targets=[hostile()]))
    t.local.resolve(q)
    assert not t.writes and not t.rt.pending
    assert outcome(t, "ignored")[-1]["reason"] == "no-longer-authorized"


@pytest.mark.parametrize("after", ["valid", "invisible", "different", "withdraw", "old", "foreign", "last-frame"])
def test_owner_can_opt_in_to_a_single_checked_camera_step(lab, after):
    t = lab
    t.rt.publish(scene(2, a))
    t.submit(tasks=[order(draft(locate=True, limit=1), autonomy={"maxChoices": 1})])
    t.rt.publish(scene(3, a, b, hidden=["b"]))
    t.local.choose = lambda packet: "A"
    t.local.resolve(t.local.pending.popleft())
    job = t.rt.pending[0]
    assert not job.plan.claims and job.plan.replaces == {"entity:b"}
    view = [t.rt.latest.world]
    t.driver.check.read = lambda *_: view[0]
    writes = []

    def write(session, method, params, remaining, *, review=None):
        if method == "look":
            assert params["cell"] == b["cell"]
            writes.append(method)
            view[0] = scene(4, a, b).world
            if after == "invisible":
                view[0] = scene(4, a, b, hidden=["b"]).world
            if after == "different":
                view[0] = scene(4, a, unit("b", 2, model="Other")).world
            if after == "old":
                view[0]["frame"] = 2
            if after == "foreign":
                view[0]["sessionId"] = "another"
            if after == "withdraw":
                t.submit(revoke=["team"])
            return {"status": "confirmed", "frame": 4}
        frame = scene(5, a).world if after == "last-frame" else view[0]
        if not review(frame):
            return {"status": "not-sent"}
        writes.append(method)
        return {"status": "submitted"}

    t.driver._write = write
    t.rt.execute_one()
    assert writes == (["look", "order-group"] if after == "valid" else ["look"])
    assert (job.receipt["status"] == "submitted") == (after == "valid")
    assert not t.local.active


@pytest.mark.parametrize("changed", ["gone", "owner", "type", "relation"])
def test_peer_is_not_an_actor_and_break_cannot_rearm_an_old_id(lab, changed):
    t = lab
    t.rt.publish(scene(2, a, b))
    t.submit(tasks=[order(escort())])
    t.rt.publish(scene(3, a, b, targets=[hostile()]))
    other = {"owner": 5, "type": "Other", "relation": "ally"}
    peers = [] if changed == "gone" else [{**b, changed: other[changed]}]
    t.rt.publish(scene(4, a, *peers, targets=[hostile()]))
    t.local.resolve(t.local.pending.popleft())
    t.rt.publish(scene(5, a, b, targets=[hostile("again")]))
    assert not t.local.pending and not t.writes
    info = t.local.view()["active"][0]["scope"]
    assert info["units"] == ["a"] and info["cohesion"]["state"] == "lost"


def test_apart_can_offer_a_rendezvous_without_enemy_or_periodic_orders(lab):
    t = lab
    t.rt.publish(scene(2, a, b))
    s = escort(apartActions=["move"], rally=True)
    s["actions"] = ["move"]
    t.submit(tasks=[order(s)])
    t.rt.publish(scene(3, a, b))
    assert not t.local.pending
    peer = unit("b", 9)
    t.rt.publish(scene(4, a, peer, hidden=["b"]))
    cast(t)
    assert t.writes[0][2] == {"action": "move", "units": ["a"], "cell": peer["cell"]}
    for tick in range(5, 12):
        t.rt.publish(scene(tick, a, unit("b", tick + 4)))
    assert not t.local.pending and len(outcome(t, "escort-changed")) == 1


@pytest.mark.parametrize("reject", [
    fire(minMembers=0), fire(minMembers=4), fire(minMembers=True), fire(mode="available", minMembers=1),
    escort(peers=["a"]), escort(peers=[]), escort(peers=["b", "b"]), escort(resumeGap=7),
    escort(apartActions=["move"]), escort(maxGap=True), escort(apartActions=None), escort(rally=True),
    draft(limit=False), draft(limit=0), draft(radius=-1), draft(center=None), draft(types=[]),
    draft(locate="yes"), draft(unverified=True), dict(draft(), units=["a"]), dict(draft(), actions=["attack"]),
])
def test_bad_envelopes_never_replace_a_working_permit(lab, reject):
    t = lab
    t.rt.publish(scene(2, a, b, c))
    t.submit(tasks=[order(fire())])
    original = t.local.active["team"]
    with pytest.raises(ValueError):
        t.submit(tasks=[order(reject)])
    assert t.local.active["team"] is original and not t.writes


def test_never_adopt_a_repeat_an_old_enemy_a_building_or_a_distant_member(lab):
    t = lab
    t.rt.publish(scene(2, a, b, targets=[hostile("x")]))
    t.rt.publish(scene(3, a))
    t.submit(tasks=[order(draft(locate=True))])
    for tick, invalid in enumerate([b, unit("x", 1), unit("h", 1, kind="building"),
                                    unit("m", 20), unit("p", 2, owner=5),
                                    unit("v", 2, relation="ally"), unit("d", 2, health=0)], 4):
        t.rt.publish(scene(tick, a, invalid))
    t.rt.publish(scene(11, a, unit("m", 2), unit("p", 2), unit("v", 2), unit("d", 2)))
    assert not t.local.pending and not outcome(t, "intake-bound")


@pytest.mark.parametrize("collision", ["selectors", "limit"])
def test_no_unrequested_tie_breaker_for_arrivals(lab, collision):
    t = lab
    t.rt.publish(scene(2, a))
    t.submit(tasks=[order(draft(limit=1))] if collision == "limit" else [
        order(draft()), order(draft(), grant="another")])
    t.rt.publish(scene(3, a, b, c))
    assert not t.local.pending and not outcome(t, "intake-bound")
    assert outcome(t, "intake-conflict")[0]["members"] == ["b", "c"]
    t.rt.publish(scene(4, a, b))
    assert not t.local.pending


def test_waiting_arrival_yields_to_owner_order_without_late_claim(lab):
    t = lab
    t.rt.publish(scene(2, a))
    t.submit(tasks=[order(draft())])
    t.rt.publish(scene(3, a, b, hidden=["b"]))
    t.rt.enqueue("100.1", {"method": "order-group", "params": {"action": "guard", "units": ["b"]}},
                 t.rt.latest)
    t.rt.publish(scene(4, a, b))
    assert not t.local.pending and t.local.view()["active"][0]["scope"]["units"] == []
    assert outcome(t, "handoff")[0]["removed"] == ["b"]
    t.rt.publish(scene(5, a, b, c))
    assert t.local.pending[0].commands["A"][1]["params"]["units"] == ["c"]


def test_unknown_position_does_not_disarm_the_resume_threshold(lab):
    t = lab
    t.rt.publish(scene(2, a, b))
    t.submit(tasks=[order(escort(apartActions=[]))])
    for tick, pos in enumerate((unit("b", 7), dict(b, cell=None), unit("b", 4)), 3):
        t.rt.publish(scene(tick, a, pos, targets=[hostile()]))
        assert not t.local.pending
    assert t.local.view()["active"][0]["scope"]["cohesion"]["state"] == "apart"
    t.rt.publish(scene(6, a, b, targets=[hostile()]))
    cast(t)
    assert t.writes[0][2]["action"] == "attack"


def test_contradictory_peer_identity_cannot_authorize_linked_action(lab):
    t = lab
    t.rt.publish(scene(2, a, b))
    t.submit(tasks=[order(escort(apartActions=[]))])
    s = scene(3, a, b, targets=[hostile()])
    s.world["entities"][1].update(owner=5, relation="enemy")
    t.rt.publish(s)
    assert not t.local.pending and t.local.view()["active"][0]["scope"]["cohesion"]["state"] == "lost"


def test_arrival_votes_stay_pinned_to_the_original_member(lab):
    t = lab
    t.rt.publish(scene(2, a))
    t.submit(tasks=[order(draft(), autonomy={"maxChoices": 1})])
    t.rt.publish(scene(3, a, b, c, hidden=["b"]))
    t.rt.publish(scene(4, a, b, c))
    cast(t)
    assert t.writes[0][2]["units"] == ["c"]
    t.rt.publish(scene(5, a, b, c))
    cast(t)
    assert t.writes[1][2]["units"] == ["b"]


def test_escort_reference_does_not_claim_another_permits_actor(lab):
    t = lab
    t.rt.publish(scene(2, a))
    t.submit(tasks=[order(draft())])
    t.rt.publish(scene(3, a, b))
    t.submit(tasks=[order(escort(), "link")])
    cast(t)
    assert not outcome(t, "handoff") and t.writes[0][2]["units"] == ["b"]


def test_rally_rechecks_once_when_initially_too_far_or_point_moves_during_vote(lab):
    t = lab
    t.rt.publish(scene(2, a, b))
    s = dict(escort(apartActions=["move"], rally=True), actions=["move"])
    t.submit(tasks=[order(s)])
    t.rt.publish(scene(3, a, unit("b", 22)))
    assert not t.local.pending
    t.rt.publish(scene(4, a, unit("b", 7)))
    assert len(t.local.pending) == 1
    t.rt.publish(scene(5, a, unit("b", 8)))
    cast(t)
    assert not t.writes
    t.rt.publish(scene(6, a, unit("b", 8)))
    cast(t)
    assert t.writes[-1][2]["cell"] == {"x": 8, "y": 3}
    t.rt.publish(scene(7, a, unit("b", 9)))
    assert not t.local.pending


@pytest.mark.parametrize("status", ["not-sent", "rejected", "unknown", "submitted"])
def test_focus_is_never_a_movement_receipt_and_uncertainty_stops_writer(lab, status):
    t = lab
    t.rt.publish(scene(2, a))
    t.submit(tasks=[order(draft(locate=True))])
    t.rt.publish(scene(3, a, b, hidden=["b"]))
    t.driver._write = lambda *args, **kwargs: {"status": status, "commandId": "focus-only"}
    cast(t)
    receipt = outcome(t, "receipt")[0]["receipt"]
    must_stop = status in ("unknown", "submitted")
    assert receipt["status"] == ("unknown" if must_stop else status)
    assert receipt["commandId"] == "focus-only" and receipt["operation"]["status"] == "not-sent"
    assert t.rt.end.is_set() == must_stop and not t.rt.last_change


def test_earlier_native_evidence_not_rebranded_as_newly_registered_member(lab):
    t = lab
    t.rt.publish(scene(2, a))
    t.driver.check.read = lambda *_: scene(3, a, b).world
    t.rt.enqueue("80.1", {"method": "order-group", "params": {"action": "guard", "units": ["a"]}},
                 t.rt.latest)
    t.rt.execute_one()
    assert t.local.checked.tick == 3
    t.driver.check.read = lambda *_: t.rt.latest.world
    t.submit(tasks=[order(draft())])
    t.rt.publish(scene(4, a, b))
    assert not t.local.pending and not outcome(t, "intake-bound")
    t.rt.publish(scene(5, a, b, c))
    cast(t)
    assert t.writes[-1][2]["units"] == ["c"]


def test_explicit_grant_claims_actor_even_between_final_review_and_send(lab):
    t = lab
    t.rt.publish(scene(2, a))
    t.submit(tasks=[order(draft())])
    t.rt.publish(scene(3, a, b))
    withdrawal = []
    t.driver.withdraw_current = lambda: withdrawal.append(t.rt.active.key)

    def write(session, method, params, remaining, *, review=None):
        assert review(t.rt.latest.world)
        assert remaining() > 0
        t.submit(tasks=[order(fire(units=["b"]), grant="priority")])
        if not withdrawal:
            t.writes.append(params)
        return {"status": "not-sent"}

    t.driver._write = write
    cast(t)
    assert len(withdrawal) == 1 and not t.writes
    assert set(t.local.active) == {"team", "priority"}
    assert t.local.active["team"].bindings[0][1] == {}


def test_loss_while_receipt_in_flight_does_not_kill_survey_or_rewrite_history(lab):
    t = lab
    t.rt.publish(scene(2, a, b, c))
    points = [{"x": 5, "y": 3}, {"x": 8, "y": 3}]
    t.submit(tasks=[order(fire(minMembers=2, actions=["move"], destinations=points, visitRadius=0))])
    t.rt.publish(scene(3, a, b, c))

    def write(session, method, params, remaining, *, review=None):
        assert review(t.rt.latest.world)
        t.writes.append(deepcopy(params))
        t.rt.publish(scene(4, b, c))
        return {"status": "submitted", "frame": 3}

    t.driver._write = write
    cast(t)
    assert t.writes[0]["units"] == ["a", "b", "c"]
    t.rt.publish(scene(5, unit("b", 5), unit("c", 5)))
    assert not outcome(t, "itinerary-interrupted") and outcome(t, "visited")
    assert t.local.pending[0].commands["A"][1]["params"]["units"] == ["b", "c"]


def test_oversized_arrivals_refused_before_any_member_can_be_enrolled(lab):
    t = lab
    s = dict(draft(), actions=["move", "attack-move"], destinations=[{"x": i, "y": 4} for i in range(9)])
    with pytest.raises(ValueError, match="too many"):
        t.submit(tasks=[order(s)])
    assert not t.local.active

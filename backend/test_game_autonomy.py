"""One opportunity may be advisory without stealing authority from its owner."""

from copy import deepcopy
from types import SimpleNamespace as NS

import pytest

from game_local_ballot import Selection
from test_game_delegation import lab as lab
from test_game_mandate import battle, hostile, grant, cast
from test_game_mission import mission, outcome, position


def issued(t, policy, *enemies):
    spec = dict(grant(), autonomy=policy)
    t.submit(tasks=[spec])
    t.rt.publish(battle(2, *enemies))
    assert len(t.local.pending) == 1
    return t.local.pending[0]


@pytest.mark.parametrize(
    "policy",
    [
        {"actions": []},
        {"maxChoices": 0},
        {"executeIf": {"path": ["cash"], "gt": 0}},
    ],
)
def test_only_advice_keeps_the_grant_but_never_sends_or_counts_as_a_receipt(lab, policy):
    t = lab
    assert "autonomy" in t.actor.reply_format()
    issued(t, policy, hostile())
    cast(t)
    view = t.local.view()
    assert not t.writes and not t.rt.by_id
    reply = view["recent"][-1]
    assert reply["status"] == "consult" and reply["sourceFrame"] == 2
    assert reply["suggestion"] == dict(action="attack", target="e", units=["u"])
    reply["suggestion"]["units"].clear()
    assert t.local.view()["recent"][-1]["suggestion"]["units"] == ["u"]
    assert t.local.cooperation.summary()["qwen"] == {"armed": 1, "offered": 1, "consult": 1}
    assert view["active"][0]["leftUses"] == 8
    assert not view["active"][0]["covered"]
    assert any(e["kind"] == "local-return" and e.get("status") == "consult" for e in t.rt.events)
    for tick in range(3, 7):
        t.rt.publish(battle(tick, hostile()))
    assert not t.local.pending
    t.submit(revoke=["edge"])
    assert not t.local.active


def test_selective_handoff_and_subsequent_execution_share_a_grant(lab):
    t = lab
    issued(t, {"actions": ["attack"], "maxChoices": 1}, hostile(), hostile("a"))
    cast(t)
    assert not t.writes
    assert outcome(t, "consult")[0]["reason"] == "choice-limit"
    t.rt.publish(battle(3, hostile()))
    cast(t)
    assert len(t.writes) == 1 and t.writes[0][2]["target"] == "e"
    assert t.local.view()["active"][0]["issued"] == 1


def test_uncertain_vote_is_not_an_explicit_handback(lab):
    t = lab
    issued(t, {"maxChoices": 2}, hostile())
    cast(t, Selection("Y", {"agreement": False}))
    assert t.local.active and not t.writes
    assert outcome(t, "consult")[0]["reason"] == "no-agreement"
    t.rt.publish(battle(3, hostile("second")))
    cast(t, Selection("Y", {"agreement": True}))
    assert not t.local.active and not t.writes
    assert len(outcome(t, "returned")) == 1


@pytest.mark.parametrize("stage", ("initial", "while-voting", "queued", "writer"))
def test_observed_gap_does_not_later_regain_authority_for_this_ballot(lab, stage):
    t = lab
    cutoff = 1 if stage == "initial" else 2
    q = issued(t, {"executeIf": {"path": ["frame"], "lte": cutoff}}, hostile())
    if stage == "while-voting":
        t.rt.publish(battle(3, hostile()))
    t.local.choose = lambda packet: "A"
    t.local.resolve(t.local.pending.popleft())
    if stage == "queued":
        assert t.rt.pending
        t.rt.publish(battle(3, hostile()))
    if stage == "writer":
        assert t.rt.pending
        t.driver.check = NS(read=lambda *_: battle(3, hostile()).world)
    t.rt.execute_one()
    assert not t.writes
    assert q.permit.name in t.local.active
    assert not t.local.cooperation.summary()["qwen"].get("submitted")


def test_new_opportunity_cannot_slide_past_owner_limit_during_inference(lab):
    t = lab
    issued(t, {"maxChoices": 1}, hostile())
    t.rt.publish(battle(3, hostile(), hostile("more")))
    t.rt.publish(battle(4, hostile()))
    cast(t)
    assert not t.writes
    assert outcome(t, "consult")[0]["reason"] == "changed-options"


@pytest.mark.parametrize("choice", ("move", "guard"))
def test_choice_is_not_prefiltered_and_owner_can_keep_only_one_action(lab, choice):
    t = lab
    t.submit(tasks=[dict(mission(), autonomy=dict(actions=["guard"]))])
    t.rt.publish(position(10))
    q = t.local.pending[0]
    assert {o["params"]["action"] for _, o, _ in q.commands.values()} == {"guard", "move"}
    cast(t, next(k for k, (_, o, _) in q.commands.items() if o["params"]["action"] == choice))
    assert bool(t.writes) == (choice == "guard")
    assert bool(outcome(t, "consult")) == (choice == "move")


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"allow": True},
        {"actions": ["move"]},
        {"actions": "attack"},
        {"maxChoices": True},
        {"maxChoices": 17},
        {"executeIf": {"text": "bad"}},
    ],
)
def test_invalid_limits_do_not_replace_a_valid_grant(lab, bad):
    t = lab
    t.submit(tasks=[grant()])
    prior = t.local.active["edge"]
    with pytest.raises(ValueError):
        t.submit(tasks=[dict(grant(), autonomy=deepcopy(bad))])
    assert t.local.active["edge"] is prior
    t.submit(revoke=["edge"])
    assert not t.local.active


def test_no_authority_to_modify_a_direct_task_or_delegate(lab):
    t = lab
    raw = dict(mission(), autonomy={"maxChoices": 0})
    del raw["scope"]
    raw["do"] = {"action": "guard", "units": ["u"]}
    with pytest.raises(ValueError):
        t.submit(tasks=[raw])
    raw["options"] = [raw.pop("do")]
    with pytest.raises(ValueError):
        t.submit(delegate=[raw])
    assert not t.local.active


@pytest.mark.parametrize("stage", ("while-voting", "writer"))
@pytest.mark.parametrize("when", [{"event": "damage", "subject": "u"}, {"test": {"path": ["frame"], "gte": 3}}])
def test_scope_limit_is_rechecked_even_without_an_opportunity_monitor(lab, when, stage):
    t = lab
    t.rt.publish(battle(2, hostile()))
    t.submit(tasks=[dict(grant(), when=when, autonomy={"maxChoices": 1})])
    t.rt.publish(battle(3, hostile(), first=82))
    q = t.local.pending.popleft()
    assert len(q.commands) == 1 and q.permit.monitor is None
    more = battle(4, hostile(), hostile("another"), first=82)
    if stage == "while-voting":
        t.rt.publish(more)
    t.local.choose = lambda packet: "A"
    t.local.resolve(q)
    if stage == "writer":
        assert t.rt.pending
        t.driver.check = NS(read=lambda *_: more.world)
    else:
        assert outcome(t, "consult")[-1]["reason"] == "changed-options"
    t.rt.execute_one()
    assert not t.writes and not outcome(t, "submitted")
    assert not t.local.cooperation.summary()["qwen"].get("submitted")
    assert outcome(t, "consult")[-1]["reason"] == "changed-options"
    assert t.local.view()["active"][0]["issued"] == 0


def test_advice_only_does_not_hide_contact_even_if_local_prefers_to_wait(lab):
    t = lab
    issued(t, {"actions": []}, hostile())
    event = dict(kind="contact", ids=["e"], tick=2)
    assert not t.local.covers("front", event)
    cast(t, "X")
    assert not t.local.covers("front", event)
    assert not t.writes


@pytest.mark.parametrize("expired", [True, False])
def test_stale_or_disappeared_target_not_suggested_after_queue(lab, expired):
    t = lab
    issued(t, {"maxChoices": 1}, hostile())
    t.local.choose = lambda packet: "A"
    t.local.resolve(t.local.pending.popleft())
    assert t.rt.pending
    if expired:
        t.clock[0] += t.local.ttl + 0.2
        t.rt.publish(battle(3, hostile(), hostile("other")))
    else:
        t.rt.publish(battle(3, hostile("other")))
    t.rt.execute_one()
    assert not t.writes and not outcome(t, "consult")

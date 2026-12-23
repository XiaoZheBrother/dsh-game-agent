"""Delegation is issued by the actor. No network, game process or resident profile here."""

import json
import threading
from copy import deepcopy
from types import SimpleNamespace as NS

import pytest

import game_delegation
import game_dispatch
import ra2_crew
from game_crew import assemble
from game_realtime import Runtime, Sample
from game_turn import Turn
from ra2_campaign import CampaignTools
from ra2_delegation import Field, VERBS
from ra2_realtime import Ra2, changes
from test_game_crew import toy
from test_realtime_delivery import Table, eventually, frame


def news(tick, *, hp=90, hidden=False, extra=(), owner=1, session="match", clock=10.0):
    mine = dict(id="u", type="T", owner=owner, kind="vehicle", health=hp, cell={"x": 1, "y": 2}, relation="self")
    return Sample(
        session,
        tick,
        dict(
            sessionId=session,
            player=1,
            frame=tick,
            owned=[mine] if owner == 1 else [],
            entities=([] if hidden else [deepcopy(mine)]) + list(extra),
        ),
        clock=clock,
    )


def contact(uid="e", owner=7):
    return dict(id=uid, type="Z", kind="vehicle", owner=owner, cell={"x": 4, "y": 8}, relation="unknown")


def permit(**kwargs):
    return {
        **dict(
            id="g",
            when=dict(event="damage", subject="u"),
            durationMs=10000,
            uses=1,
            options=[dict(action="guard", units=["u"]), dict(action="move", units=["u"], cell={"x": 3, "y": 8})],
        ),
        **kwargs,
    }


@pytest.fixture()
def lab(tmp_path):
    messages = []
    writes = []
    clock = [10.0]
    driver = Ra2.__new__(Ra2)
    driver.actions = VERBS
    driver.diff = lambda old, new: list(changes(old.world, new.world)) if old else []
    driver.stop_writing = lambda: None
    driver.withdraw_current = lambda: None
    driver.player_ui = True
    driver.page = "private"
    driver.session = "match"
    local = game_delegation.Delegation(lambda packet: "B", Field(VERBS))
    rt = Runtime(driver, lambda n, r: messages.append((n, r)), clock=lambda: clock[0])
    rt.publish(news(1))
    driver.check = NS(read=lambda *_: rt.latest.world)

    def write(s, m, p, fn, *, review=None):
        if review and not review(driver.check.read("observe")):
            return dict(status="not-sent")
        assert fn() is None or fn() > 0
        writes.append((s, m, p))
        return dict(status="submitted", frame=rt.latest.tick)

    driver._write = write
    roles = ra2_crew.roles(VERBS, False)
    actors = {k: NS(thread=k) for k in roles.members}
    crew = assemble(rt, roles, actors, CampaignTools, tmp_path, "", rt.log, event_driven=True, local_control=local)
    actor = crew.loops["front"]

    def submit(role="front", **body):
        self = crew.loops[role]
        sample, self.observed_cursor = rt.snapshot()
        self.begin_cycle(sample)
        a = self.read_choice(json.dumps(body))
        roles.check(self.role, a, self.mine)
        return self.issue(a, sample)

    def ask(**spec):
        submit(delegate=[permit(**spec)])
        rt.publish(news(2, hp=88))
        return local.pending.popleft()

    def ready():
        local.resolve(ask())
        return rt.pending[0]

    try:
        yield NS(
            messages=messages,
            writes=writes,
            clock=clock,
            rt=rt,
            local=local,
            actor=actor,
            submit=submit,
            driver=driver,
            crew=crew,
            ask=ask,
            ready=ready,
        )
    finally:
        rt.finish()
        crew.join()


def test_persistent_control_menu_only_in_owner_response_format(lab):
    actor = lab.actor
    hint = actor.reply_format()
    for key in ("steps", "react", "delegate", "id", "when", "durationMs", "uses", "options", "intent", "revoke",
                "action", "units", "target", "cell"):
        assert key in hint
    assert all("delegate" not in loop.reply_format() and "revoke" not in loop.reply_format()
               for loop in lab.crew.loops.values() if loop is not actor)
    assert not lab.local.active and not lab.writes
    lab.submit(delegate=[permit()])
    assert lab.local.view()["active"][0]["id"] == "g"
    assert actor.reply_format() == hint
    lab.submit(revoke=["g"])
    assert actor.reply_format() == hint and not lab.local.active
    previous = actor.board.delegation
    try:
        actor.board.delegation = None
        assert "delegate" not in actor.reply_format() and "revoke" not in actor.reply_format()
    finally:
        actor.board.delegation = previous


def test_explicit_authority_only_and_one_shot(lab):
    t = lab
    assert "delegate" in t.actor.intro
    assert all("delegate[]" not in v.intro for k, v in t.crew.loops.items() if k != "front")
    t.submit(plan="delegate all", note="g")
    t.rt.publish(news(2, hp=89))
    assert not t.local.pending
    t.submit(delegate=[permit()])
    assert not t.local.pending
    t.rt.publish(news(3, hp=88))

    def isolated(packet):
        packet["options"]["B"]["cell"]["x"] = 99
        return "B"

    t.local.choose = isolated
    t.local.resolve(t.local.pending.popleft())
    job = t.rt.pending[0]
    assert not t.writes
    assert t.rt.execute_one()
    assert t.writes == [("match", "order-group", permit()["options"][1])]
    assert job.receipt["status"] == "submitted"
    assert t.actor.mine(job.key) and not t.local.view()["active"]
    row = dict(id=job.key)
    t.local.attribute(row)
    assert row["localDecision"]["option"] == 2
    assert row["localDecision"]["trigger"] == 2
    t.rt.publish(news(4, hp=32))
    assert not t.local.pending and not t.rt.execute_one()
    assert any(n == "local-control" and r["status"] == "receipt" and r["key"] == job.key for n, r in t.messages)


def test_deliberate_raw_event_resubmitted_only_after_pass(lab):
    t = lab
    t.local.choose = lambda packet: "X"
    t.local.resolve(t.ask(uses=1))
    assert t.local.view()["active"][0]["leftUses"] == 1
    t.rt.publish(news(3, hp=79))
    t.local.choose = lambda packet: "A"
    t.local.resolve(t.local.pending.popleft())
    assert t.rt.execute_one() and t.writes[0][2] == permit()["options"][0]


def test_revoke_survives_failed_wait(lab):
    q = lab.ask()
    with pytest.raises(ValueError):
        lab.submit(revoke=["*"], wait={"reviewMs": 0})
    lab.local.resolve(q)
    assert not lab.rt.pending and not lab.local.active


def test_native_deadline_includes_journal_delay(lab):
    q = lab.ask(durationMs=100)
    log = lab.local.board.log

    def delayed(name, row):
        if name == "local-control" and row["status"] == "selected":
            lab.clock[0] += 0.08
        log(name, row)

    lab.local.board.log = delayed
    lab.local.resolve(q)
    assert lab.rt.pending[0].request["expiresMs"] == pytest.approx(20)
    lab.clock[0] += 0.03
    lab.rt.execute_one()
    assert not lab.writes


def test_early_commit_issued_once(lab):
    actor = lab.actor
    s, actor.observed_cursor = lab.rt.snapshot()
    actor.begin_cycle(s)
    packet = dict(commit=actor.step, delegate=[permit()])
    called = []
    stream = Turn(actor.step, actor.read_choice, lambda _, a: called.append(actor.issue(a, s)), control_only=True)
    line = json.dumps(packet) + "\n"
    stream.feed("item", line)
    assert "g" in lab.local.active
    assert stream.finish(line + '{"note":"ok"}')["note"] == "ok" and len(called) == 1
    assert len([1 for n, row in lab.messages if n == "local-control" and row["status"] == "armed"]) == 1


@pytest.mark.parametrize("role", ["intel", "speaker", "base"])
def test_non_owner(lab, role):
    lab.submit(delegate=[permit()])
    with pytest.raises(ValueError):
        lab.submit(role=role, revoke=["*"])
    assert lab.local.active and not lab.writes


@pytest.mark.parametrize(
    "patch",
    [
        dict(uses=True),
        dict(durationMs=-10),
        dict(when={}),
        dict(when={"event": "viewer-command"}),
        dict(when=dict(subject="u")),
        dict(options=[]),
        dict(options=[dict(units=["u"], action="sell")]),
        dict(options=[dict(units=["u"], action="stop", sessionId="d")]),
        dict(options=[dict(units=["u", "other"], action="stop")]),
        dict(options=[dict(units=["u"], action="attack", target="u")]),
        dict(options=[dict(units=["u"], action="attack", targetOwner=7)]),
        dict(options=[dict(action="move", units=["u"], cell=[False, 42])]),
    ],
)
def test_malformed_never_arms_even_alongside_valid_grant(lab, patch):
    with pytest.raises((ValueError, TypeError)):
        lab.submit(delegate=[permit(id="good"), permit(**patch)])
    assert not lab.local.active and not lab.rt.pending


@pytest.mark.parametrize(
    "kind",
    [
        "revoked",
        "expired",
        "replaced",
        "handback",
        "lost",
        "hidden",
        "wrong-game",
        "viewer",
        "direct",
        "failed",
        "garbage",
        "pass",
    ],
)
def test_no_stale_or_out_of_scope_model_reply(lab, kind):
    t = lab
    q = t.ask()
    if kind == "revoked":
        t.submit(revoke=["g"])
    if kind == "expired":
        t.clock[0] += 11
    if kind == "replaced":
        t.submit(delegate=[permit(options=[{"action": "stop", "units": ["u"]}])])
    if kind == "handback":
        t.local.choose = lambda packet: "Y"
    if kind == "lost":
        t.rt.publish(news(3, owner=3))
        t.rt.publish(news(4))
    if kind == "hidden":
        t.rt.publish(news(3, hidden=True))
    if kind == "wrong-game":
        t.rt.publish(news(3, session="unrelated"))
    if kind == "viewer":
        t.rt.priority_input(dict(id="m"))
    if kind == "direct":
        t.submit(method="order-group", params={"action": "stop", "units": ["u"]})
        assert t.rt.execute_one()
        t.writes.clear()
    if kind == "failed":
        t.local.choose = lambda packet: 1 / 0
    if kind == "garbage":
        t.local.choose = lambda packet: '{"action":"stop"}'
    if kind == "pass":
        t.local.choose = lambda packet: "X"
    t.local.resolve(q)
    assert not t.rt.execute_one() and not t.writes
    if kind == "handback":
        assert t.rt.events[-1]["kind"] == "local-return"


def test_revocation_can_interrupt_model_without_delaying_observation(lab):
    started, release = threading.Event(), threading.Event()

    def delayed(packet):
        started.set()
        release.wait(3)
        return "A"

    lab.local.choose = delayed
    lab.local.start()
    lab.submit(delegate=[permit()])
    lab.rt.publish(news(2, hp=80))
    assert started.wait(1)
    lab.rt.publish(news(3, hp=60))
    lab.submit(revoke=["*"])
    release.set()
    eventually(lambda: any(row.get("reason") == "no-longer-authorized" for _, row in lab.messages))
    assert not lab.rt.by_id and not lab.writes


@pytest.mark.parametrize("reason", ["withdrawal", "new-command", "expired", "authority", "target"])
def test_withdrawn_after_queue_and_fresh_preflight(lab, reason):
    t = lab
    job = t.ready()
    if reason == "withdrawal":
        t.submit(revoke=["*"])
    if reason == "new-command":
        t.submit(method="order-group", params=dict(action="guard", units=["u"]))
    if reason == "expired":
        t.clock[0] += 5
    if reason == "authority":
        t.driver.check.read = lambda *_: news(3, owner=3).world
    if reason == "target":
        t.driver.check.read = lambda *_: news(3, hidden=True).world
    if not job.finished.is_set():
        t.rt.execute_one()
    assert job.receipt["status"] == "not-sent" and not t.writes
    if reason == "new-command":
        assert t.rt.execute_one() and t.writes[0][2]["action"] == "guard"


def test_bulk_revoke_withdraws_active_before_logging_an_idle_grant(lab):
    t = lab
    t.submit(delegate=[permit(id="first", when={"event": "contact"})])
    job = t.ready()
    assert t.rt.select()[0] is job
    events = []
    t.driver.withdraw_current = lambda: events.append("withdraw")
    old = t.local.board.log

    def hook(name, row):
        if name == "local-control" and row["status"] == "revoked":
            events.append(row["id"])
        old(name, row)

    t.local.board.log = hook
    t.submit(revoke=["*"])
    assert events == ["withdraw", "first", "g"]
    assert job.withdrawn and not t.writes


@pytest.mark.parametrize("mode", ["owner", "visibility", "terminal"])
def test_loss_signals_native_helper_before_any_sample_journal_io(lab, mode):
    t = lab
    job = t.ready()
    assert t.rt.select()[0] is job
    events = []
    t.driver.withdraw_current = lambda: events.append("withdraw")
    old = t.local.board.log

    def hook(name, row):
        events.append(name)
        old(name, row)

    t.local.board.log = t.rt.log = hook
    next_sample = news(3, hp=72, owner=2 if mode == "owner" else 1, hidden=mode == "visibility")
    if mode == "terminal":
        next_sample.world["terminal"] = dict(outcome="victory")
    t.rt.publish(next_sample)
    assert events[0] == "withdraw" and job.withdrawn


def test_revoke_inside_driver_before_native_release(lab):
    t = lab
    job = t.ready()

    def check(*_):
        t.submit(revoke=["g"])
        return t.rt.latest.world

    t.driver.check.read = check

    def write(s, m, p, deadline):
        assert deadline() == 0
        return dict(status="not-sent", reason="expired")

    t.driver._write = write
    assert t.rt.execute_one()
    assert job.receipt["status"] == "not-sent" and job.receipt["reason"] == "revoked"


def test_specific_contact_cannot_select_another_member_of_same_event(lab):
    t = lab
    t.submit(
        delegate=[
            permit(
                when=dict(event="contact", subject="e"),
                options=[dict(action="attack", units=["u"], targetOwner=7)],
            )
        ]
    )
    t.rt.publish(news(2, extra=[contact("b"), contact("e"), contact("a", 5)]))
    q = t.local.pending.popleft()
    assert list(q.commands) == ["A"] and q.commands["A"][1]["params"]["target"] == "e"
    t.local.choose = lambda packet: "A"
    t.local.resolve(q)
    t.driver.check.read = lambda *_: news(3, extra=[contact("e", owner=9)]).world
    assert t.rt.execute_one() and not t.writes
    assert t.rt.by_id["2.1"].receipt["status"] == "not-sent"


def test_dormant_actor_plan_has_priority(lab):
    t = lab
    t.submit(delegate=[permit()])
    job = t.submit(
        steps=[
            dict(
                method="order-group",
                params=dict(action="stop", units=["u"]),
                when=dict(event="contact"),
                react=True,
            )
        ]
    )[0][0]
    t.rt.publish(news(2, hp=80))
    t.local.resolve(t.local.pending.popleft())
    assert not t.rt.execute_one() and not t.writes
    t.rt.publish(news(3, hp=70, extra=[contact()]))
    assert t.rt.execute_one() and job.receipt["status"] == "submitted"
    assert t.writes == [("match", "order-group", dict(action="stop", units=["u"]))]


@pytest.mark.parametrize("after", [.2, 9.9, 10.1, 30.0])
def test_fixed_response_does_not_consult_the_model_or_wait_for_a_period(lab, after):
    t = lab
    t.local.choose = lambda *_: pytest.fail("the whole menu belongs to the controller's explicit plan")
    action = dict(method="order-group", params=dict(action="stop", units=["u"]),
                  when=dict(event="damage", subject="u"), react=True)
    job = t.submit(steps=[action], delegate=[permit(durationMs=40000)])[0][0]
    t.clock[0] += after
    t.rt.publish(news(2, hp=83, clock=t.clock[0]))
    t.local.resolve(t.local.pending.popleft())
    assert t.rt.execute_one()
    assert job.receipt["status"] == "submitted" and len(t.writes) == 1
    assert any(n == "local-control" and r["status"] == "covered" for n, r in t.messages)
    assert t.local.view()["active"][0]["leftUses"] == 1


def test_a_confirmed_local_intervention_blocks_only_pre_receipt_replies(lab):
    t = lab
    q = t.ask()
    old, cursor = t.rt.snapshot()
    t.local.resolve(q)
    assert t.rt.execute_one()
    order = dict(method="order-group", params=dict(action="stop", units=["u"]))
    late = t.rt.enqueue("91.1", order, old, observed_cursor=cursor)
    t.rt.execute_one()
    assert late.receipt["status"] == "not-sent"
    assert len(t.writes) == 1
    fresh, seen = t.rt.snapshot()
    updated = t.rt.enqueue("92.1", order, fresh, observed_cursor=seen)
    assert t.rt.execute_one() and updated.receipt["status"] == "submitted"
    assert len(t.writes) == 2


def test_stale_duplicate_cannot_spend_the_next_use_by_cancellation(lab):
    t = lab
    q = t.ask(uses=2)
    old, cursor = t.rt.snapshot()
    t.local.resolve(q)
    assert t.rt.execute_one()
    t.rt.publish(news(3, hp=86))
    t.local.resolve(t.local.pending.popleft())
    second = t.rt.pending[0]
    late = t.rt.enqueue("91.1", dict(method="order-group", params=dict(action="stop", units=["u"])),
                        old, observed_cursor=cursor)
    assert t.rt.execute_one()
    t.rt.execute_one()
    assert second.receipt["status"] == "submitted" and len(t.writes) == 2
    assert late.receipt["status"] == "not-sent"


@pytest.mark.parametrize("expired", [False, True])
def test_model_preflight_distinguishes_accepted_and_expired_responses(lab, expired):
    t = lab
    called = []
    t.local.choose = lambda packet: called.append(packet) or "A"
    action = dict(method="order-group", params=dict(action="stop", units=["u"]), expiresMs=1000,
                  when=dict(event="damage", subject="u"), react=True)
    job = t.submit(steps=[action], delegate=[permit()])[0][0]
    t.clock[0] += 2.0 if expired else .2
    t.rt.publish(news(2, hp=75, clock=t.clock[0]))
    if not expired:
        assert t.rt.execute_one()
    t.local.resolve(t.local.pending.popleft())
    if expired:
        assert t.rt.execute_one()
    assert job.receipt["status"] == ("not-sent" if expired else "submitted")
    assert bool(called) is expired
    assert len(t.writes) == 1
    assert t.writes[0][2]["action"] == ("guard" if expired else "stop")


def moving(lab, **grant):
    lab.submit(delegate=[permit(**grant)])
    jobs = lab.submit(steps=[dict(
        method="route", params=dict(action="move", units=["u"], cells=[[5, 5], [6, 6], [7, 9]])
    )])[0]
    assert lab.rt.execute_one() and len(lab.writes) == 1
    assert not lab.rt.execute_one()
    lab.rt.publish(news(2, hp=80))
    return jobs, lab.local.pending.popleft()


def arrive(lab):
    s = news(3, hp=80)
    for key in ("owned", "entities"):
        s.world[key][0]["cell"] = {"x": 5, "y": 5}
    lab.rt.publish(s)


@pytest.mark.parametrize("enabled", [False, True])
def test_only_opted_in_continuations_can_yield(lab, enabled):
    jobs, q = moving(lab, **({"interruptRoute": True} if enabled else {}))
    lab.local.resolve(q)
    arrive(lab)  # Even if a route becomes ready before dispatch, do not send both.
    assert lab.rt.execute_one()
    assert lab.writes[-1][2]["cell"] == ({"x": 3, "y": 8} if enabled else {"x": 6, "y": 6})
    assert not lab.rt.execute_one()
    if enabled:
        assert all(j.receipt["status"] == "not-sent" for j in jobs[1:])
        sent = [j for j in lab.rt.by_id.values() if j.clearance]
        assert len(sent) == 1 and sent[0].receipt["status"] == "submitted"
        assert sent[0].request["delegated"]["yielding"] == [j.key for j in jobs[1:]]
    else:
        assert not any(j.clearance for j in lab.rt.by_id.values())


@pytest.mark.parametrize("decision", ["pass", "return", "reject", "revoke", "expire"])
def test_failed_or_declined_interruption_does_not_discard_the_route(lab, decision):
    jobs, q = moving(lab, interruptRoute=True)
    lab.local.choose = lambda _: {"pass": "X", "return": "Y"}.get(decision, "B")
    lab.local.resolve(q)
    if decision == "revoke":
        lab.submit(revoke=["g"])
    elif decision == "expire":
        lab.clock[0] += 4.2
    elif decision == "reject":
        orig = lab.driver._write
        def reject(*_, review):
            assert review(lab.driver.check.read("observe"))
            return dict(status="rejected")
        lab.driver._write = reject
        assert lab.rt.execute_one() and not jobs[1].finished.is_set()
        lab.driver._write = orig
    arrive(lab)
    assert lab.rt.execute_one() and lab.writes[-1][2]["cell"] == {"x": 6, "y": 6}
    assert jobs[1].receipt["status"] == "submitted"


@pytest.mark.parametrize("block", ["viewer", "other-owner", "new", "partial", "ordinary", "viewer-input"])
def test_route_interruption_cannot_steal_control(lab, block):
    jobs, q = moving(lab, interruptRoute=True)
    tail = jobs[1]
    if block == "viewer":
        tail.viewer = {"id": "v"}
    elif block == "other-owner":
        lab.local.board.owners[int(tail.key.split(".")[0])] = "base"
    elif block == "new":
        lab.submit(steps=[dict(method="act", params=dict(action="stop", unit="u"))])
    elif block == "partial":
        scope = frozenset(("entity:u", "entity:v"))
        tail.plan = game_dispatch.Plan(scope, replaces=scope)
    elif block == "ordinary":
        tail.request.pop("routeTail")
    elif block == "viewer-input":
        lab.rt.priority_input(dict(id="v"))
    lab.local.resolve(q)
    assert not any(j.clearance for j in lab.rt.by_id.values())


def test_subject_list_filters_raw_contacts_and_dynamic_targets(lab):
    spec = permit(when=dict(event="contact", subjects=["e", "z"]),
                  options=[dict(action="attack", units=["u"], targetOwner=7)])
    lab.submit(delegate=[spec])
    lab.rt.publish(news(2, extra=[contact("other")]))
    assert not lab.local.pending
    lab.rt.publish(news(3, extra=[contact("other"), contact("e"), contact("outside")]))
    q = lab.local.pending.popleft()
    assert q.event["ids"] == ["e"] and list(q.commands) == ["A"]
    assert q.commands["A"][1]["params"]["target"] == "e"


def test_an_independently_conditioned_route_is_not_the_previous_routes_tail(lab):
    lab.submit(delegate=[permit(interruptRoute=True)])
    jobs = lab.submit(steps=[
        dict(method="act", params=dict(action="move", unit="u", cell=dict(x=5, y=5))),
        dict(method="route", after="arrived", when=dict(event="contact"),
             params=dict(action="move", units=["u"], cells=[[6, 6], [7, 9]])),
    ])[0]
    assert lab.rt.execute_one()
    lab.rt.publish(news(2, hp=80))
    lab.local.resolve(lab.local.pending.popleft())
    assert not any(j.clearance for j in lab.rt.by_id.values())
    assert all(not j.yield_to and not j.finished.is_set() for j in jobs[1:])


def test_cannot_forge_a_route_tail_in_a_direct_order(lab):
    with pytest.raises(ValueError):
        lab.submit(steps=[dict(method="act", params=dict(action="stop", unit="u"), routeTail=True)])
    assert not lab.rt.pending


@pytest.mark.parametrize("bad", [dict(interruptRoute=1), dict(when={"subjects": ["u"]}),
    dict(when={"event": "damage", "subject": "u", "subjects": ["v"]}),
    *(dict(when={"event": "damage", "subjects": v}) for v in ([], "u", [True], ["x", "x"], [1,"1"]))])
def test_bad_compact_scope_cannot_widen_an_event(lab, bad):
    with pytest.raises(ValueError):
        lab.submit(delegate=[permit(**bad)])
    assert not lab.local.active


def test_optional_adapter_error_does_not_stop_game(lab):
    t = lab
    t.submit(delegate=[permit()])

    def invalid(*args):
        raise ValueError("unavailable")

    t.local.adapter.expand = invalid
    t.rt.publish(news(2, hp=80))
    assert not t.rt.end.is_set() and not t.local.active and not t.writes
    assert t.rt.events[-1]["status"] == "scope-error"


def test_other_game_uses_same_boundaries(tmp_path):
    t = Table()
    t.facts = lambda s: dict(turn=s.tick)
    t.dispatch_plan = lambda *_: game_dispatch.Plan(frozenset(["piece"]), replaces=frozenset(["piece"]))
    calls = []

    def submit(cmd, o, n, still):
        assert still() > 0
        calls.append(cmd["params"])
        return dict(status="submitted")

    t.execute_until = submit
    adapter = NS(
        help="roll",
        events={"change"},
        continuous=(),
        bind=lambda opt, *a: opt,
        owned=lambda *a: True,
        valid=lambda *a: True,
        expand=lambda opt, *a: [dict(method="roll", params=opt)],
        project=lambda s, *_: {"turn": s.tick},
    )
    rt = Runtime(t, lambda *_: None)
    rt.publish(frame())
    chooser = game_delegation.Delegation(lambda _: "A", adapter)
    crew = assemble(
        rt,
        toy(),
        {r: NS(thread=r) for r in toy().members},
        t,
        tmp_path,
        "",
        rt.log,
        event_driven=True,
        local_control=chooser,
    )
    left = crew.loops["left"]
    left.begin_cycle(rt.latest)
    left.observed_cursor = 0
    left.issue(
        dict(delegate=[permit(when={"test": {"path": ["turn"], "gte": 2}}, options=[{"die": "green"}])]), rt.latest
    )
    rt.publish(frame(2))
    chooser.resolve(chooser.pending.popleft())
    assert rt.execute_one() and calls == [{"die": "green"}]
    rt.close()
    crew.join()


def test_a_temporary_false_sample_ends_inflight_choice(lab):
    q = lab.ask(when={"event": "damage", "test": {"path": ["mine", "u", "health"], "lte": 88}})
    lab.rt.publish(news(3, hp=91))
    lab.rt.publish(news(4, hp=88))
    lab.local.resolve(q)
    assert not lab.rt.pending and not lab.writes


def test_temporarily_hidden_dynamic_target_disables_only_that_option(lab):
    t = lab
    t.submit(
        delegate=[
            permit(
                when=dict(event="contact"),
                options=[dict(action="attack", units=["u"], targetOwner=7), dict(action="stop", units=["u"])],
            )
        ]
    )
    t.rt.publish(news(2, extra=[contact()]))
    q = t.local.pending.popleft()
    t.rt.publish(news(3))
    t.rt.publish(news(4, extra=[contact()]))
    assert q.invalid == {"A"}
    t.local.choose = lambda packet: "A"
    t.local.resolve(q)
    assert not t.rt.pending and not t.writes


def test_handback_cannot_trigger_or_cancel_commands(lab):
    for spec in [dict(when={"event": "local-return"}), dict(cancelOn=["local-return"])]:
        with pytest.raises(ValueError, match="only a wake"):
            lab.rt.enqueue(
                "1.1", dict(method="order-group", params=dict(action="guard", units=["u"]), **spec), lab.rt.latest
            )

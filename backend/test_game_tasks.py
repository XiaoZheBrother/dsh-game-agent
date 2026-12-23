"""Plans attached to the task, not to the last movement in the task."""

import threading

import pytest

from test_game_delegation import lab as _lab
from test_game_delegation import contact, news, permit
from test_realtime_delivery import eventually

lab = _lab


def task(**extra):
    spec = permit(intent="现场目标")
    spec["do"] = spec.pop("options")[0]
    return dict(spec, **extra)


@pytest.mark.parametrize("source", ["direct-task", "qwen-task", "qwen"])
@pytest.mark.parametrize("edge", ["contact", "ownership", "valid"])
def test_last_native_observation_revalidates_every_delegated_order(lab, source, edge):
    t = lab
    spec = task() if source == "direct-task" else permit(intent="临场判断")
    if source != "qwen":
        spec["until"] = {"event": "contact"}
        t.submit(tasks=[spec])
    else:
        if edge == "contact":
            # A one-shot delegate has no until clause. Check loss of visibility instead.
            edge = "hidden"
        t.submit(delegate=[spec])
    t.rt.publish(news(2,hp=80))
    if source != "direct-task":
        t.local.choose = lambda _: "A"
        t.local.resolve(t.local.pending.popleft())
    checks = []
    def write(*args, review=None):
        assert review is not None
        checks.append(review(news(3,hp=80).world))
        checks.append(review(news(4,hp=80,hidden=edge=="hidden",owner=2 if edge=="ownership" else 1,
                                  extra=[contact()] if edge=="contact" else []).world))
        return {"status":"submitted" if checks[-1] else "not-sent"}
    t.driver._write = write
    assert t.rt.execute_one()
    assert checks == [True,edge=="valid"]


def test_task_survives_intervening_moves_without_authorizing_model(lab):
    t = lab
    t.local.choose = lambda p: pytest.fail("deterministic decision must not ask Qwen")
    t.submit(tasks=[task()])
    t.submit(steps=[{"method": "order-group", "params": permit()["options"][1]}])
    assert t.rt.execute_one()
    assert not t.local.pending
    t.rt.publish(news(2, hp=81))
    assert t.rt.execute_one()
    t.rt.publish(news(3, hp=80))
    assert not t.rt.execute_one()
    assert [w[2]["action"] for w in t.writes] == ["move", "guard"]
    assert [r["via"] for n, r in t.messages if n == "local-control" and r["status"] == "receipt"] == [
        "direct-task"
    ]
    assert not t.local.view()["active"]


def test_task_wait_for_model_does_not_block_fixed_action(lab):
    t = lab
    entered, release = threading.Event(), threading.Event()

    def choose(_):
        entered.set()
        release.wait(2)
        return "B"

    t.local.choose = choose
    t.local.start()
    t.submit(tasks=[permit(intent="one")])
    t.rt.publish(news(2, hp=85))
    assert entered.wait(1)
    t.submit(tasks=[task(id="other")])
    t.rt.publish(news(3, hp=84))
    try:
        assert t.rt.execute_one()
    finally:
        release.set()
    eventually(lambda: not t.local.active["g"].busy)
    assert not t.rt.execute_one()
    assert [w[2]["action"] for w in t.writes] == ["guard"]


def test_until_has_priority_even_on_armed_or_queued_job(lab):
    t = lab
    t.submit(tasks=[task(until={"event": "damage", "subject": "u"})])
    t.rt.publish(news(2, hp=80))
    assert not t.local.active and not t.local.pending and not t.writes
    t.submit(tasks=[task(until={"event": "contact"})])
    t.rt.publish(news(3, hp=79))
    assert t.rt.pending
    from test_game_delegation import contact

    t.rt.publish(news(4, hp=78, extra=[contact()]))
    t.rt.execute_one()
    assert not t.local.active and not t.writes


@pytest.mark.parametrize(
    "bad",
    [
        task(options=permit()["options"]),
        task(intent=" "),
        task(until={}),
        task(until={"afterMs": 10}),
        task(until={"event": "invented"}),
        task(do=dict(action="guard", units=["other"])),
        task(do=dict(action="guard", units=["u"], delegated=True)),
        task(expect={"path": ["a"], "eq": 1}),
        task(checkMs=50),
        task(expect={}, checkMs=50),
    ],
)
def test_bad_task_does_not_send_first_action(lab, bad):
    with pytest.raises((TypeError, ValueError, KeyError)):
        lab.submit(tasks=[bad], steps=[dict(method="order-group", params=permit()["options"][0])])
    assert not lab.local.active and not lab.rt.pending


def test_role_and_authority_is_explicit(lab):
    t = lab
    for r in t.crew.loops:
        if r != "front":
            with pytest.raises(ValueError):
                t.submit(r, tasks=[task()])
    with pytest.raises(ValueError):
        t.submit(tasks=[task()], delegate=[permit()])
    t.submit(plan="tasks", note=str(task()))
    t.rt.publish(news(2, hp=84))
    assert not t.local.active and not t.writes
    t.submit(tasks=[task()])
    t.submit(revoke=["g"])
    t.rt.publish(news(3, hp=82))
    assert not t.rt.execute_one()


def test_no_previous_session_address_in_shared_observation():
    from game_task_rules import probe_of

    address = dict(path=["actors", "123", "health"], gt=50)
    assert not probe_of(dict(expect={"all": [{"any": [address]}]}, checkMs=350))
    assert probe_of(
        dict(expect=dict(count="actors", where=dict(path=["health"], gt=50), gte=1), checkMs=350)
    )


def test_recalled_probe_is_pinned_before_writer(lab):
    from types import SimpleNamespace as NS

    from game_task_rules import probe_of

    t = lab
    t.driver.facts = lambda sample: {"tick": sample.tick}
    claim = "response-note-e"
    obs = dict(expect={"path": ["tick"], "gte": 3}, checkMs=800)
    entry = NS(key=claim, source="before", probe=probe_of(obs))
    t.local.book = NS(cards=[entry])
    with pytest.raises(ValueError):
        t.submit(tasks=[task(trialOf=claim, **dict(obs, checkMs=50))])
    t.submit(tasks=[task(trialOf=claim, **obs)])
    entry.source = "after"
    t.rt.publish(news(2, hp=81))
    assert t.rt.execute_one()
    t.rt.publish(news(3, hp=81))
    assert [r.get("lessonSource") for n, r in t.messages if n == "game-checks"] == ["before"]


def test_task_local_choice_is_limited_and_checked_on_later_observation(lab):
    t = lab
    t.driver.facts = lambda sample: {"tick": sample.tick}
    check = {"path": ["tick"], "gte": 3}
    t.submit(tasks=[permit(intent="new", expect=check, checkMs=800)])
    t.rt.publish(news(2, hp=81))
    assert len(t.local.pending) == 1
    t.local.resolve(t.local.pending.popleft())
    assert t.rt.execute_one()
    assert t.writes[0][2] == permit()["options"][1]
    assert not any(n == "game-checks" for n, r in t.messages)
    t.rt.publish(news(2, hp=81))
    assert not any(n == "game-checks" for n, r in t.messages)
    t.rt.publish(news(3, hp=81))
    assert [(r["result"], r["via"]) for n, r in t.messages if n == "game-checks"] == [
        ("observed", "qwen-task")
    ]
    assert not t.rt.execute_one()


def test_revoked_inflight_and_session_scope(lab):
    t = lab
    t.submit(tasks=[permit(intent="one")])
    t.rt.publish(news(2, hp=85))
    question = t.local.pending.popleft()
    t.submit(tasks=[task()])
    t.local.resolve(question)
    assert not t.rt.execute_one()
    t.rt.publish(news(3, hp=80))
    t.rt.publish(news(4, owner=2))
    assert not t.local.active
    t.rt.execute_one()
    assert not t.writes


def test_lost_effect_not_repeated_on_timeout(lab):
    t = lab
    t.driver.facts = lambda sample: {"tick": sample.tick}
    t.submit(tasks=[task(expect={"path": ["tick"], "gt": 9}, checkMs=500)])
    t.rt.publish(news(2, hp=81))
    t.rt.execute_one()
    t.rt.publish(news(3, hp=81))
    t.clock[0] += 1
    t.rt.publish(news(10, hp=81, clock=t.clock[0]))
    assert [r["result"] for n, r in t.messages if n == "game-checks"] == ["not-observed"]


@pytest.mark.parametrize("use_model", [False, True])
@pytest.mark.parametrize(
    "end", [{"event": "contact"}, {"test": {"path": ["mine", "u", "health"], "lte": 75}}]
)
def test_task_ends_in_a_newer_preflight_frame_even_if_condition_later_disappears(lab, use_model, end):
    from test_game_delegation import contact

    t = lab
    spec = permit(intent="scope") if use_model else task()
    t.submit(tasks=[dict(spec, uses=3, until=end)])
    t.rt.publish(news(2, hp=80))
    if use_model:
        t.local.resolve(t.local.pending.popleft())
    t.driver.check.read = lambda *_: news(3, hp=70, extra=[contact()]).world
    assert t.rt.execute_one()
    assert not t.writes and not t.local.active
    t.rt.publish(news(4, hp=85))
    t.rt.publish(news(5, hp=82))
    assert not t.rt.execute_one() and not t.local.pending


def test_active_end_precedes_log(lab):
    from test_game_delegation import contact

    t = lab
    t.submit(tasks=[task(until={"event": "contact"})])
    t.rt.publish(news(2, hp=80))
    active = t.rt.select()[0]
    events = []
    t.driver.withdraw_current = lambda: events.append("withdraw")
    t.rt.log = lambda name, row: events.append(name)
    t.rt.publish(news(3, hp=70, extra=[contact()]))
    assert events[0] == "withdraw" and active.withdrawn


@pytest.mark.parametrize("preflight_tick", [3, 5])
def test_preflight_compares_to_newest_sample_not_selection(lab, preflight_tick):
    from test_game_delegation import contact

    t = lab
    t.rt.publish(news(2, extra=[contact()]))
    t.submit(tasks=[task(uses=2, until={"event": "contact", "subject": "e"})])
    t.rt.publish(news(3, hp=80, extra=[contact()]))

    def concurrent(*_):
        t.rt.publish(news(4, hp=80))
        return news(preflight_tick, hp=80, extra=[contact()]).world

    t.driver.check.read = concurrent
    assert t.rt.execute_one() and not t.writes
    if preflight_tick == 5:
        assert not t.local.active


def test_transient_end_in_a_superseded_driver_read(lab):
    t = lab
    t.submit(tasks=[task(uses=2, until={"test": {"path": ["mine", "u", "health"], "lte": 75}})])
    t.rt.publish(news(2, hp=80))

    def concurrent(*_):
        t.rt.publish(news(4, hp=90))
        return news(3, hp=70).world

    t.driver.check.read = concurrent
    assert t.rt.execute_one() and not t.writes
    t.rt.publish(news(5, hp=85))
    assert not t.local.active and not t.rt.execute_one()


def test_preemption_does_not_mask_the_end_of_a_multi_use_task(lab):
    t = lab
    t.submit(tasks=[task(uses=2, until={"test": {"path": ["mine", "u", "health"], "lte": 75}})])
    t.rt.publish(news(2, hp=80))

    def concurrent(*_):
        t.submit(steps=[{"method": "order-group", "params": {"units": ["u"], "action": "stop"}}])
        return news(3, hp=70).world

    t.driver.check.read = concurrent
    assert t.rt.execute_one() and not t.writes
    assert not t.local.active
    t.driver.check.read = lambda *_: t.rt.latest.world
    t.rt.publish(news(4, hp=90))
    assert t.rt.execute_one()
    t.rt.publish(news(5, hp=85))
    assert not t.rt.execute_one() and [w[2]["action"] for w in t.writes] == ["stop"]
    assert not t.rt.execute_one()

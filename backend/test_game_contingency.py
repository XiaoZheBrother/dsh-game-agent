"""A second adapter, a fake clock, and the real dispatch queue. No game secrets."""

import json
import threading
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from game_advisor import Advisor
from game_crew import assemble
from game_realtime import Runtime
from test_game_crew import toy
from test_realtime_delivery import Table, eventually, frame


@pytest.fixture()
def table(tmp_path, request):
    calls, log, clock, answers = [], [], [100.0], []
    game = Table()
    game.supported_events = {"change", "damage"}
    if getattr(request, "param", None) == "observe":
        game.operation_facts = lambda world: dict(
            lanes={"1": ["berry"]}, members={}, cash=world["frame"], active={},
            supply={"mode": "possible", "links": {"orchard": {"trees": 1, "pickers": 0}}},
        )
        game.supported_events.update(("focus-met", "supply-review", "advice"))
    game.facts = lambda s: {"counter": s.tick, "present": bool(s.world.get("visible"))}
    rt = Runtime(game, lambda n, r: log.append((n, r)), clock=lambda: clock[0])

    def update(n, seen=True):
        s = replace(frame(n, ("blue",) if seen else ()), clock=clock[0])
        rt.publish(s)
        return s

    def run(text, *_):
        calls.append(json.loads(text.splitlines()[-1]))
        return json.dumps(answers.pop(0) if answers else {"goal": "unchanged"})

    update(1)
    a = Advisor(rt, NS(thread="advisor", run=run, close=lambda: None), "", rt.log)
    crew = assemble(rt, toy(), {k: NS(thread=k) for k in toy().members}, game, tmp_path, "", rt.log,
                    event_driven=True, advisor=a)
    primary = crew.loops["left"]

    def observe():
        sample, cursor = rt.snapshot()
        primary.begin_cycle(sample)
        primary.watch.mark(sample, cursor)
        return json.loads(primary.compose(sample, cursor)[0])

    try:
        yield NS(**locals())
    finally:
        rt.finish()
        a.close()
        crew.join()


@pytest.mark.parametrize("filter_by", [{"subject": "blue"}, {"subjects": ["red", "blue"]}])
def test_strategic_condition_is_not_a_grant_or_a_timer(table, filter_by):
    t = table
    clause = {"event": "damage", **filter_by}
    plan = {"owner": "left", "if": "hazard", "consider": "choose a response"}
    t.answers.append({"goal": "test", "contingencies": [plan], "reviewOn": [clause]})
    t.observe()
    eventually(lambda: t.a.current(t.rt.latest))
    assert any(r.get("considerBy") == ["left"] for r in t.rt.events)
    for n, delay in enumerate((.2, 9.9, 10.1, 30, 31), 2):
        t.clock[0] = 100 + delay
        t.rt.emit("damage", ids=["other"], tick=n)
        t.update(n)
        assert t.observe()["strategy"]["advice"]["contingencies"] == [plan]
    assert not t.a.pending and len(t.calls) == 1
    t.rt.emit("damage", ids=["blue"], tick=7)
    t.update(7)
    # Even when primary had explicitly subscribed to something different.
    t.primary.watch.sleep({"stopOn": ["change"], "durationMs": 0}, len(t.rt.events), [])
    assert t.primary.watch.wake["reason"] == "strategy-review"
    t.observe()
    eventually(lambda: len(t.calls) == 2)
    assert t.calls[-1]["reviewFor"]["when"] == clause
    assert t.calls[-1]["reviewFor"]["frame"] == 7
    assert not t.rt.by_id and not t.game.started.is_set()


def test_short_lived_visible_change_wakes_once_before_interval(table):
    t = table
    t.answers.append({"goal": "track", "reviewOn": [{"test": {"path": ["present"], "eq": False}}]})
    t.observe()
    eventually(lambda: t.a.current(t.rt.latest))
    t.clock[0] += .2
    t.update(2, False)
    t.update(3)
    t.observe()
    eventually(lambda: len(t.calls) == 2)
    assert t.calls[1]["reviewFor"]["frame"] == 2
    assert t.calls[1]["observation"]["now"]["frame"] == 3
    for n in range(4, 11):
        t.update(n, False)
        t.observe()
    assert not t.a.pending and len(t.calls) == 2


def test_supplement_reports_new_cursor_but_does_not_extend_command_authority(table):
    t = table
    t.a.evidence = lambda state: {}
    current = t.rt.latest
    t.primary.begin_cycle(current)
    t.primary.observed_cursor = 0
    poll = t.primary.updates(current, 0, kinds={"damage"})
    t.update(2)
    t.rt.emit("damage", ids=["blue"], tick=2)
    report = poll()
    assert report["observedThrough"] == 1 and t.primary.observed_cursor == 0
    t.a.watch.arm(t.rt.latest, report["observedThrough"],
                  {"requestId": "old", "advice": {"reviewOn": [{"event": "damage"}]}})
    t.update(3)
    assert t.a.watch.due(t.rt.latest) == (True, None)


def test_standing_true_test_requires_a_new_edge_and_expiry_releases_watch(table):
    t = table
    t.answers.append({"goal": "observe", "reviewOn": [{"test": {"path": ["counter"], "gt": 0}}]})
    t.observe()
    eventually(lambda: t.a.current(t.rt.latest))
    t.update(2)
    t.observe()
    assert not t.a.pending and len(t.calls) == 1
    t.clock[0] += 92
    t.update(3)
    t.rt.emit("damage", ids=["new"], tick=3)
    t.observe()
    eventually(lambda: len(t.calls) == 2)
    assert "reviewFor" not in t.calls[-1]


def test_same_tick_older_cursor_does_not_take_a_later_signal(table):
    t = table
    origin, through = t.rt.snapshot()
    event = t.rt.emit("damage", ids=["blue"], tick=1)
    t.update(3)
    t.a.watch.arm(origin, through, {"requestId": "old", "advice": {"reviewOn": [{"event": "damage"}]}})
    assert t.a.watch.due(t.rt.latest, take=True, through=through) == (True, None)
    _, signal = t.a.watch.due(t.rt.latest, take=True, through=event["index"])
    assert signal["frame"] == 1 and signal["event"] == event["index"]
    assert t.a.watch.due(t.rt.latest) == (False, None)


def test_queued_questions_retain_priority_but_do_not_consume_strategic_review(table):
    t = table
    t.answers.append({"goal": "wait", "reviewOn": [{"event": "damage"}]})
    t.observe()
    eventually(lambda: t.a.current(t.rt.latest))
    t.rt.emit("damage", ids=["blue"], tick=2)
    t.update(2)
    with t.a.cv:
        t.a.ask({"method": "guide", "params": {"question": "how"}}, 1)
        t.observe()
        t.a.ask({"method": "consult", "params": {"question": "why"}}, 2)
    eventually(lambda: len(t.calls) == 4)
    assert [p["kind"] for p in t.calls] == ["strategy", "guide", "consult", "strategy"]
    assert ["reviewFor" in p for p in t.calls] == [False, False, False, True]


def test_slow_plan_cannot_queue_a_blind_second_review(table):
    t = table
    started, release = threading.Event(), threading.Event()
    original = t.a.actor.run

    def slow(*args):
        started.set()
        release.wait(1)
        return original(*args)

    t.a.actor.run = slow
    t.answers.append({"goal": "wait", "reviewOn": [{"event": "damage", "subject": "blue"}]})
    t.observe()
    assert started.wait(1)
    t.clock[0] += 32
    t.rt.emit("damage", ids=["other"], tick=2)
    t.update(2)
    t.observe()
    assert not t.a.pending
    release.set()
    eventually(lambda: t.a.current(t.rt.latest))
    assert len(t.calls) == 1


@pytest.mark.parametrize("bad", [
    {"reviewOn": [{"afterMs": 10000}]}, {"reviewOn": [{"event": "unknown"}]},
    {"reviewOn": [{"event": "damage", "method": "roll"}]},
    {"reviewOn": [{"event": "damage", "subjects": []}]},
    {"reviewOn": [{"event": "damage", "subjects": ["x"], "subject": "y"}]},
    {"contingencies": [{"owner": "voice", "if": "visible", "consider": "roll"}]},
    {"contingencies": [{"owner": "left", "if": "visible", "consider": "roll", "steps": []}]},
])
def test_invalid_advice_never_arms_an_action_or_a_timer(table, bad):
    t = table
    t.answers.append(dict(goal="ok", **bad))
    t.observe()
    eventually(lambda: any(n == "strategy" and r["status"] == "error" for n, r in t.log))
    assert not t.rt.by_id and not t.a.current(t.rt.latest)


@pytest.mark.parametrize("table", ["observe"], indirect=True)
def test_strategy_gets_condition_and_supply_edges_once_alongside_a_public_event(table):
    t = table
    target = dict(id="observation", question="ready?", until={"path": ["cash"], "gte": 2})
    t.answers.append(dict(goal="decide what to do", reviewOn=[{"event": "damage"}], follow=[target]))
    t.observe()
    eventually(lambda: t.a.current(t.rt.latest))
    assert t.rt.operations.supply.follow
    t.rt.emit("damage", tick=2)
    t.clock[0] += 60
    s = t.update(2)
    ticket = t.rt.operations.read(s)["supply"]["open"][0]["id"]
    t.answers.append(dict(goal="leave it", dismiss=[{"id":ticket,"reason":"not relevant now"}]))
    _, pending = t.rt.strategy_watch.due(s)
    assert pending["when"] == {"event": "damage"}
    assert [n["when"]["event"] for n in pending["concerns"]] == ["supply-review", "focus-met"]
    assert pending["concerns"][-1]["question"] == target["question"]
    t.observe()
    eventually(lambda: t.a.current(t.rt.latest)["frame"] == 2)
    assert t.calls[-1]["reviewFor"] == pending
    s = t.update(3)
    assert "open" not in t.rt.operations.read(s)["supply"]
    assert not t.rt.strategy_watch.due(s)[1]
    assert not t.rt.by_id


@pytest.mark.parametrize("table", ["observe"], indirect=True)
def test_delayed_observations_coalesce_and_no_superseded_adoption(table):
    t = table
    started, release = threading.Event(), threading.Event()
    prior = t.a.actor.run

    def blocked(*args):
        started.set()
        release.wait(2)
        return prior(*args)

    t.a.actor.run = blocked
    def cond(name, val):
        return dict(id=name, question="?", until={"path":["cash"],"gte":val})

    t.answers.append(dict(goal="stale", follow=[cond("wrong", 7)]))
    t.rt.operations.supply.adopt(dict(follow=[cond("second", 2), cond("third", 3)]), set(), 1)
    t.observe()
    assert started.wait(1)
    for i in [2, 3]:
        t.update(i)
        t.observe()
    t.a.ask({"method":"consult","params":{"question":"something else"}}, 4)
    release.set()
    eventually(lambda: len(t.calls) == 3)
    assert t.calls[1]["kind"] == "consult"
    assert [row["ids"] for row in t.calls[-1]["reviewFor"]["concerns"]] == [["second"], ["third"]]
    assert not t.rt.operations.supply.follow and not t.rt.by_id


def test_focus_after_review_cannot_erase_the_latched_strategic_signal():
    from game_advisor import _coalesce
    hit = dict(requestId="review-one", frame=2, event=20, when={"event": "damage"})
    met = dict(frame=3, event=21, when={"event": "focus-met"}, ids=["question"])
    signal = dict(met, concerns=[met])
    expected = dict(hit, concerns=[met])
    assert _coalesce(hit, signal) == _coalesce(signal, hit) == expected
    assert _coalesce(expected, signal) == expected


@pytest.mark.parametrize("table", ["observe"], indirect=True)
@pytest.mark.parametrize("event", ["focus-met", "supply-review", "advice"])
def test_no_reader_can_wake_a_command_or_cancel_one(table, event):
    t = table
    t.primary.watch.validate({"stopOn": [event]})
    if event != "advice":
        t.a.watch.validate([], [{"event": event}])
    for item in ({"when": {"event":event}}, {"stopOn":[event]}):
        spec = dict(method="roll", params={}, **item)
        with pytest.raises(ValueError, match="wake event"):
            t.primary.executable_steps([deepcopy(spec)])
        with pytest.raises(ValueError, match="wake event"):
            t.rt.enqueue("1.1", spec, t.rt.latest)
    with pytest.raises(ValueError, match="wake event"):
        t.rt.enqueue("1.1", dict(method="roll", params={}, cancelOn=[event]), t.rt.latest)
    assert not t.rt.by_id

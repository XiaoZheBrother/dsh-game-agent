"""An unrelated tabletop game and RA2 both exercise the same actor-owned actions."""

from threading import Thread, Event
from unittest.mock import Mock
import json

import pytest

from game_loop import parse_choice
from game_session_log import read_stream
import test_game_crew
from test_realtime_delivery import frame, eventually


desk = test_game_crew.desk


def active(desk):
    for a in desk.actors.values():
        a.opts = {"model": "shared"}
    desk.table.fast_signals = {"change"}
    desk.table.facts = lambda s: {"dice": s.world.get("dice", {})}
    loop = desk.make().loops["left"]
    loop.begin_cycle(desk.rt.latest)
    loop.observed_cursor = len(desk.rt.events)
    return loop


def play(rt, n, **values):
    s = frame(n)
    s.world.update(values)
    rt.publish(s)


def test_no_early_roll_trigger_while_model_busy(desk):
    loop = active(desk)
    rt = desk.rt
    ask = parse_choice('{"method":"roll","react":true,"when":{"test":{"path":["dice","x"],"gte":3}}}')
    jobs, _, _ = loop.issue(ask, rt.latest)
    assert not rt.execute_one() and not jobs[0].finished.is_set()
    play(rt, 2, dice={"x": 1})
    assert not rt.execute_one()
    small = rt.enqueue("2.1", {"method": "count"}, rt.latest)
    play(rt, 3, dice={"x": 4})
    assert rt.execute_one() and jobs[0].finished.is_set() and not small.finished.is_set()
    assert rt.execute_one() and small.finished.is_set()
    play(rt, 4, dice={"x": 4})
    assert not rt.execute_one()
    assert jobs[0].receipt["status"] == "submitted"


def test_subject_must_match_same_event(desk):
    loop = active(desk)
    rt = desk.rt
    jobs, _, _ = loop.issue(
        parse_choice('{"method":"roll","react":true,"when":{"event":"change","subject":"foo"}}'), rt.latest
    )
    rt.emit("change", ids=["else"])
    assert not rt.execute_one()
    rt.emit("other", ids=["foo"])
    assert not rt.execute_one()
    rt.emit("change", ids=["foo"])
    assert rt.execute_one() and jobs[0].finished.is_set()


def test_any_named_subject_triggers_one_direct_action_on_the_same_new_event(desk):
    loop = active(desk)
    rt = desk.rt
    rt.emit("change", ids=["a"])
    jobs, _, _ = loop.issue(
        parse_choice('{"method":"roll","react":true,"when":{"event":"change","subjects":["a",2]}}'),
        rt.latest,
    )
    rt.emit("change", ids=["else"])
    rt.emit("other", ids=["a"])
    assert not rt.execute_one()
    rt.emit("change", ids=["else", "2"])
    assert rt.execute_one() and jobs[0].receipt["status"] == "submitted"
    rt.emit("change", ids=["a", 2])
    assert not rt.execute_one()


def test_multi_subject_condition_in_group_order_survives_preflight(desk):
    from ra2_realtime import Ra2
    from ra2_travel import expand_steps

    loop = active(desk)
    loop.tools.expand_steps = expand_steps
    loop.tools.supported_events = {"damage"}
    desk.table.validate_condition = Ra2.validate_condition

    def move(x, y):
        return {"method": "order-group", "params": {
            "action": "move", "units": ["a", "b"], "cell": {"x": x, "y": y}}}

    condition = {"event": "damage", "subjects": ["a", "b"]}
    commands = [move(43, 51), dict(move(51, 54), react=True, when=condition, expiresMs=45000)]
    compiled = loop.executable_steps(commands)
    assert len(compiled) == 2 and compiled[1]["when"] == condition
    assert compiled[1]["params"] == move(51, 54)["params"]
    Ra2.validate_condition(compiled[1]["when"])


@pytest.mark.parametrize("rule", [
    {"subjects": ["a"]},
    {"event": "change", "subjects": []},
    {"event": "change", "subjects": [True]},
    {"event": "change", "subjects": [1, "1"]},
    {"event": "change", "subjects": "a"},
    {"event": "change", "subject": "b", "subjects": ["a"]},
])
def test_malformed_subject_filter_cannot_issue_part_of_the_batch(desk, rule):
    loop = active(desk)
    with pytest.raises(ValueError):
        loop.issue({"steps": [{"method": "roll"}, {"method": "roll", "when": rule}]}, desk.rt.latest)
    assert not desk.rt.by_id


def test_subjects_are_only_allowed_in_a_queued_actions_condition(desk):
    loop = active(desk)
    with pytest.raises(ValueError):
        loop.executable_steps([{"method": "roll", "subjects": ["a"]}])
    with pytest.raises(ValueError):
        loop.executable_steps([{"method": "wait", "when": {"event": "change", "subjects": ["a"]}}])
    with pytest.raises(ValueError):
        parse_choice('{"method":"roll","subjects":["a"]}')


def test_front_can_enter_when_speech_is_retrying_even_with_passive_waiter(desk):
    loop = active(desk)
    pool = loop.admission
    # A controller's reserved opportunity must not bypass the model budget.
    assert pool is not None
    pool.retry("eyes")
    roles = desk.roles.members
    done = []
    t = Thread(target=lambda: done.append(pool.admit(roles["eyes"], 0)), daemon=True)
    t.start()
    eventually(lambda: "eyes" in pool.waiters)
    g = Thread(target=lambda: done.append(pool.admit(roles["left"], 0)), daemon=True)
    g.start()
    try:
        g.join(0.5)
        assert not g.is_alive() and t.is_alive()
    finally:
        pool.done("eyes")
        g.join(1)
        t.join(1)


def test_complete_addressed_order_released_before_explanation_and_never_twice(desk):
    loop = active(desk)
    rt = desk.rt

    def ask(text, paths, effort, emit, poll):
        line = '{"commit":1,"steps":[{"method":"roll"}]}'
        emit("x", line[:-1])
        assert not rt.by_id
        emit("x", line[-1:] + "\n")
        assert rt.execute_one()
        return line + '\n{"note":"new colour"}'

    loop.actor.stream_updates = ask
    answer, released, spoken, warning = loop.decide(rt.latest, 0, "", [])
    assert not warning and released
    loop.act(answer, rt.latest, 0, released=released, spoken=spoken)
    assert len(rt.by_id) == 1 and not rt.pending and not rt.execute_one()


def test_supplement_arrives_for_new_subject_without_repeated_interrupt(desk):
    loop = active(desk)
    rt = desk.rt

    def ask(text, paths, effort, emit, poll):
        play(rt, 2)
        rt.emit("change", ids=["a"])
        assert poll()["transitions"]["change"]["n"] == 1
        rt.emit("change", ids=["a"])
        assert not poll()
        rt.emit("hud", lines=[{"text": "the clock"}])
        assert poll()["hud"][0]["lines"][0]["text"] == "the clock"
        return "{}"

    loop.actor.stream_updates = ask
    loop.decide(rt.latest, 0, "", [])
    assert not rt.by_id


@pytest.mark.parametrize(
    "misplaced", ['"react":true', '"when":{"event":"change"}', '"expiresMs":80', '"after":"previous"']
)
def test_never_drop_misplaced_guard_even_in_a_stream(desk, misplaced):
    from game_turn import Turn

    line = "{" + misplaced + ',"steps":[{"method":"roll"}]}'
    with pytest.raises(ValueError):
        parse_choice(line)
    commit = Mock()
    turn = Turn(1, parse_choice, commit, control_only=True)
    message = '{"commit":1,' + line[1:]
    turn.feed("id", message + "\n")
    with pytest.raises(ValueError):
        turn.finish(message)
    commit.assert_not_called()


def test_unknown_relation_or_incomplete_count_cannot_authorize(desk):
    from game_conditions import matches
    from ra2_realtime import Ra2

    play(desk.rt, 2, entities=[{"id": 3}, {"id": 4, "relation": "unknown"}, {"id": 5, "relation": "enemy"}])
    facts = Ra2.facts(desk.rt.latest)
    assert not matches({"path": ["seen", "3", "relation"], "ne": "ally"}, facts)
    assert not matches({"path": ["seen", "4", "relation"], "ne": "ally"}, facts)
    for path in ["type", "relation", "invalid"]:
        assert not matches({"count": "seen", "where": {"path": [path], "eq": "ally"}, "eq": 0}, facts)
    assert matches({"count": "seen", "where": {"path": ["relation"], "eq": "enemy"}, "gte": 1}, facts)
    assert not matches({"count": "seen", "where": {"path": ["relation"], "eq": 2}, "eq": 0}, facts)


def test_roster_filter_can_count_by_public_id_as_objects_leave_view(desk):
    from game_conditions import event_matches, level
    from ra2_realtime import Ra2

    def member(group, uid):
        return {"count": group, "where": {"path": ["id"], "eq": uid}, "gte": 1}

    rule = {"event": "left-view", "subject": "8", "test": member("seen", "7")}
    play(desk.rt, 2, owned=[{"id": 2}], entities=[{"id": 2}, {"id": 7, "relation": "unknown"}])
    facts = Ra2.facts(desk.rt.latest)
    assert event_matches({"kind": "left-view", "ids": ["8"]}, rule)
    assert level(rule["test"], facts) is True
    assert level(member("mine", "2"), facts) is True
    assert level(member("seen", "2"), facts) is False
    assert level(member("seen", "8"), facts) is False
    assert level({"path": ["seen", "7", "relation"], "eq": "enemy"}, facts) is None
    play(desk.rt, 3, owned=[{"id": 2}], entities=[])
    assert level(rule["test"], Ra2.facts(desk.rt.latest)) is False


def test_late_reaction_may_not_erase_newer_order(desk):
    active(desk)
    rt = desk.rt
    desk.table.travel = lambda request: ({"a"}, None)
    play(rt, 2, dice={"x": 1})
    sample = rt.latest
    cursor = len(rt.events)
    react = {"method": "roll", "react": True, "when": {"test": {"path": ["dice", "x"], "gt": 0}}}
    r = rt.enqueue("1", react, sample, observed_cursor=cursor)
    future = rt.enqueue("2", dict(react, when={"event": "change"}), sample, observed_cursor=cursor)
    assert rt.execute_one()
    assert r.receipt["status"] == "submitted"
    late = rt.enqueue("3", react, sample, observed_cursor=cursor)
    assert not rt.execute_one() and late.receipt["status"] == "not-sent"
    assert not future.finished.is_set()
    rt.emit("change")
    assert rt.execute_one() and future.receipt["status"] == "submitted"
    depends = rt.enqueue("4", dict(react, after="2"), sample, observed_cursor=cursor)
    assert rt.execute_one() and depends.receipt["status"] == "submitted"


def test_conditional_camera_is_silent_until_accepted(desk):
    loop = active(desk)
    loop.camera = Mock()
    jobs, *_ = loop.issue(
        parse_choice('{"method":"look","react":true,"when":{"event":"change"}}'), desk.rt.latest
    )
    assert not desk.rt.execute_one()
    loop.camera.change.assert_not_called()
    desk.rt.emit("change")
    assert desk.rt.execute_one() and jobs[0].receipt["status"] == "submitted"
    loop.camera.change.assert_called_once_with([])


def test_new_subject_and_kind_survive_coalescing(desk):
    loop = active(desk)
    rt = desk.rt
    poll = loop.updates(rt.latest, len(rt.events), kinds=(), fast={"change", "broken"})
    play(rt, 2)
    for kind, unit, new in [
        ("change", "a", True),
        ("change", "a", False),
        ("change", "b", True),
        ("broken", "a", True),
        ("change", "b", False),
    ]:
        rt.emit(kind, ids=[unit])
        assert bool(poll()) is new


def test_trigger_tracks_the_exact_eligible_event(desk):
    active(desk)
    rt = desk.rt
    rt.enqueue("1", {"method": "roll"}, rt.latest)
    rt.enqueue(
        "2",
        {"method": "roll", "react": True, "when": {"event": "hud"}, "after": "1", "afterObservation": True},
        rt.latest,
    )
    assert rt.execute_one()
    play(rt, 2)
    match = rt.emit("hud", tick=2)
    rt.emit("hud", tick=1)
    assert rt.execute_one()
    desk.log.close()
    assert [row["event"] for row in read_stream(desk.root, "triggers")] == [match["index"]]


def test_expiry_withdrawal_and_deduplication(desk):
    active(desk)
    rt = desk.rt
    req = {"method": "roll", "react": True, "when": {"event": "change"}}
    x = rt.enqueue("x", req, rt.latest)
    assert rt.enqueue("x", req, rt.latest) is x
    rt.cancel(["x"])
    y = rt.enqueue("y", dict(req, expiresMs=0), rt.latest)
    rt.emit("change")
    assert not rt.execute_one()
    assert all(job.receipt["status"] == "not-sent" for job in (x, y))
    assert rt.enqueue("x", req, rt.latest) is x
    assert not desk.table.started.is_set()


@pytest.mark.parametrize("operation", ["look", "roll"])
def test_new_registration_while_first_write_in_progress(desk, operation):
    loop = active(desk)
    rt = desk.rt
    loop.camera = Mock()
    writing, finish = Event(), Event()
    desk.table.travel = lambda req: ({"a"}, None) if req["method"] == "roll" else (set(), None)

    def execute(req, *_):
        writing.set()
        assert finish.wait(2)
        return {"status": "submitted"}

    desk.table.execute = execute
    play(rt, 2, dice={"x": 1})
    req = {"method": operation, "react": True, "when": {"test": {"path": ["dice", "x"], "gt": 0}}}
    jobs, *_ = loop.issue({"steps": [req]}, rt.latest)
    t = Thread(target=rt.execute_one, daemon=True)
    t.start()
    try:
        assert writing.wait(1)
        if operation == "look":
            loop.issue({"follow": ["new"]}, rt.latest)
        else:
            y = rt.enqueue("next", req, rt.latest, observed_cursor=0)
    finally:
        finish.set()
        t.join(1)
    assert jobs[0].receipt["status"] == "submitted"
    if operation == "look":
        loop.camera.change.assert_called_once_with(["new"])
    else:
        assert not rt.execute_one()
        assert y.receipt["status"] == "not-sent"


def test_misplaced_test_and_nested_condition_fail_closed(desk):
    from ra2_travel import expand_steps

    loop = active(desk)
    loop.tools.expand_steps = expand_steps
    for step in [
        {"method": "roll", "react": True, "when": {"event": "change"}, "subject": "x"},
        {"method": "act", "params": {"action": "move", "react": True, "when": {"event": "change"}}},
        {"method": "batch", "params": {"orders": [{"action": "move", "when": {"event": "change"}}]}},
        {"method": "batch", "params": {"orders": [{"action": "move", "subjects": ["x"]}]}},
        {"method": "act", "params": {"action": "move", "subjects": ["x"]}},
        {
            "method": "place-building",
            "params": {"afterOrders": [{"action": "produce", "when": {"event": "change"}}]},
        },
        {"method": "act", "params": {"action": "move", "event": "change"}},
        {"method": "act", "params": {"action": "move", "expiresMs": 0}},
    ]:
        with pytest.raises(ValueError):
            loop.issue({"steps": [step]}, desk.rt.latest)
    with pytest.raises(ValueError):
        parse_choice('{"method":"act","event":"change"}')
    assert not desk.rt.by_id


def test_priority_events_do_not_spend_front_reserve_on_the_other_controller(desk):
    from game_admission import Ticket

    for actor in desk.actors.values():
        actor.opts = {"model": "shared"}
    desk.table.fast_signals = {"change"}
    loop = desk.make(request_pacing={"shared": {"starts": 2, "windowSec": 60, "reserve": 1}}).loops["left"]
    pool = loop.admission
    pool.waiters = {"right": Ticket("right", 0, 0, True), "left": Ticket("left", 0.5, 0, True)}
    desk.rt.emit("change")
    assert pool._head().name == "left"
    assert pool.waiters["right"].urgent is None


def test_backoff_queues_facts_without_interrupting_the_retry_or_the_writer(desk):
    from time import monotonic
    from unittest.mock import patch
    from game_match_actor import MatchActor, TerraTask

    loop = active(desk)
    rt = desk.rt
    actor = object.__new__(MatchActor)
    actor.cancel, actor.logger, actor._emit = Event(), None, None
    actor._answers, actor.thread, actor._turn_id = set(), "t", "here"
    actor._steer_id, actor.seq, actor.send = None, 100, Mock()
    actor._updates = loop.updates(rt.latest, len(rt.events), kinds=(), fast={"change"})
    actor._updates.discrete = True

    def reply(method, **extra):
        return dict(method=method, params={"threadId": "t", "turnId": "here", **extra})

    def inbound(packet):
        with patch.object(TerraTask, "event", return_value=packet):
            actor.event(monotonic() + 1)

    rt.enqueue("arm", {"method": "roll", "react": True, "when": {"event": "change"}}, rt.latest)
    # The real transport already queued a retry while a new update was arriving.
    from queue import Queue

    actor.events = Queue()
    actor.events.put(reply("error", error={"codexErrorInfo": "rateLimitExceeded"}, willRetry=True))
    play(rt, 2)
    rt.emit("change", ids=["p"])
    assert actor.event(monotonic() + 1)["method"] == "error"
    inbound(reply("notice"))
    assert rt.execute_one()
    play(rt, 3)
    rt.emit("change", ids=["q"])
    inbound(reply("item/started", turnId="old", item={"type": "reasoning"}))
    inbound(reply("notice"))
    actor.send.assert_not_called()
    # Only a resumed provider item on this exact turn makes steering useful again.
    inbound(reply("item/started", item={"type": "reasoning"}))
    inbound(reply("notice"))
    actor.send.assert_called_once()
    call = actor.send.call_args.args[0]
    assert call["method"] == "turn/steer" and call["params"]["expectedTurnId"] == "here"
    fragment = call["params"]["input"][0]["text"].split("\n", 1)[-1]
    import json

    assert json.loads(fragment)["now"]["frame"] == 3
    assert json.loads(fragment)["transitions"]["change"]["n"] == 2
    assert not rt.execute_one()


def test_backoff_of_a_closed_turn_never_blocks_a_different_turn():
    from time import monotonic
    from unittest.mock import patch
    from game_match_actor import MatchActor, TerraTask

    actor = object.__new__(MatchActor)
    actor._turn_id, actor.thread = "before", "local"
    actor._answers, actor.cancel, actor._steer_id = set(), Event(), None
    actor.logger, actor.send, actor.seq = None, Mock(), 1
    actor._updates = lambda: None
    packet = dict(
        method="error",
        params=dict(
            threadId="local", turnId="before", willRetry=True, error={"codexErrorInfo": "rateLimitExceeded"}
        ),
    )
    with patch.object(TerraTask, "event", return_value=packet):
        actor.event(monotonic() + 1)
    actor._updates = lambda: dict(now={"frame": 42}, step=7, transitions={})
    actor._turn_id = "next"
    with patch.object(TerraTask, "event", return_value={"method": "notice"}):
        actor.event(monotonic() + 1)
    actor.send.assert_called_once()

@pytest.mark.parametrize("name", ["requests", "orders", "unknownNextGameFormat"])
def test_unrecognized_command_envelope_is_not_a_silent_pass_or_partial_issue(desk, name):
    loop = active(desk)
    payload = {name: [{"method": "roll"}], "steps": [{"method": "roll"}], "cancel": ["1.1"]}
    with pytest.raises(ValueError, match="steps"):
        loop.read_choice(json.dumps(payload))
    assert not desk.rt.by_id
    # Do not turn proposals, plans or text from other roles into actions.
    assert loop.read_choice('{"plan":"roll","note":"count"}') == {"plan": "roll", "note": "count"}
    assert loop.read_choice("{}") == {}


def test_controller_gets_actual_format_and_not_sent_after_unrecognized_requests(desk):
    loop = desk.make().loops["left"]
    received = []

    def ask(wire, *a, **kw):
        packet = json.loads(wire.splitlines()[-1])
        received.append(packet)
        if len(received) == 1:
            return '{"requests":[{"method":"roll"}],"plan":"already rolled","wait":{"durationMs":0}}'
        if len(received) == 2:
            return '{"steps":[{"method":"roll"}],"wait":{"durationMs":0}}'
        desk.rt.finish(result={"outcome": "complete"})
        return "{}"

    loop.actor.run = ask
    loop.play()
    assert len(received) == 3
    warning = received[1]["toolsReturned"][-1]
    assert warning["status"] == "not-sent" and warning["step"] == received[0]["step"]
    assert "requests" in warning["reason"] and "steps" in warning["reason"]
    assert "steps" in received[2]["replyFormat"]
    assert "already rolled" not in str(received[1])
    assert list(desk.rt.by_id) == [str(received[1]["step"]) + ".1"]
    assert [r["step"] for r in read_stream(desk.root, "denied")] == [received[0]["step"]]


def test_no_replay_or_cancellation_from_bad_tail_after_commit(desk):
    loop = active(desk)
    text = '{"commit":1,"steps":[{"method":"roll"}]}'

    def ask(message, paths, effort, emit, poll):
        emit("x", text + "\n")
        assert len(desk.rt.by_id) == 1
        return text + '\n{"requests":[{"method":"roll"}],"cancel":["1.1"]}'

    loop.actor.stream_updates = ask
    actual, jobs, spoken, warning = loop.decide(desk.rt.latest, 0, "", [])
    assert jobs and warning
    loop.act(actual, desk.rt.latest, 0, released=jobs, spoken=spoken)
    assert list(desk.rt.by_id) == ["1.1"]
    assert desk.rt.execute_one() and not desk.rt.execute_one()


def test_crew_scope_visible_without_teaching_moves(desk):
    from ra2_crew import roles
    desk.roles = roles({"attack", "repair", "produce", "camera", "move"}, False)
    from game_crew import assemble
    from types import SimpleNamespace
    actors = {key: SimpleNamespace(thread=key) for key in desk.roles.members}
    group = assemble(desk.rt, desk.roles, actors, desk.table, desk.root, "context", desk.log)
    for key, player in group.loops.items():
        player.begin_cycle(desk.rt.latest)
        msg, _ = player.compose(desk.rt.latest, 0)
        packet = json.loads(msg)
        if not player.role.controls:
            assert "replyFormat" not in packet
            continue
        hint = packet["replyFormat"]
        assert "steps" in hint and ("repair" in hint) == (key == "base")
        assert ("attack" in hint) == (key == "front")
        assert "1046816" not in hint and "NAPSYB" not in hint

@pytest.mark.parametrize('body', [
    '{"commit":STEP,"requests":[{"method":"roll"}]}\n{"note":"held"}',
    '{"commit":STEP,"steps":[{"method":"roll"}],"note":"held"}\n{"note":"held"}',
    '{"steps":{"method":"roll"}}',
    '{"steps":[{"action":"roll"}]}',
    '{"commit":STEP,"method":"roll","steps":null,"cancel":["1.1"]}',
    '{"commit":STEP,"method":"roll","steps":[]}',
    '{"commit":STEP,"method":"roll","steps":false}',
])
def test_bad_shape_keeps_fresh_feedback_without_ending_game(desk, body):
    loop = desk.make().loops["left"]
    seen = []

    def ask(wire, _paths, _effort, emit, _poll):
        packet = json.loads(wire.splitlines()[-1])
        seen.append(packet)
        if len(seen) > 3:
            desk.rt.finish(result={"outcome": "complete"})
            return "{}"
        text = body.replace("STEP", str(packet["step"]))
        emit("x", text)
        return text

    loop.actor.stream_updates = ask
    loop.play()
    assert len(seen) == 4 and not desk.rt.by_id
    for prev, cur in zip(seen, seen[1:]):
        item, = cur["toolsReturned"]
        assert item["step"] == prev["step"] and item["status"] == "not-sent"
    assert len(read_stream(desk.root, "denied")) == 3
    assert not read_stream(desk.root, "commits")

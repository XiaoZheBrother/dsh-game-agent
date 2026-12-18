"""A tabletop game exercises the match scheduler without any real game or provider."""

import json
from dataclasses import replace
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from game_admission import Admission, Pace, Window, Ticket
from game_advisor import Advisor
from game_match_actor import MatchActor
from game_loop import parse_choice
from game_progress import Travel
from game_session_log import read_stream
from game_senses import new_reading
from game_turn import Turn
from ra2_campaign import CampaignTools
from ra2_realtime import Ra2
import test_game_crew
from test_game_realtime import sample, unit
from test_realtime_delivery import eventually, frame

desk = test_game_crew.desk


def test_single_action_in_both_stream_orders_preserves_cancel_event_without_replaying():
    action = {"method": "roll", "stopOn": ["change"]}
    for first, tail in (
        (dict(commit=7, **action), {"say": "yes"}),
        ({"reaction": 7, "say": "yes"}, action),
    ):
        commit = Mock()
        turn = Turn(7, parse_choice, commit)
        row = json.dumps(first) + "\n" + json.dumps(tail)
        turn.feed("first", row)
        turn.feed("first", row)
        assert turn.finish(row)["steps"] == [action]
        assert turn.warning is None
        commit.assert_called_once()
    with pytest.raises(ValueError, match="stopOn"):
        parse_choice('{"steps":[{"method":"roll"}],"stopOn":["change"]}')


def test_condition_invalidated_by_focus_never_issues_dependent_operation():
    driver = Ra2.__new__(Ra2)
    driver.writer, driver.check, driver.actions = Mock(), Mock(), set()
    origin = sample(1)
    factory = dict(unit(), type="NAHAND", kind="building")
    before = dict(
        sample(2).world,
        owned=[factory],
        entities=[],
        production=[{"type": "test", "total": 1, "progress": 1}],
    )
    later = dict(before, frame=3, entities=[factory], production=[])
    driver.check.read.side_effect = [before, later]
    driver.writer.call.side_effect = [{"status": "confirmed", "frame": 3}, {"status": "submitted"}]
    request = dict(method="set-primary", params={"unit": "1"}, when={"product": "test"})
    receipt = driver.execute(request, origin, origin)
    assert receipt["status"] == "partial"
    assert receipt["focus"]["status"] == "confirmed" and receipt["checkedFrame"] == 3
    assert receipt["operation"]["status"] == "not-sent"
    driver.writer.call.assert_called_once()


def test_visually_similar_hud_conditions_can_have_opposite_meanings():
    recent = {"任务进度剩余12个": 103}
    assert not new_reading("任务进度 剩余12个", 105, recent)
    assert new_reading("任务进度剩余11个", 105, recent)
    assert new_reading("任务进度剩余12个", 135, recent)


def prepare(desk):
    desk.table.live_signals = {"hud", "new-round"}
    desk.table.supported_events = {"change", "hud", "new-round"}
    desk.table.travel = lambda req: ({"p"}, Travel(("p",), 3, 0))
    desk.table.positions = lambda s: {"p": s.world.get("pos", 1)}
    desk.table.distance_to = lambda move, cells: abs(move.destination - cells[0])
    desk.table.ready = lambda rule, s: s.world.get("color") == rule["color"]
    loop = desk.make().loops["left"]
    loop.begin_cycle(desk.rt.latest)
    loop.observed_cursor = 0
    return loop


def advance(rt, tick, **state):
    s = frame(tick)
    s.world.update(state)
    rt.publish(s)


def test_actual_arrival_releases_next_without_another_decision(desk):
    loop = prepare(desk)
    rt = desk.rt
    jobs, _, _ = loop.issue(
        parse_choice('{"steps":[{"method":"roll"},{"method":"roll","after":"arrived"}]}'), rt.latest
    )
    assert rt.execute_one()
    assert not rt.execute_one()
    advance(rt, 2, pos=2)
    assert not rt.execute_one()
    advance(rt, 3, pos=3)
    assert rt.execute_one()
    assert not rt.execute_one()
    assert [j.receipt["status"] for j in jobs] == ["submitted", "submitted"]
    assert len(read_stream(desk.root, "cycles")) == 1


def test_later_observation_and_stated_condition_are_both_required(desk):
    loop = prepare(desk)
    rt = desk.rt
    advance(rt, 2, color="green")
    jobs, _, _ = loop.issue(
        parse_choice(
            '{"steps":[{"method":"roll"},{"method":"roll","after":"observed","when":{"color":"green"}}]}'
        ),
        rt.latest,
    )
    assert rt.execute_one()
    assert not rt.execute_one()
    advance(rt, 3, color="red")
    assert not rt.execute_one()
    advance(rt, 4, color="green")
    assert rt.execute_one()
    assert jobs[1].receipt["status"] == "submitted"


def test_chain_invalidated_after_arrival_or_new_input(desk):
    loop = prepare(desk)
    rt = desk.rt
    jobs, _, _ = loop.issue(
        parse_choice(
            '{"steps":[{"method":"roll"},{"method":"roll","after":"arrived"},'
            '{"method":"roll","after":"previous"}]}'
        ),
        rt.latest,
    )
    rt.execute_one()
    advance(rt, 2, pos=3)
    advance(rt, 3, pos=4)
    assert not rt.execute_one()
    assert all(j.receipt["status"] == "not-sent" for j in jobs[1:])


@pytest.mark.parametrize("reason", ["stop", "viewer", "rejected", "before", "terminal"])
def test_pre_authorized_continuation_can_still_be_stopped(desk, reason):
    loop = prepare(desk)
    rt = desk.rt
    first = rt.latest
    if reason == "before":
        rt.emit("change")
    jobs, _, _ = loop.issue(
        parse_choice(
            '{"steps":[{"method":"roll"},{"method":"roll","after":"arrived","stopOn":["change"]}]}'
        ),
        first,
    )
    if reason == "rejected":
        desk.table.execute = lambda *_: {"status": "rejected"}
    assert rt.execute_one()
    if reason == "viewer":
        rt.priority_input({"id": "v"})
    if reason == "stop":
        rt.emit("change")
    if reason == "terminal":
        rt.finish(result="end")
    advance(rt, 2, pos=3)
    assert not rt.execute_one()
    assert jobs[1].receipt["status"] == "not-sent"


@pytest.mark.parametrize(
    "field",
    [
        '"after":"observed"',
        '"stopOn":["fake"]',
        '"stopOn":"change"',
        '"stopOn":[[]]',
        '"afterObservation":true',
    ],
)
def test_bad_continuation_rejects_before_side_effects(desk, field):
    loop = prepare(desk)
    with pytest.raises((TypeError, ValueError)):
        loop.issue(
            parse_choice('{"steps":[{"method":"roll"},{"method":"roll",' + field + "}]}"),
            desk.rt.latest,
        )
    assert not desk.rt.by_id


def test_slot_alignment_burst_and_emergency_reserve():
    w = Window(Pace(4, 30, 1, 2))
    for n in [0, 0, 10]:
        assert w.delay(n, False) == 0
        w.charge(n)
    assert w.delay(11, False) == 19
    assert w.delay(11, True) == 0
    w.charge(11, urgent=True)
    assert w.delay(12, True) == 18
    assert w.delay(30, False) == 0
    assert w.delay(80, False) == 0
    w.charge(80)
    w.charge(80)
    assert w.delay(80, False) == 10


@pytest.mark.parametrize("args", [(1, 0), (3, 30, 3), (3, 20, -1), (False, 10), (3, 10, 0, 4)])
def test_pacing_never_accepts_a_dead_queue(args):
    with pytest.raises(ValueError):
        Pace(*args)


def test_admission_is_match_local_reads_latest_and_releases_on_finish(desk):
    rt, actors = desk.rt, desk.actors
    for key, actor in actors.items():
        actor.opts = {"model": "shared" if key != "voice" else "other"}
        actor.on_throttle = None
    crew = desk.make(request_pacing={"shared": {"starts": 2, "windowSec": 60, "reserve": 1}})
    left, right, eyes, voice = (crew.loops[name] for name in ("left", "right", "eyes", "voice"))
    assert left.admission is right.admission is eyes.admission
    assert voice.admission is not left.admission
    left.before_observation()
    left.begin_cycle(rt.latest)
    assert not left.slot
    passive = Thread(target=eyes.before_observation, daemon=True)
    passive.start()
    eventually(lambda: "eyes" in left.admission.waiters)
    got = []

    def decide(text, *a):
        got.append(text)
        return "{}"

    actors["right"].run = decide
    worker = Thread(target=right.play, daemon=True)
    worker.start()
    eventually(lambda: "right" in left.admission.waiters)
    advance(rt, 25)
    # The writer is not blocked and an emergency displaces a queued routine read.
    rt.enqueue("view/check", {"method": "roll"}, rt.latest)
    assert rt.execute_one()
    rt.emit("hud", lines=[{"text": "new text"}])
    eventually(lambda: got)
    rt.finish()
    worker.join(1)
    passive.join(1)
    assert not worker.is_alive() and not passive.is_alive()
    assert not left.admission.waiters
    assert '"frame":25' in got[0]
    assert read_stream(desk.root, "admission")[-1]["priority"] == "hud"


def test_retry_blocks_siblings_only_and_does_not_reissue(desk):
    rt = desk.rt
    roles = desk.roles.members
    pool = Admission(rt, "shared", None, {"hud"})
    pool.retry("left")
    pool.retry("left")
    got = []
    t = Thread(target=lambda: got.append(pool.admit(roles["right"], 0)), daemon=True)
    t.start()
    eventually(lambda: "right" in pool.waiters)
    rt.emit("hud")
    assert not got
    pool.done("left")
    t.join(1)
    assert len(got) == 1 and not pool.retrying and not rt.by_id


def test_provider_notification_is_scoped_redacted_and_disables_late_steer():
    logs, throttles = [], []
    actor = object.__new__(MatchActor)
    actor._turn_id, actor.thread, actor._steer_id = "this", "t", None
    actor._answers = set()
    actor.logger = lambda name, record: logs.append(record)
    actor.on_throttle = lambda: throttles.append(True)
    error = {"message": "private", "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 429}}}

    def send(method="error", **kw):
        p = dict(turnId="this", threadId="t", error=error, willRetry=True)
        p.update(kw)
        actor._next_event = lambda _: dict(method=method, params=p)
        actor.event(None)

    send(turnId="not this")
    send(threadId="other")
    send(willRetry=False)
    send(error={"codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 500}}})
    assert not throttles
    send()
    assert len(throttles) == 1
    assert "private" not in str(logs)
    send("item/started", item={"id": "final", "type": "agentMessage", "phase": "final_answer"})
    assert actor._answers == {"final"}


@pytest.mark.parametrize(
    "rule",
    [
        {"units": ["p"]},
        {"radius": 0},
        {"visible": []},
        {"product": None},
        {"visible": [""]},
        {"event": ""},
        {"event": "nonexistent"},
        {"afterMs": 1},
        {"arrived": {"x": 2, "y": 3}},
        {"arrived": {"x": 2, "y": 3}, "units": ["1"], "radius": -1},
    ],
)
def test_adapter_modifiers_never_count_as_evidence(desk, rule):
    loop = prepare(desk)
    desk.rt.driver.validate_condition = Ra2.validate_condition
    with pytest.raises(ValueError):
        loop.issue(
            {"steps": [{"method": "roll"}, {"method": "roll", "after": "observed", "when": rule}]},
            desk.rt.latest,
        )
    assert not desk.rt.by_id


def test_late_ocr_native_frame_and_future_marker_do_not_prove_result(desk):
    loop = prepare(desk)
    rt = desk.rt
    desk.table.execute = lambda *_: dict(status="confirmed", checkedFrame=3, frame=10)
    loop.issue(
        parse_choice(
            '{"steps":[{"method":"roll"},{"method":"roll","after":"observed","when":{"event":"hud"}}]}'
        ),
        rt.latest,
    )
    assert rt.execute_one()
    rt.emit("hud", tick=1)
    rt.emit("hud", tick=5)
    rt.emit("hud", tick=10)
    rt.emit("hud")
    advance(rt, 5, pos=3)
    assert not loop.received(rt.latest) and not rt.execute_one()
    advance(rt, 11, pos=3)
    assert not rt.execute_one()
    rt.emit("hud", tick=11)
    assert rt.execute_one()


def test_replaced_parent_cannot_unlock_previous_plan(desk):
    loop = prepare(desk)
    rt = desk.rt
    jobs = loop.issue(
        parse_choice(
            '{"steps":[{"method":"roll"},{"method":"roll","after":"observed","when":{"color":"ok"}}]}'
        ),
        rt.latest,
    )[0]
    assert rt.execute_one()
    rt.enqueue("replace", {"method": "roll"}, rt.latest)
    assert rt.execute_one()
    advance(rt, 3, color="ok")
    assert not rt.execute_one()
    assert jobs[1].receipt["status"] == "not-sent"


def test_followup_updates_use_full_state_even_when_state_returns_to_original(desk):
    loop = prepare(desk)
    rt = desk.rt

    def summarise(s, old):
        result = {"frame": s.tick}
        if not old or old.world.get("phase") != s.world.get("phase"):
            result.update(phase=s.world["phase"])
        return result

    desk.table.state = summarise
    advance(rt, 2, phase="idle")
    s = rt.latest
    poll = loop.updates(s, 0, kinds={"hud"})
    advance(rt, 3, phase="busy")
    rt.emit("hud", lines=[{"text": "A"}], seen=5)
    assert poll()["now"]["phase"] == "busy"
    advance(rt, 4, phase="idle")
    rt.emit("hud", lines=[{"text": "B"}], seen=7)
    assert poll()["now"]["phase"] == "idle"
    rt.emit("hud", lines=[{"text": "B"}], seen=8)
    assert poll() is None
    rt.emit("hud", lines=[{"text": "B"}], seen=235)
    assert poll()["hud"][-1]["seen"] == 235
    loop.previous = s
    assert json.loads(loop.compose(*rt.snapshot())[0])["now"]["phase"] == "idle"


def test_emergency_credit_is_bounded_and_observers_can_age_in(desk):
    pool = Admission(desk.rt, "same", Pace(4, 30, 1, 2), {"hud"})
    w = pool.window
    for i in range(30):
        assert w.delay(i * 10, True) == 0
        w.charge(i * 10, urgent=True)
    assert w.delay(320, False) == 0
    for _ in range(4):
        w.charge(320, urgent=True)
    assert w.delay(350, False) == 0
    pool.waiters = {"eyes": Ticket("eyes", 0, 0, False), "left": Ticket("left", 45, 0, True)}
    desk.rt.emit("hud")
    assert pool._head().name == "eyes"


def test_replayed_hud_does_not_spend_a_second_emergency_slot(desk):
    pool = Admission(desk.rt, "same", Pace(4, 30, 1, 2), {"hud"})
    ticket = Ticket("left", 0, 0, True)
    pool.waiters = {"left": ticket}
    desk.rt.emit("hud", lines=[{"text": "A"}], seen=10)
    assert pool._head().urgent == "hud"
    ticket.urgent = None
    desk.rt.emit("hud", lines=[{"text": "A"}], seen=11)
    assert pool._head().urgent is None


def test_no_unused_credit_on_stale_frames_or_while_throttled(desk):
    rt = desk.rt
    desk.actors["left"].opts = {"model": "shared"}
    loop = desk.make(request_pacing={"shared": {"starts": 1, "windowSec": 60}}).loops["left"]
    now = rt.latest.clock
    rt.clock = lambda: now + 60
    t = Thread(target=loop.before_observation, daemon=True)
    t.start()
    eventually(lambda: bool(loop.admission.waiters))
    assert not loop.slot and not loop.admission.window.starts
    loop.admission.retry("left")
    sample = replace(frame(2), clock=rt.clock())
    rt.publish(sample)
    assert not loop.slot and not loop.admission.window.starts
    rt.finish()
    t.join(1)
    assert not t.is_alive() and not loop.slot


def test_terminal_state_still_allows_read_only_review(desk):
    actor = desk.actors["left"]
    actor.opts = {"model": "shared"}
    actor.run = lambda *_: '{"review":"ok"}'
    loop = desk.make().loops["left"]
    desk.rt.finish(result="end")
    assert loop._ask("review", phase="reflection") == '{"review":"ok"}'
    assert not desk.rt.by_id
    with pytest.raises(RuntimeError, match="closing"):
        loop._ask("new", phase="consult")


def test_consult_releases_retry_on_success_and_error(desk):
    actor = desk.actors["left"]
    actor.opts = {"model": "shared"}
    actor.on_throttle = None
    loop = desk.make().loops["left"]

    def ask(request, *a):
        actor.on_throttle()
        assert loop.admission.retrying == {"left"}
        if request == "fail":
            raise ValueError("failed")
        return "done"

    actor.run = ask
    assert loop._ask("go", phase="consult") == "done"
    assert not loop.admission.retrying
    with pytest.raises(ValueError):
        loop._ask("fail", phase="guide")
    assert not loop.admission.retrying


@pytest.mark.parametrize("close", [True, False])
def test_advisor_shares_capacity_takes_latest_and_closes_while_waiting(desk, close):
    actor = desk.actors["left"]
    actor.opts = {"model": "shared"}
    seen = []
    signal = Event()

    def ask(payload, *a):
        seen.append(json.loads(payload.splitlines()[-1])["observation"]["frame"])
        signal.set()
        return "{}"

    planner = SimpleNamespace(
        opts=actor.opts, thread="planner", on_throttle=None, run=ask, close=lambda: None
    )
    advisor = Advisor(desk.rt, planner, "intro", desk.log)
    try:
        loop = desk.make(advisor=advisor).loops["left"]
        assert planner.on_throttle and advisor.admission is loop.admission
        loop.admission.retry("left")
        advisor.observe(desk.rt.latest, 1, {"frame": 1})
        eventually(lambda: "strategy" in loop.admission.waiters)
        advance(desk.rt, 3)
        advisor.observe(desk.rt.latest, 2, {"frame": 3})
        assert not signal.is_set()
        if not close:
            loop.admission.done("left")
            assert signal.wait(1)
    finally:
        advisor.close()
    assert not advisor.thread.is_alive()
    assert seen == ([] if close else [3])


def test_crew_steers_new_notification_within_the_same_turn(desk):
    loop = prepare(desk)
    rt = desk.rt
    first = rt.latest
    desk.roles.project = lambda role, packet, sample: {**packet, "scope": role.name}
    rt.emit("hud", lines=[{"text": "A", "confidence": 0.9}])
    cursor = len(rt.events)

    def ask(text, paths, effort, emit, poll):
        rt.emit("hud", lines=[{"text": "A", "confidence": 0.95}])
        assert poll() is None
        advance(rt, 2)
        rt.emit("hud", lines=[{"text": "B"}])
        msg = poll()
        assert msg["now"]["frame"] == 2 and msg["scope"] == "left"
        assert msg["hud"][-1]["lines"][0]["text"] == "B"
        assert msg["role"] == "left" and msg["step"] == loop.step
        return "{}"

    loop.actor.stream_updates = ask
    loop.decide(first, cursor, "", [])
    assert loop.cursor == 0
    assert not rt.by_id


def test_no_execution_of_unstructured_plan_and_no_foreign_control(desk):
    loop = prepare(desk)
    s = desk.rt.latest
    assert not loop.issue({"plan": "roll twice"}, s)[0]
    loop.act(parse_choice('{"steps":[{"method":"roll"},{"method":"count","after":"arrived"}]}'), s, 0)
    assert not desk.rt.by_id


def test_own_progress_after_early_wake_reaches_current_turn_without_consuming_it(desk):
    loop = prepare(desk)
    rt = desk.rt
    jobs, _, _ = loop.issue(
        parse_choice('{"steps":[{"method":"roll"},{"method":"roll","after":"arrived"}]}'), rt.latest
    )
    assert rt.execute_one()
    advance(rt, 2, pos=2)
    rt.emit("change")
    first, cursor = rt.snapshot()
    loop.begin_cycle(first)
    loop.compose(first, cursor)
    inflight = loop.inflight
    other = loop.board.allocate("right", first)

    def ask(text, paths, effort, emit, poll):
        rt.emit("arrived", key=f"{other}.1")
        assert poll() is None
        advance(rt, 3, pos=3)
        msg = poll()
        assert msg is not None
        assert [(item["kind"], item["key"]) for item in msg["progressEvents"]] == [
            ("arrived", jobs[0].key)
        ]
        assert msg["progress"]["lastArrival"]["id"] == jobs[0].key
        assert [(item["by"], item["id"]) for item in msg["outstanding"]] == [("left", jobs[1].key)]
        assert poll() is None
        return "{}"

    loop.actor.stream_updates = ask
    loop.decide(first, cursor, "", [])
    assert inflight == loop.inflight and loop.cursor == 0
    assert rt.execute_one() and not rt.execute_one()
    loop.cursor, loop.receipts = loop.inflight
    assert json.loads(loop.compose(*rt.snapshot())[0])["transitions"]["arrived"]["n"] == 2


def test_progress_lost_while_pending_reaches_only_issuer_and_blocks_continuation(desk):
    loop = prepare(desk)
    rt = desk.rt
    jobs, _, _ = loop.issue(
        parse_choice('{"steps":[{"method":"roll"},{"method":"roll","after":"arrived"}]}'), rt.latest
    )
    assert rt.execute_one()
    first, cursor = rt.snapshot()
    loop.begin_cycle(first)
    desk.table.positions = lambda sample: {}

    def ask(text, paths, effort, emit, poll):
        advance(rt, 2)
        assert not rt.execute_one()
        msg = poll()
        assert msg is not None
        assert msg["progressEvents"][0]["key"] == jobs[0].key
        assert msg["progressEvents"][0]["kind"] == "progress-changed"
        assert not msg.get("outstanding")
        assert msg["waitingForObservation"][0]["receipt"]["status"] == "not-sent"
        return "{}"

    loop.actor.stream_updates = ask
    loop.decide(first, cursor, "", [])
    assert jobs[1].receipt["status"] == "not-sent"
    assert not rt.execute_one()


def test_shared_motion_always_names_the_issuer_even_on_the_same_tick(desk):
    loop = prepare(desk)
    rt = desk.rt
    other = loop.board.allocate("right", rt.latest)
    desk.table.travel = lambda req: (
        ({"p"}, Travel(("p",), 3, 0)) if req["method"] == "roll" else ({"q"}, Travel(("q",), 3, 0))
    )
    desk.table.positions = lambda s: {"p": s.tick, "q": s.tick}
    own = loop.issue({"steps": [{"method": "roll"}]}, rt.latest)[0][0].key
    foreign = f"{other}.1"
    rt.enqueue(foreign, {"method": "count"}, rt.latest)
    assert rt.execute_one() and rt.execute_one()
    advance(rt, 2)
    sample, cursor = rt.snapshot()
    loop.begin_cycle(sample)
    message = json.loads(loop.compose(sample, cursor)[0])
    assert [(v["id"], v.get("by")) for v in message["progress"]["movingOrders"]] == [
        (own, "left"),
        (foreign, "right"),
    ]

    def ask(text, paths, effort, emit, poll):
        advance(rt, 3)
        msg = poll()
        assert [item["key"] for item in msg["progressEvents"]] == [own]
        assert msg["progress"]["lastArrival"]["id"] == foreign
        assert msg["progress"]["lastArrival"]["by"] == "right"
        assert poll() is None
        return "{}"

    loop.actor.stream_updates = ask
    loop.decide(sample, cursor, "", [])
    assert not rt.execute_one()


def test_explicit_camera_step_keeps_action_and_permissions_and_is_opt_in(desk):
    loop = prepare(desk)
    camera = loop.camera = Mock()
    rt = desk.rt
    raw = '{"steps":[{"method":"roll"},{"method":"follow","params":{"units":["a"]}}]}'
    loop.actor.run = lambda *args, **kw: raw
    # A game where follow has a different meaning must retain its own method.
    assert loop.decide(rt.latest, 0, "", [])[0]["steps"][-1]["method"] == "follow"
    desk.table.camera_follow_step = CampaignTools.camera_follow_step
    decision = loop.decide(rt.latest, 0, "", [])[0]
    assert decision == {"steps": [{"method": "roll"}], "follow": ["a"]}
    with pytest.raises(ValueError, match="Camera"):
        desk.roles.check(desk.roles.members["right"], decision, lambda _: False)
    loop.act(decision, rt.latest, 0)
    camera.change.assert_called_once_with(["a"])
    assert rt.execute_one() and not rt.execute_one() and len(rt.by_id) == 1


@pytest.mark.parametrize(
    "extra",
    [
        {"after": "previous"},
        {"stopOn": ["change"]},
        {"when": {"event": "change"}},
        {"params": {"units": ["a"], "other": "ignored"}},
        {"params": {"units": [None]}},
    ],
)
def test_ambiguous_camera_step_never_changes_control(desk, extra):
    loop = prepare(desk)
    loop.camera = Mock()
    desk.table.camera_follow_step = True
    step = {"method": "follow", "params": {"units": ["a"]}, **extra}
    for value in ({"steps": [step]}, {"steps": [step], "follow": ["b"]}):
        loop.actor.run = lambda *args, **kw: json.dumps(value)
        with pytest.raises(ValueError, match="follow"):
            loop.decide(desk.rt.latest, 0, "", [])
    loop.camera.change.assert_not_called()
    assert not desk.rt.by_id

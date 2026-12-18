"""Concurrency and recovery tests on a non-RTS toy adapter and on the RA2 partition."""

import json
import threading
from types import SimpleNamespace

import pytest

import game_match_actor
import ra2_crew
from game_crew import AdviceView, Board, Role, Roles, assemble, validate_threads
from game_loop import parse_choice
from game_realtime import Runtime, atomic
from game_session_log import SessionLog, read_stream
from ra2_campaign import bind_roles, crew_routing
from test_realtime_delivery import Table, eventually, frame


def toy():
    return Roles(
        [
            Role("left", "left", controls=True, camera=True),
            Role("right", "right", controls=True),
            Role("eyes", "eyes"),
            Role("voice", "voice", speaks=True),
        ],
        "left",
        lambda req: {"roll": "left", "count": "right"}.get(req["method"]),
    )


@pytest.fixture()
def desk(tmp_path):
    table = Table()
    log = SessionLog(tmp_path, lambda s: s)
    rt = Runtime(table, log)
    rt.publish(frame())
    roles = toy()
    actors = {key: SimpleNamespace(thread=key) for key in roles.members}

    def make(**kwargs):
        return assemble(rt, roles, actors, table, tmp_path, "local", log, **kwargs)

    try:
        yield SimpleNamespace(
            rt=rt, log=log, actors=actors, root=tmp_path, roles=roles, make=make, table=table
        )
    finally:
        rt.close()
        log.close()


def test_parallel_decisions_one_writer_blocked_voice(desk):
    sync = threading.Barrier(2, timeout=3)
    release = threading.Event()
    calls = []
    passive = threading.Event()

    def decide(name, payload):
        assert json.loads(payload.splitlines()[-1])["role"] == name
        if name == "voice":
            passive.set()
            release.wait(5)
            return '{"say":"late"}'
        if name == "eyes":
            return '{"note":"live"}'
        sync.wait()
        return json.dumps(
            {
                "method": "roll" if name == "left" else "count",
                "wait": {"durationMs": 60000, "stopOn": ["other"]},
            }
        )

    def execute(req, *_):
        calls.append((req["method"], threading.get_ident()))
        return {"status": "submitted"}

    for name, actor in desk.actors.items():
        actor.run = lambda msg, *a, name=name, **kw: decide(name, msg)
    desk.table.execute = execute
    crew = desk.make()
    rt = desk.rt
    writer = threading.Thread(target=rt._writer_loop, daemon=True)
    runner = threading.Thread(target=crew.play, daemon=True)
    writer.start()
    runner.start()
    try:
        assert passive.wait(3)
        eventually(lambda: len(calls) == 2)
        assert sorted(i[0] for i in calls) == ["count", "roll"]
        assert {i[1] for i in calls} == {writer.ident}
        assert len(rt.by_id) == 2 and len(crew.board.owners) == 4
        assert not release.is_set() and not rt.end.is_set()
        assert len(read_stream(desk.root, "choices")) == 2
    finally:
        rt.finish(result={"outcome": "complete"})
        release.set()
        runner.join(3)
        crew.join()
        writer.join(3)
    assert not read_stream(desk.root, "现场原话")
    assert not read_stream(desk.root, "crew-errors")
    assert not read_stream(desk.root, "voice-choices")
    assert read_stream(desk.root, "voice-unapplied")[0]["answer"] == {"say": "late"}


def test_explicit_stale_turns_never_execute(desk):
    s = desk.rt.latest
    loop = desk.make().loops["left"]
    loop.begin_cycle(s)
    for extra in ({"step": 0}, {"step": True}, {"role": "right"}, {"session": "different"}):
        loop.actor.run = lambda *a, extra=extra, **kw: json.dumps({"method": "roll", **extra})
        with pytest.raises(ValueError, match="different"):
            loop.decide(s, 0, "packet", [])
    loop.actor.run = lambda *a, **kw: '{"method":"roll","step":1,"role":"left"}'
    assert loop.decide(s, 0, "packet", [])[0]["method"] == "roll"
    loop.begin_cycle(s)
    with pytest.raises(ValueError, match="different"):
        loop.decide(s, 0, "packet", [])
    assert not desk.rt.by_id


def test_denied_all_before_side_effects(desk):
    crew = desk.make()
    s = desk.rt.latest
    for role, payload in [
        ("left", {"steps": [{"method": "roll"}, {"method": "count"}]}),
        ("eyes", {"method": "roll"}),
        ("voice", {"method": "count", "say": "cannot leak"}),
        ("right", {"follow": []}),
        ("left", {"say": "speech only"}),
    ]:
        loop = crew.loops[role]
        loop.begin_cycle(s)
        loop.act(parse_choice(json.dumps(payload)), s, 0)
        assert loop.extras[-1]["status"] == "not-sent"
        assert not loop.said
    assert not desk.rt.by_id
    right = crew.loops["right"]
    right.begin_cycle(s)
    right.issue(parse_choice('{"method":"count"}'), s)
    key = next(iter(desk.rt.by_id))
    left = crew.loops["left"]
    left.begin_cycle(s)
    for payload in [{"method": "roll", "cancel": [key]}, {"method": "roll", "after": key}]:
        left.act(parse_choice(json.dumps(payload)), s, 0)
        assert left.extras[-1]["status"] == "not-sent"
    assert list(desk.rt.by_id) == [key] and not desk.rt.by_id[key].finished.is_set()


def test_crew_recovery_receipts_are_per_recipient_and_do_not_become_speech(desk):
    first = desk.make()
    s = desk.rt.latest
    a, b = (first.loops[k] for k in ("left", "right"))
    a.begin_cycle(s)
    a.issue(parse_choice('{"method":"roll"}'), s)
    assert desk.rt.execute_one()
    b.begin_cycle(s)
    b.issue(parse_choice('{"method":"count"}'), s)
    b.log("choices", {"step": 2, "decision": {"plan": "my own"}})
    b.log("inputs", {"input": {"step": 2, "outcomes": [{"id": "1.1"}]}})
    desk.log("现场原话", {"step": 3, "text": "unspoken"})
    active = desk.make(resume=True, journal=read_stream(desk.root, "dispatch"))
    left, right = (active.loops[k] for k in ("left", "right"))
    assert left.plan is None and right.plan == "my own"
    receipts = left.extras[0]["recoveredReceipts"]
    assert [(r["by"], r["result"]["status"]) for r in receipts] == [
        ("left", "submitted"),
        ("right", "not-sent"),
    ]
    assert [r["id"] for r in right.extras[0]["recoveredReceipts"]] == ["2.1"]
    for loop in active.loops.values():
        loop.begin_cycle(s)
        assert loop.step > 2
        assert "unspoken" not in loop.compose(s, 0)[0]
    assert len([r for r in read_stream(desk.root, "dispatch") if r["status"] == "queued"]) == 2


@pytest.mark.parametrize("stream", ["cycles", "dispatch", "choices", "inputs", "voice-decisions"])
def test_missing_tail_never_reuses_ids(desk, stream):
    if stream == "dispatch":
        desk.rt.enqueue("1.1", {"method": "roll"}, desk.rt.latest)
    else:
        desk.log(stream, {"step": 1, "role": "left", "input": {"step": 1}})
    with pytest.raises(RuntimeError, match="owner"):
        desk.make(resume=True, journal=read_stream(desk.root, "dispatch"))


def test_writer_settles_cycles_without_stopping_independent_work(desk):
    rt = desk.rt
    rows = [
        rt.enqueue(key, {"method": "roll", "after": parent}, rt.latest)
        for key, parent in [("1.1", "1.1"), ("1.2", "1.3"), ("1.3", "1.2"), ("1.4", "1.9")]
    ]
    other = rt.enqueue("1.5", {"method": "roll"}, rt.latest)
    valid = rt.enqueue("1.6", {"method": "roll", "after": "1.5"}, rt.latest)
    assert rt.execute_one()
    assert all(r.finished.is_set() and r.receipt["status"] == "not-sent" for r in rows)
    assert other.receipt["status"] == "submitted"
    assert rt.execute_one() and valid.receipt["status"] == "submitted"
    assert not rt.pending


def test_unknown_receipt_blocks_recovery(desk):
    crew = desk.make()
    crew.loops["left"].begin_cycle(desk.rt.latest)
    desk.log("dispatch", {"key": "1.1", "status": "queued", "request": {"method": "roll"}})
    desk.log("dispatch", {"key": "1.1", "status": "checking"})
    with pytest.raises(RuntimeError, match="Inspect original"):
        desk.make(resume=True, journal=read_stream(desk.root, "dispatch"))


def test_control_failure_stops_even_if_evidence_cannot_be_written(desk):
    crew = desk.make()

    def fail(*args):
        raise OSError("disk unavailable")

    crew.log = fail
    loop = crew.loops["left"]
    loop.play = fail
    with pytest.raises(OSError):
        crew._run("left", loop)
    assert desk.rt.end.is_set() and "disk unavailable" in desk.rt.fault


def test_role_isolation_and_expiring_notes(desk):
    board = Board(desk.rt, desk.roles, desk.root, desk.log, 10)
    sample = desk.rt.latest
    desk.rt.clock = lambda: sample.clock
    board.allocate("left", sample)
    board.allocate("right", sample)
    board.post("eyes", sample, 1, None, "forged")
    assert not board.view(sample)
    board.post("right", sample, 2, None, "real")
    assert not board.view(sample, "right") and board.view(sample)["right"]["note"] == "real"
    agent = SimpleNamespace(responses=lambda _: [{"requestedBy": 1}, {"requestedBy": 2}])
    view = AdviceView(agent, board, desk.roles.members["left"])
    assert view.responses(sample) == [{"requestedBy": 1}]
    desk.rt.clock = lambda: sample.clock + 11
    assert not board.view(sample)
    assert not board.view(frame(2, session="another"))


def test_models_are_match_scoped_and_immutable_on_resume(desk):
    args = SimpleNamespace(model="quick", strategy_model="think")
    assert crew_routing(args) is None
    args.intel_model = "optional"
    with pytest.raises(ValueError, match="require"):
        crew_routing(args)
    args.crew = True
    args.commentary_model = "comment"
    roles = crew_routing(args)
    assert roles == {
        "front": "quick",
        "base": "quick",
        "intel": "optional",
        "speaker": "comment",
        "strategy": "think",
    }
    bind_roles(desk.root, None, args.model, args.strategy_model, False, roles)
    args.base_model = "different"
    with pytest.raises(RuntimeError, match="roles differ"):
        bind_roles(desk.root, None, args.model, args.strategy_model, False, crew_routing(args))
    assert json.loads((desk.root / "game-roles.json").read_text("utf8"))["crew"] == roles


def test_no_reused_or_interchanged_threads(desk):
    session = "match"
    models = {"left": "loc", "strategy": "wide"}
    for k, model in models.items():
        path = desk.root if k == "left" else desk.root / k
        path.mkdir(exist_ok=True)
        atomic(
            path / "model-binding.json",
            {"session": session, "requested": model, "resolved": model, "guideEnabled": False, "thread": k},
        )
        atomic(path / "Codex会话.json", {"key": session, "thread": k})
    assert len(validate_threads(desk.root, models, session, "left", False)) == 2
    atomic(desk.root / "strategy" / "Codex会话.json", {"key": session, "thread": "left"})
    with pytest.raises(RuntimeError):
        validate_threads(desk.root, models, session, "left", False, require=True)
    desk.actors["left"].thread = desk.actors["right"].thread
    with pytest.raises(ValueError):
        desk.make()


def test_resume_only_same_voice_thread(monkeypatch):
    def peer(*args, **kwargs):
        assert kwargs["expected_thread"] == "same" and not kwargs["cancel"].is_set()
        return SimpleNamespace(thread="same", ask=lambda *args, **kwargs: "review")

    actor = object.__new__(game_match_actor.ActorTurn)
    actor.thread, actor.args, actor.opts = "same", (), {}
    actor.cancel = threading.Event()
    actor.cancel.set()
    actor.actor = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr(game_match_actor, "MatchActor", peer)
    actor.resume_for_review()
    assert actor.run("requested") == "review"


def test_mixed_batches_and_future_map_excluded():
    move, make = {"action": "move"}, {"action": "produce"}
    assert ra2_crew.owner({"method": "batch", "params": {"orders": [make, move]}}) is None
    assert ra2_crew.owner({"method": "place-building", "params": {"afterOrders": [move]}}) is None
    assert (
        ra2_crew.owner({"method": "act", "params": {"action": "attack", "unit": "3", "target": 3}}) is None
    )
    assert ra2_crew.owner({"method": "batch", "params": {"orders": [make]}}) == "base"
    timeline = SimpleNamespace(
        read=lambda: {"lastTick": 30, "lastSeenOnly": [["late", 29]], "travelByType": [], "zoneSize": 4}
    )
    roles = ra2_crew.roles(set(), False, timeline)

    def visible(t):
        return roles.project(roles.members["intel"], {"now": {}, "outcomes": []}, frame(t))

    assert "recentMap" not in visible(20)
    assert visible(30)["recentMap"]["lastTick"] == 30

"""Isolated controller and account-free proposal/learning regression tests."""

import json
import threading
import time
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

import game_response_review
from game_local_advice import Advisory
from game_local_memory import LocalBook, remember_cases
from game_proposal import ask
from ra2_attention import Priorities
from ra2_delegation import VERBS
from test_game_delegation import contact, news
from test_game_delegation import lab as _lab
from test_game_tasks import task
from test_realtime_delivery import eventually

lab = _lab


def request(sample, previous=None):
    rank = Priorities()
    rank.actions = VERBS
    rank.observe(previous or replace(news(1), at=sample.at - 0.1), [])
    _, entries = rank.observe(sample, [dict(kind="damage", ids=["u"])])
    item = entries[0]
    return dict(candidates={"A": item}, plan={"p": "探索"}, brief=rank.brief(sample, "A", item))


def test_choice_must_reference_supplied_facts():
    item = request(news(2, hp=60, extra=[contact()]))
    assert not any(k.startswith("attack_") for k in item["brief"]["suggest"])
    decision = ask(item, lambda *_: "guard|hp|stable")
    assert decision.audit["proposal"]["because"] == "生命 90→60"
    assert decision.audit["proposal"]["action"] == "guard"
    for bad in ("attack_x|hp|stable", "stop|invisible|stable", "guard|hp|won", "guard|hp|stable\nmove"):
        with pytest.raises(ValueError):
            ask(item, lambda *_: bad)
    decline = ask(item, lambda *_: "skip|hp|unknown")
    assert decline == "X" and not decline.audit.get("proposal")


def test_slow_subject_survives_unrelated_change_but_not_loss(lab):
    gate = threading.Event()
    entered = threading.Event()
    old = news(2, hp=60, clock=time.monotonic())
    p = request(old)
    side = Advisory(
        lambda packet: (entered.set(), gate.wait(3), ask(packet, lambda *_: "guard|hp|stable"))[-1],
        Priorities(),
        lab.rt.log,
    )
    side.ended = lab.rt.end.is_set
    runner = threading.Thread(target=side.model, daemon=True)
    runner.start()
    try:
        side.offer(old, p, "u", True)
        assert entered.wait(1)
        side.offer(old, p, "other")
        gate.set()
        eventually(lambda: "u" in side.answers)
        assert side.current(old)["opinionOnly"]["because"] == "生命 90→60"
        assert not side.current(news(3, hidden=True, clock=time.monotonic()))
        side.invalidate(news(4, owner=2, clock=time.monotonic()))
        assert not side.current(news(5, clock=time.monotonic()))
        assert not lab.writes and not lab.rt.pending
    finally:
        gate.set()
        side.close()
        runner.join(3)


def test_inflight_opinion_once_for_owner_without_extra_turn(lab):
    t = lab
    actor = t.actor
    t.crew.board.sidecar = NS(
        current=lambda sample: {"opinionOnly": {"signal": "damage", "id": 7, "subject": "u"}}
    )
    assert actor.new_advice(t.rt.latest)["adviceOnly"]
    assert actor.new_advice(t.rt.latest) is None
    t.crew.board.sidecar = NS(
        current=lambda sample: {
            "opinionOnly": {"signal": "effect-check", "urgent": True, "id": 8, "subject": "u"}
        }
    )
    assert actor.new_advice(t.rt.latest)["adviceOnly"]
    assert t.crew.loops["base"].new_advice(t.rt.latest) is None
    assert not t.rt.pending and not t.local.active and not t.writes
    t.crew.board.sidecar = None


def test_nonurgent_no_change_waits_for_observation_but_does_not_starve_new_advice(lab):
    actor = lab.actor
    sample = lab.rt.latest
    actor.begin_cycle(sample)
    keep = dict(signal="contact", urgent=False, id=1, subject="u", action="continue")
    raw = {"opinionOnly": keep, "rankOnly": ["u"]}
    lab.crew.board.sidecar = NS(current=lambda _: raw, close=lambda: None)
    assert actor.new_advice(sample) is None
    assert not actor.shown_advice
    # A normal observation still carries the suggestion, but a new event
    # within the same turn need not resend it with every snapshot.
    def attached():
        return actor.prepare_supplement({"now": {"frame": sample.tick}}, sample)["localAttention"]

    assert attached() == raw
    assert attached() == {"rankOnly": ["u"]}
    raw["otherOpinions"] = [dict(keep, id=2, urgent=True), dict(keep, id=3, action="inspect")]
    pushed = actor.new_advice(sample)["localAttention"]
    assert pushed["opinionOnly"]["id"] == 2
    assert [x["id"] for x in pushed["otherOpinions"]] == [3]
    assert actor.new_advice(sample) is None
    assert attached() == {"rankOnly": ["u"]}
    actor.begin_cycle(sample)
    assert attached() == raw
    assert raw["opinionOnly"] == keep and len(raw["otherOpinions"]) == 2
    assert not lab.rt.pending and not lab.writes


def test_more_than_one_packet_of_simultaneous_urgent_suggestions(lab):
    clock = time.monotonic()
    sample = news(2, clock=clock)
    lab.rt.publish(sample)
    actor = lab.actor
    actor.begin_cycle(sample)
    side = Advisory(None, NS(valid=lambda *_: True, proposal_valid=lambda *_: True), lab.rt.log)
    lab.crew.board.sidecar = side
    for n in range(6):
        job = NS(serial=n, clock=clock, frame=2, session=sample.session, urgent=True, packet={})
        idea = dict(suggest="保持", urgent=True, signal="hit", action="continue")
        side.answers[n] = (job, {"id": str(n)}, idea)
    packets = [actor.new_advice(sample)["localAttention"] for _ in range(2)]
    ids = [[p["opinionOnly"]["id"], *(x["id"] for x in p["otherOpinions"])] for p in packets]
    assert ids == [[5, 4, 3, 2], [1, 0]]
    assert actor.new_advice(sample) is None


def test_negative_evidence_can_prompt_a_read_only_second_look(lab):
    t = lab
    t.driver.facts = lambda s: {"frame": s.tick}
    t.submit(tasks=[task(expect=dict(path=["frame"], gt=40), checkMs=500)])
    t.rt.publish(news(2, hp=60))
    t.rt.execute_one()
    t.rt.publish(news(3, hp=60, clock=10.2))
    t.clock[0] += 1
    t.rt.publish(news(4, hp=60, clock=11))
    events = [e for e in t.rt.events if e["kind"] == "local-return" and e.get("check")]
    assert len(events) == 1 and events[0]["status"] == "not-observed"
    rank = Priorities()
    _, items = rank.observe(t.rt.latest, events)
    assert items[0]["signal"] == "effect-check"
    assert items[0]["feedback"]["status"] == "not-observed"
    assert len(t.writes) == 1 and not t.local.pending and not t.rt.pending


def test_review_validates_source_and_can_never_grant(tmp_path):
    def journal(name, records):
        (tmp_path / (name + ".jsonl")).write_text(
            "".join(json.dumps(r) + "\n" for r in records), encoding="utf8"
        )

    journal(
        "events",
        [
            dict(index=1, kind="hit", ids=["a", "b"], at=0, tick=1),
            dict(index=2, kind="exit", ids=["b"], at=0.5, tick=2),
        ],
    )
    grant = dict(id="g", via="qwen-task", grantStep=1, question=1)
    journal("local-control", [dict(grant, status="offered", event=dict(
        kind="hit", index=1, tick=1, at=0, ids=["a"]
    ))])
    req = dict(method="issue", params={"unit": "a", "action": "observe"}, delegated=dict(grant, trigger=1))
    journal(
        "dispatch",
        [
            dict(status="queued", at=0.1, key="1.1", origin=1, request=req),
            dict(status="closed", at=0.7, key="1.1", receipt=dict(commandId="ok", status="submitted")),
            dict(
                status="queued",
                at=0.2,
                key="1.2",
                origin=1,
                request=dict(method="issue", params={"unit": "b"}),
            ),
            dict(status="closed", at=0.7, key="1.2", receipt=dict(status="not-sent")),
        ],
    )
    journal("native", [dict(phase="send", at=0.42, params=dict(commandId="ok", sessionId="match"))])
    facts = game_response_review.collect(
        tmp_path, "match", incidents={"hit"}, subjects=lambda r: [r["params"]["unit"]], left="exit"
    )
    a, b = facts["cases"]
    assert a["order"]["basis"] == "trigger"
    assert a["order"]["ms"] == 420 and a["order"]["via"] == "qwen-task"
    assert b["leftMs"] == 500 and "order" not in b
    assert b in game_response_review.examples(facts)
    facts["shown"] = [b]
    lesson = dict(case=b["case"], when="探索途中出现变化", claim="重新核实情况", expect="是否继续可见")
    lesson["probe"] = {"expect": {"path": ["x"], "eq": True}, "checkMs": 1250}
    row = dict(
        session="match",
        native=dict(sessionId="match", source="native-game-loop", outcome="victory"),
        reflection=dict(review="记录", lessons=[dict(lesson, case=a["case"]), lesson, lesson]),
    )
    path = tmp_path / "shared.db"
    path.touch()
    assert not remember_cases(path, "toy", "test", "evt", row, dict(facts, session="other"))
    assert not remember_cases(path, "toy", "test", "evt", row, dict(facts, shown=[b, b]))
    saved = remember_cases(path, "toy", "test", "evt", row, facts)
    assert len(saved) == 1 and saved[0]["added"] and saved[0]["case"] == b["case"]
    assert not remember_cases(path, "toy", "test", "other", row, facts)[0]["added"]
    assert not LocalBook.capture("toy", "match", database=path).cards
    books = LocalBook.capture("toy", "next", database=path)
    assert books.recall(dict(intent=lesson["when"]), control=False)[0]["source"] == "game-event:evt"
    assert not books.recall(dict(intent=lesson["when"], event={"kind": "hit"}), control=True)
    # Another episode: evidence must link the exact hypothesis and the actual writer receipt.
    name = saved[0]["id"]
    trial = dict(
        key="1.1",
        step=21,
        trialOf=name,
        id="task",
        role="actor",
        via="qwen-task",
        lessonSource="game-event:evt",
        checkMs=1250,
        result="observed",
        session="next",
        after=4,
        frame=5,
        expect={"path": ["x"], "eq": True},
    )
    journal("game-checks", [trial])
    assert not game_response_review.trials(path, "toy", books, "next", tmp_path)
    req["delegated"].update(
        id="task",
        role="actor",
        via="qwen-task",
        grantStep=21,
        lessonSource="game-event:evt",
        trialOf=name,
        probe=lesson["probe"],
    )
    journal(
        "dispatch",
        [
            dict(status="queued", key="1.1", request=req),
            dict(status="closed", key="1.1", receipt={"status": "submitted"}),
        ],
    )
    for bad in (
        dict(lessonSource="game-event:else"),
        dict(expect={"path": ["frame"], "gt": 0}),
        dict(checkMs=2),
    ):
        journal("game-checks", [dict(trial, **bad)])
        assert not game_response_review.trials(path, "toy", books, "next", tmp_path)
    journal("game-checks", [trial])
    items = game_response_review.trials(path, "toy", books, "next", tmp_path)
    assert list(items) == [name]
    choice = dict(id=name, steps=[21], verdict="keep", reason="已看到新观察")
    check = game_response_review.review_previous
    for bad in (dict(verdict="k"), dict(verdict="revise"), dict(reason=""), dict(verdict=None)):
        assert not check(path, "toy", "next", "review", items, [dict(choice, **bad)])
    assert not check(path, "toy", "next", "review", items, [dict(choice, steps=[22])])
    assert check(path, "toy", "next", "review", items, [choice])[0]["applied"]
    assert not check(path, "toy", "next", "review", items, [choice])[0]["applied"]
    future = LocalBook.capture("toy", "later", database=path)
    assert not game_response_review.trials(path, "toy", future, "next", tmp_path)
    assert not check(path, "toy", "next", "again", items, [dict(choice, verdict="revise")])
    assert LocalBook.capture("toy", "later", database=path).cards[0].verified
    assert future.cards[0].verified
    assert not future.recall(dict(intent=lesson["when"], event={"kind": "hit"}), control=True)


@pytest.mark.parametrize("reply", [dict(session="other"), dict(role="other"), dict(step=2)])
def test_reflection_stays_with_controller(reply):
    from types import MethodType

    from game_crew import MemberLoop

    controller = NS(
        actor=NS(resume_for_review=lambda: None),
        role=NS(name="front"),
        board=NS(allocate=lambda *_: 901),
        _ask=lambda *args, **kw: reply,
    )
    controller.validate_answer = MethodType(MemberLoop.validate_answer, controller)
    with pytest.raises(ValueError):
        game_response_review.reflect(controller, NS(session="match"), {}, [], {}, lambda x: x, str)


@pytest.mark.parametrize(
    "path,tick,ready,triggered,expected",
    [
        (["units", "u", "energy"], 42, 42, 5.01, True),
        (["units", "v", "energy"], 42, 42, 5.01, False),
        (["units", "v", "u", "energy"], 42, 42, 5.01, False),
        (["units", "u", "energy"], 41, 41, 5.01, False),
        (["units", "u", "energy"], 42, 41, 5.01, False),
        (["units", "u", "energy"], 42, 42, 4.99, False),
    ],
)
def test_same_frame_subject_condition_precedes_a_later_manual_order(tmp_path, path, tick, ready, triggered, expected):
    def put(name, *lines):
        (tmp_path / (name + ".jsonl")).write_text("".join(json.dumps(r) + "\n" for r in lines), "utf8")

    put("events", dict(kind="hit", index=5, tick=42, at=5, ids=["u"]))
    when = {"test": {"path": path, "lt": 40}}
    req = dict(method="use", params={"unit": "u"})
    put("triggers", dict(key="1.1", when=when, tick=tick, readyTick=ready, sampleAt=min(5.0, triggered),
                         at=triggered, event=None))
    put(
        "dispatch",
        dict(status="queued", key="1.1", origin=1, at=1, request=dict(req, react=True, when=when)),
        dict(status="closed", key="1.1", at=5.45, receipt=dict(status="submitted", commandId="a")),
        dict(status="queued", key="2.1", origin=52, at=16, request=req),
        dict(status="closed", key="2.1", at=18, receipt=dict(status="submitted", commandId="b")),
    )
    put("native", dict(phase="send", at=5.345, params=dict(commandId="a", sessionId="sid")))
    report = game_response_review.collect(
        tmp_path, "sid", incidents={"hit"}, subjects=lambda r: [r["params"]["unit"]], left="exit"
    )
    order = report["cases"][0]["order"]
    assert order["basis"] == ("same-frame-condition" if expected else "observation")
    assert order["ms"] == (345 if expected else 13000)


@pytest.mark.parametrize("scope", [{"subject": "v"}, {"subjects": ["v", "w"]}, {"delegated": True}])
def test_review_does_not_credit_filtered_out_subject(tmp_path, scope):
    def put(name, *lines):
        (tmp_path / (name + ".jsonl")).write_text("".join(json.dumps(r) + "\n" for r in lines), "utf8")

    event = dict(kind="hit", index=12, tick=9, at=5, ids=["u", "v"])
    put("events", event)
    request = {"method": "issue", "params": {"units": ["u", "v"]}}
    if scope.get("delegated"):
        grant = dict(id="g", via="qwen-task", grantStep=3, question=1)
        request.update(delegated=dict(grant, trigger=12))
        put("local-control", dict(grant, status="offered", event=dict(event, ids=["v"])))
    else:
        request.update(react=True, when=dict(scope, event="hit"))
        put("triggers", dict(key="4.1", tick=9, when=request["when"], event=12))
    put(
        "dispatch",
        dict(status="queued", key="4.1", at=5.2 if scope.get("delegated") else 1,
             origin=9 if scope.get("delegated") else 1, request=request),
        dict(status="closed", key="4.1", at=5.3, receipt=dict(status="submitted")),
    )
    a, b = game_response_review.collect(
        tmp_path, "sid", incidents={"hit"}, subjects=lambda r: r["params"]["units"], left="exit"
    )["cases"]
    assert "order" not in a
    assert b["order"]["basis"] == "trigger"


def test_journal_order_disambiguates_resumed_event_ids(tmp_path):
    data = [
        dict(index=1, kind="hit", ids=["old"], at=0, tick=3),
        dict(index=1, kind="hit", ids=["new"], at=2, tick=10),
    ]
    (tmp_path / "events.jsonl").write_text("".join(json.dumps(x) + "\n" for x in data), encoding="utf8")
    report = game_response_review.collect(
        tmp_path, "m", incidents={"hit"}, subjects=lambda r: [], left="exit"
    )
    assert [(e["case"], e["subject"]) for e in report["cases"]] == [("E1.1", "old"), ("E2.1", "new")]


def test_public_target_reuse_never_resurrects_attack_advice(lab):
    unit = dict(contact("123"), relation="enemy")
    s = news(2, hp=70, extra=[unit], clock=time.monotonic())
    side = Advisory(lambda p: ask(p, lambda *_: "attack_123|near|stable"), Priorities(), lab.rt.log)
    side.ended = lab.rt.end.is_set
    runner = threading.Thread(target=side.model, daemon=True)
    runner.start()
    try:
        side.offer(s, request(s), "u")
        eventually(lambda: side.current(s))
        new = news(3, hp=70, extra=[dict(unit, owner=8, type="NEW")], clock=time.monotonic())
        assert not side.current(new)
        side.invalidate(new)
        assert not side.current(s)
    finally:
        side.close()
        runner.join(3)

"""Public observations and reasons to divide work never grant operating authority."""

from copy import deepcopy
import json
import sqlite3
from contextlib import closing

import pytest

import game_cooperation as coop
from test_game_delegation import contact, news, permit

pytest_plugins = ("test_game_delegation",)


def test_actual_speeds_are_separate_and_do_not_grant(lab):
    a = lab.local.cooperation
    assert "副官" in lab.actor.intro
    assert not lab.local.view()["paceMs"]
    for name, seconds in [("base", 60), ("front", 0.20), ("front", 0.8)]:
        a.decision(name, dict(ok=True, phase="play", elapsed=seconds))
    a.decision("front", dict(ok=True, phase="reflection", elapsed=123))
    a.decision("front", dict(ok=False, phase="play", elapsed=60))
    for status, elapsed in [("suggestion", 201), ("superseded", 22), ("expired", 2)]:
        a.advice(
            dict(
                status=status,
                elapsedMs=elapsed,
                session="match",
                fromSampleMs=450,
                at=500,
                sampleAt=10,
            )
        )
    a.advice(dict(status="suggestion", elapsedMs=7, session="other"))
    assert lab.local.view()["paceMs"] == {
        "turn": [500, 2],
        "suggest": [201, 1],
        "toAdvice": [450, 1],
    }
    lab.submit(plan="options 可以交给副官")
    lab.rt.publish(news(2, hp=70))
    assert not lab.local.active and not lab.local.pending and not lab.writes


def test_receipt_is_not_effect_and_missing_is_not_death(lab):
    lab.ready()
    assert lab.rt.execute_one()
    start = lab.local.view()
    item = start["feedback"][-1]
    assert item["via"] == "qwen" and item["receipt"] == "submitted"
    assert item["state"] == "waiting" and item["option"] == 2
    assert item["before"]["members"]["u"]["health"] == 88
    lab.clock[0] = 10.35
    lab.rt.publish(news(3, hp=63, hidden=True, clock=10.35))
    check = lab.local.view()["feedback"][-1]
    assert check["later"]["members"]["u"]["health"] == 63
    assert start["feedback"][-1].get("later") is None
    lab.clock[0] = 11.0
    lab.rt.publish(news(4, hp=43, owner=7, clock=11))
    lost = lab.local.view()["feedback"][-1]
    assert lost["state"] == "unknown" and lost["key"] == item["key"]
    assert not lost.get("verified") and not lab.local.view()["active"]
    assert len(lab.writes) == 1
    assert any(n == "team-effects" and r["key"] == item["key"] for n, r in lab.messages)


@pytest.mark.parametrize("vote,state", [("X", "pass"), ("Y", "returned")])
def test_decline_cannot_turn_into_a_receipt(lab, vote, state):
    lab.local.choose = lambda _: vote
    lab.local.resolve(lab.ask())
    d = lab.local.cooperation.summary()
    assert d["qwen"]["armed"] == d["qwen"][state] == 1
    assert not d["qwen"].get("submitted") and not lab.writes
    assert "choose" in d["paceMs"] and "toReceipt" not in d["paceMs"]


def test_direct_task_is_not_a_local_model_decision_and_has_own_check(lab):
    spec = permit(intent="observe")
    spec["do"] = spec.pop("options")[0]
    spec.update(expect={"path": ["mine", "u", "health"], "lte": 74}, checkMs=850)
    lab.submit(tasks=[spec])
    lab.rt.publish(news(2, hp=88))
    assert lab.rt.execute_one()
    lab.clock[0] = 10.4
    lab.rt.publish(news(3, hp=71, clock=10.4))
    d = lab.local.cooperation.summary()
    assert d["fixed"]["submitted"] == d["fixed"]["observed"] == 1
    assert d["qwen"] == {} and "choose" not in d["paceMs"]
    assert "fixedReceipt" in d["paceMs"] and "toReceipt" not in d["paceMs"]
    assert not lab.local.active


def seed(path):
    from game_experience import GameExperience

    GameExperience(path)
    example = dict(
        session="one",
        native=dict(source="native-game-loop", sessionId="one", outcome="victory"),
        reflection=dict(review="自己的复盘", teamwork="我的协作判断"),
        thread="first",
    )
    data = dict(
        paceMs={"turn": [5600, 17]},
        qwen={"armed": 1},
        fixed={},
        profile=["alpha", "beta"],
    )
    example["cooperation"] = data
    return example, data


def test_only_same_game_other_native_matches_and_scoped_crew_are_recalled(tmp_path):
    db = tmp_path / "book.sqlite3"
    row, stats = seed(db)
    for broken in [
        dict(row, native={}),
        dict(row, cooperation=None),
        dict(row, reflection={"review": "普通复盘"}),
        dict(row, cooperation=dict(stats, partial=True)),
        dict(row, cooperation=dict(stats, profile=["alpha", None])),
    ]:
        assert not coop.remember(db, "g", "solo", "x", broken)
    added = coop.remember(db, "g", "solo", "x", row)
    assert added["added"] and not coop.remember(db, "g", "solo", "x", row)["added"]
    for game, mode, session, profile in [
        ("g", "solo", "one", ["alpha", "beta"]),
        ("other", "solo", "two", ["alpha", "beta"]),
        ("g", "solo", "two", ["alpha", "other"]),
        ("g", "duo", "two", ["alpha", "beta"]),
    ]:
        assert not coop.history(db, game, mode, session, profile)
    (card,) = coop.history(db, "g", "solo", "two", stats["profile"])
    assert card["source"] == "game-event:x" and card["session"] == "one"
    assert card["reflection"] == "我的协作判断" and card["paceMs"] == stats["paceMs"]
    from game_local_memory import LocalBook

    assert not LocalBook.capture("g", "two", database=db).cards
    with closing(sqlite3.connect(db)) as con, con:
        raw = json.loads(
            con.execute("SELECT data FROM game_experience_versions").fetchone()[0]
        )
        con.execute(
            "INSERT INTO game_experience_versions VALUES(?,?,?,?,?)",
            ("g", added["id"], "later", "retire", json.dumps(raw)),
        )
    assert not coop.history(db, "g", "solo", "two", stats["profile"])


def test_free_text_and_poisoned_history_cannot_set_active_grants(lab):
    original = lab.local.view()
    fake = deepcopy(permit())
    assert not coop.clean_summary(
        {"paceMs": {"turn": [True, 1]}, "qwen": {}, "fixed": {}, "profile": ["m", "l"]}
    )
    assert not coop.clean_summary(
        {"paceMs": {}, "qwen": {"armed": [fake]}, "fixed": {}, "profile": ["m", "l"]}
    )
    assert original == lab.local.view() and not lab.local.active


def test_failed_optional_evidence_writer_cannot_skip_a_one_frame_expiry(lab):
    spec = permit(uses=2, intent="test", until={"event": "contact", "subject": "e"})
    spec["do"] = spec.pop("options")[0]
    lab.submit(tasks=[spec])
    lab.rt.publish(news(2, hp=88))
    assert lab.rt.execute_one()
    original = lab.actor.board.log

    def fail(name, row):
        if name == "team-effects":
            raise OSError("disk busy")
        original(name, row)

    lab.actor.board.log = fail
    lab.clock[0] = 13.2
    lab.rt.publish(news(3, hp=88, clock=13.2, extra=[contact()]))
    assert lab.local.cooperation.summary()["effectLogErrors"] == 1
    assert not lab.local.active
    lab.rt.publish(news(4, hp=46, clock=13.25))
    assert not lab.rt.pending and len(lab.writes) == 1


def test_receipt_latency_stops_before_journal_flush(lab):
    lab.ready()
    original = lab.rt.log

    def slow(name, row):
        if name == "dispatch" and row.get("status") == "closed":
            lab.clock[0] += 1.5
        original(name, row)

    lab.rt.log = slow
    lab.clock[0] = 10.05
    assert lab.rt.execute_one()
    assert lab.local.view()["paceMs"]["toReceipt"] == [50, 1]


@pytest.mark.parametrize("reading,expected", [(10.05, None), (11.61, "unknown")])
def test_effect_must_be_sampled_after_receipt_and_before_its_actual_deadline(
    lab, reading, expected
):
    spec = permit(intent="observe")
    spec["do"] = spec.pop("options")[0]
    spec.update(expect={"path": ["mine", "u", "health"], "lte": 74}, checkMs=850)
    lab.submit(tasks=[spec])
    lab.rt.publish(news(2, hp=88))
    original = lab.rt.log

    def slow(name, row):
        if name == "dispatch" and row.get("status") == "closed":
            lab.clock[0] += 1.5
        original(name, row)

    lab.rt.log = slow
    lab.clock[0] = 10.10
    assert lab.rt.execute_one()
    lab.rt.publish(news(3, hp=72, clock=reading))
    assert [r["result"] for n, r in lab.messages if n == "game-checks"] == (
        [expected] if expected else []
    )
    assert not lab.local.cooperation.summary()["fixed"].get("observed")


def test_timing_failure_does_not_look_like_retryable_sensor_error(lab, monkeypatch):
    import ra2_realtime
    from types import SimpleNamespace

    drv = lab.driver
    drv.expected_session = "match"
    drv.laststatus = ra2_realtime.time.monotonic()
    drv.sensor = SimpleNamespace(
        read=lambda *_: dict(news(2, extra=[contact()]).world, perspective="viewport")
    )
    monkeypatch.setattr(ra2_realtime, "denoise", lambda s: s)

    def fail(name, row):
        assert name == "timing"
        raise OSError("full")

    drv.log = fail
    with pytest.raises(RuntimeError, match="completed observation"):
        drv.observe()


def test_registered_action_cannot_be_reported_as_failed_model_inference(lab):
    q = lab.ask()
    original = lab.actor.board.log

    def fail(name, row):
        if name == "local-control" and row.get("status") == "queued":
            raise OSError("disk busy")
        original(name, row)

    lab.actor.board.log = fail
    lab.local.resolve(q)
    assert lab.rt.fault and lab.rt.end.is_set() and not lab.writes
    assert not lab.rt.execute_one()
    assert not lab.local.cooperation.summary()["qwen"].get("failed")
    assert not [e for e in lab.rt.events if e["kind"] == "local-return"]


def test_optional_evidence_is_flushed_before_reading_error_count(lab, tmp_path):
    from game_session_log import SessionLog

    log = SessionLog(tmp_path, lambda x: x)

    def fail(*args):
        raise OSError("full")

    try:
        ledger = lab.local.cooperation
        log.later(ledger._log_effect, fail, {})
        log.drain()
        assert ledger.summary()["effectLogErrors"] == 1
    finally:
        log.close()


def test_supplement_and_failed_turn_do_not_consume_effect_feedback(lab):
    lab.ready()
    assert lab.rt.execute_one()
    actor = lab.actor
    sample, cursor = lab.rt.snapshot()

    def build():
        return actor.prepare_packet(
            dict(now={}, outstanding=[], outcomes=[], waitingForObservation=[]), sample
        )["localControl"]

    actor.prepare_supplement({"now": {}}, sample)
    assert build()["feedback"]
    actor._ask = lambda *a, **k: "bad-json"
    with pytest.raises((RuntimeError, ValueError)):
        actor.decide(sample, cursor, "", [])
    assert build()["feedback"]
    actor._ask = lambda *a, **k: '{"plan":"ok"}'
    actor.decide(sample, cursor, "", [])
    assert "feedback" not in build()


def test_cooperation_does_not_compete_with_other_modes_or_general_recall(tmp_path):
    from game_experience import GameExperience

    db = tmp_path / "archive.sqlite3"
    row, stats = seed(db)
    coop.remember(db, "g", "solo", "source", row)
    with closing(sqlite3.connect(db)) as con, con:
        item = json.loads(
            con.execute("SELECT data FROM game_experience_versions").fetchone()[0]
        )
        item["origin"]["mode"] = "other"
        con.executemany(
            "INSERT INTO game_experience_versions VALUES(?,?,?,?,?)",
            [
                ("g", f"cooperation-note-{x}", "src", "candidate", json.dumps(item))
                for x in range(65)
            ],
        )
    assert coop.history(db, "g", "solo", "two", stats["profile"])[0]["session"] == "one"
    assert not GameExperience(db).recall("g", ["协作"])

"""Offline tests use no local service, character profile or native driver."""

import itertools
import json
import sqlite3
import threading
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest

from game_experience import GameExperience
from game_local_advice import LocalChoice
from game_local_ballot import attention, authorization
from game_local_memory import LocalBook, remember
from ra2_delegation import present


def scene(*actions):
    return {
        "intent": "穿过栅栏，前往会合点",
        "event": {"kind": "damage", "ids": ["u"]},
        "observation": {"mine": {"u": {"type": "test", "health": 17, "cell": {"x": 2, "y": 7}}}, "visible": {}},
        "options": dict(zip("ABC", actions)),
    }


A = {"action": "move", "units": ["u"], "cell": {"x": 3, "y": 4}}
B = {"action": "move", "units": ["u"], "cell": {"x": 1, "y": 9}}
C = {"action": "guard", "units": ["u"]}


def test_semantic_targets_are_independent_of_input_position():
    seen = set()
    for perm in itertools.permutations([A, B, C]):
        p = scene(*perm)
        ballot = authorization(p, present)
        votes = []

        def choose(values, instruction, grammar, allowed, votes=votes):
            menu = values["可选操作"]
            votes.append(list(menu))
            name = next(k for k, label in menu.items() if "(1,9)" in label)
            assert name in allowed and name in grammar
            seen.add(name)
            return name

        token = ballot.balanced(choose)
        assert p["options"][token] == B
        assert token.audit["support"] == 3 and token.audit["planned"] == 5
        assert len({v[0] for v in votes}) == len(votes) == 3
    assert len(seen) == 1


def test_position_picker_or_invalid_vote_cannot_issue_a_command():
    ballot = authorization(scene(A, B, C), present)
    for index in range(5):
        token = ballot.balanced(lambda data, *_, i=index: list(data["可选操作"])[i])
        assert token == "Y"
        assert not token.audit["agreement"]
        assert token.audit["offsets"] == list(range(5))
    assert ballot.balanced(lambda *_: "continue") == "X"
    with pytest.raises(ValueError):
        ballot.balanced(lambda *_: "attack")
    with pytest.raises(ValueError):
        authorization(scene(A, A), present)
    with pytest.raises(ValueError):
        authorization(scene(dict(A, action='X" | "hidden')))
    with pytest.raises(ValueError):
        authorization(scene({"action": "attack", "units": ["u"], "target": "gone"}), present)


def test_read_only_keys_never_change_control_or_allow_arbitrary_grammar():
    candidates = {"A": {"id": "13"}, "B": {"id": 'X" | "hidden'}, "C": {"id": "5"}}
    ballot = attention({"plan": {}, "candidates": candidates})
    assert "hidden" not in ballot.grammar
    assert ballot.balanced(lambda data, *_: "keep " + next(iter(data["候选"]))) == "X"
    assert ballot.balanced(lambda *_: "review 13") == "A2"
    assert ballot.balanced(lambda *_: "skip") == "X"
    with pytest.raises(ValueError):
        ballot.balanced(lambda *_: "move")
    with pytest.raises(ValueError):
        attention({"plan": {}, "candidates": {"A": {"id": 4}, "B": {"id": "4"}}})


def test_votes_share_one_deadline(monkeypatch):
    import game_local_advice

    clock = [10.0]
    monkeypatch.setattr(game_local_advice, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    local = LocalChoice(1, "fake", timeout=2.5, present=present)
    timeouts = []

    def choose(*args, timeout):
        timeouts.append(timeout)
        clock[0] += 1
        return "guard"

    monkeypatch.setattr(local, "_pick", choose)
    with pytest.raises(TimeoutError):
        local.choose_authorized(scene(A, B, C))
    assert timeouts == [2.5, 1.5, 0.5]


def test_pending_actor_gets_next_slot(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    calls = []
    started, release = threading.Event(), threading.Event()
    local = LocalChoice(1, "fake", timeout=4, present=present)

    def infer(context, *args, **kwargs):
        if "候选" in context:
            calls.append("read")
            started.set()
            assert release.wait(2)
            return "skip"
        calls.append("authorized")
        return "guard"

    monkeypatch.setattr(local, "_pick", infer)
    packet = {"plan": {}, "candidates": {"A": {"id": 2}, "B": {"id": 3}}}
    with ThreadPoolExecutor(max_workers=2) as pool:
        observer = pool.submit(local, packet)
        assert started.wait(2)
        actor = pool.submit(local.choose_authorized, scene(C))
        with local._ready:
            assert local._ready.wait_for(lambda: local._priority == 1, timeout=0.5)
        release.set()
        assert actor.result() == "A"
        assert observer.result() == "X"
    assert calls == ["read", "authorized", "authorized", "read"]
    assert not local._busy and not local._priority


def test_failure_releases_the_inference_slot(monkeypatch):
    local = LocalChoice(1, "fake", present=present)
    monkeypatch.setattr(local, "_pick", lambda *args, **kwargs: "made-up")
    with pytest.raises(ValueError):
        local.choose_authorized(scene(A))
    assert not local._busy and not local._priority
    monkeypatch.setattr(local, "_pick", lambda *args, **kwargs: "skip")
    assert local({"plan": {}, "candidates": {"A": {"id": 1}}}) == "X"


def story(session):
    return {
        "session": session,
        "native": {"sessionId": session, "source": "native-game-loop", "outcome": "victory"},
        "reflection": {"review": "穿过栅栏以后，走到会合点才知道队友已经走了。"},
    }


def test_shared_ledger_round_trip_cannot_promote_or_resurrect(tmp_path):
    db = tmp_path / "db"
    store = GameExperience(db)
    assert not remember(db, "g", "campaign", "e", dict(story("m"), session="another"))
    note = remember(db, "g", "campaign", "e", story("m"))
    assert note["added"] and not remember(db, "g", "campaign", "dup", story("m"))["added"]
    current = LocalBook.capture("g", "m", database=db)
    other = LocalBook.capture("another", "n", database=db)
    assert not current.cards and not other.cards
    book = LocalBook.capture("g", "n", database=db)
    assert not book.recall(scene(A), control=True)
    assert not book.recall({"plan": {"a": "刚到会合点", "b": "栅栏"}}, control=False)
    ref = book.recall(scene(A), control=False)
    assert ref[0]["source"] == "game-event:e" and not ref[0]["verified"]
    assert store.record("g", note["id"], "later", "retire", {}, parent=note["source"])
    assert not remember(db, "g", "campaign", "dup2", story("m"))["added"]
    assert not LocalBook.capture("g", "n", database=db).cards


def test_latest_version_and_verified_floor_gate_controls(tmp_path):
    path = tmp_path / "x"
    ledger = GameExperience(path)
    card = {"when": "穿过栅栏时走到会合点", "claim": "原地核实旧局队友位置", "tags": ["集合"]}
    for k in ("l", "viewer-x"):
        ledger.record("g", k, "v1", "keep", card)
    packet = scene(C)
    version = {"id": "viewer-x", "source": "v0", "verdict": "keep", "card": card}
    book = LocalBook.capture("g", "n", database=path, viewers=[version])
    assert not book.cards  # bare keep, no previous source and no tests
    ledger.record("g", "l", "v2", "revise", card)
    assert not LocalBook.capture("g", "n", database=path, viewers=[version]).cards
    vetted = LocalBook.capture("g", "n", database=path, viewers=[dict(version, source="v1")])
    assert vetted.recall(packet, control=False)[0]["id"] == "viewer-x"
    assert not vetted.recall(packet, control=True)
    assert not vetted.recall({"intent": "采蘑菇"}, control=True)
    ledger.record("g", "viewer-x", "v2", "retire", card)
    assert not LocalBook.capture("g", "n", database=path, viewers=[dict(version, source="v1")]).cards


def test_overlap_does_not_substitute_for_a_confirmed_trigger(tmp_path):
    path = tmp_path / "ledger"
    ledger = GameExperience(path)
    packet = dict(scene(C), intent="坦克受损且装甲集结尚未完成")
    packet["observation"]["mine"]["u"]["type"] = "mtnk"
    for i, when in enumerate(("只限潜艇出现在航母附近", "坦克受损且装甲集结完成", "damage")):
        key = f"t{i}"
        card = {"when": when, "claim": "旧局 1234、AB12345、123,456", "expect": "有回执", "tags": ["damage", "mtnk"]}
        ledger.record("g", key, "first", "candidate", card)
        item = {"id": key, "source": "first", "card": card}
        evidence = [{"lessonSource": "first", "expect": "有回执", "confirmed": True, "step": 9}]
        ledger.review("g", item, evidence, lambda _: {"verdict": "keep", "steps": [9]}, "second")
        book = LocalBook.capture("g", "n", database=path)
        hits = book.recall(packet, control=True)
        if i != 2:
            assert not hits
        else:
            assert hits[0]["id"] == "t2"
            assert not any(x in hits[0]["text"] for x in ("1234", "AB12345", "123,456"))
            assert not book.recall(dict(packet, event={"kind": "other"}), control=True)


def test_retired_review_beyond_snapshot_boundary_remains_inactive(tmp_path):
    path = tmp_path / "book"
    ledger = GameExperience(path)
    old = story("old")
    stored = remember(path, "g", "campaign", "original", old)
    ledger.record("g", stored["id"], "retired", "retire", {})
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany(
            "INSERT INTO game_experience_versions VALUES(?,?,?,?,?)",
            [("g", f"k{i}", "other", "candidate", "{}") for i in range(515)],
        )
        db.execute("CREATE TABLE events(id,kind,created,data)")
        db.execute("INSERT INTO events VALUES ('original','campaign-reflection',1,?)", (json.dumps(old),))
    store = SimpleNamespace(connect=lambda: closing(sqlite3.connect(path)), learning=SimpleNamespace(all=list))
    assert not LocalBook.capture("g", "n", database=path, store=store).cards


@pytest.mark.parametrize("confirmed,step", [("false", 3), (True, 3.0), (1, 3), (True, True)])
def test_loose_receipts_do_not_verify_steps(tmp_path, confirmed, step):
    db = tmp_path / "db"
    store = GameExperience(db)
    card = {"when": "damage", "expect": "registered", "claim": "observed", "tags": ["damage"]}
    store.record("g", "k", "begin", "candidate", card)
    result = store.review(
        "g",
        {"id": "k", "source": "begin", "card": card},
        [{"step": step, "expect": "registered", "confirmed": confirmed, "lessonSource": "begin"}],
        lambda _: {"steps": [int(step)], "verdict": "keep"},
        "later",
    )
    assert result["effectiveVerdict"] == "inconclusive"
    assert not LocalBook.capture("g", "other", database=db).cards


def test_revising_a_personal_story_does_not_turn_it_into_a_trigger(tmp_path):
    db = tmp_path / "book"
    store = GameExperience(db)
    note = remember(db, "g", "campaign", "a", story("old"))
    item = store.recall("g", ["复盘"])[0]
    steps = [{"step": 1, "expect": "result", "confirmed": True, "lessonSource": note["source"]}]
    store.review(
        "g",
        item,
        steps,
        lambda _: {
            "verdict": "revise",
            "steps": [1],
            "claim": "observed",
            "when": "damage",
            "expect": "result",
            "tags": ["damage"],
        },
        "b",
    )
    item = store.recall("g", ["damage"])[0]
    steps[0]["lessonSource"] = item["source"]
    store.review("g", item, steps, lambda _: {"steps": [1], "verdict": "keep"}, "c")
    book = LocalBook.capture("g", "other", database=db)
    assert book.recall(scene(A), control=False) and not book.recall(scene(A), control=True)


def test_temporal_replay_and_unrelated_game_data(tmp_path):
    @contextmanager
    def connect():
        with closing(sqlite3.connect(tmp_path / "log")) as db, db:
            yield db

    with connect() as db:
        db.execute("CREATE TABLE events(id,kind,created,data)")
        for i, row in enumerate((story("prior"), story("current"), story("future"))):
            db.execute(
                "INSERT INTO events VALUES (?,?,?,?)", (f"e{i}", "campaign-reflection", i + 1, json.dumps(row))
            )
    ledger = SimpleNamespace(connect=connect)
    book = LocalBook.capture("new", "current", store=ledger, before=3)
    assert [c.source for c in book.cards] == ["game-event:e0"]
    assert not book.recall(scene(C), control=True)
    assert not LocalBook.capture("new", "current", store=ledger, before=1).cards

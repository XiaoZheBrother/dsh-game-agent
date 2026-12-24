"""Review integrity, isolation and applicability of retractable manual priors."""

from contextlib import closing
from types import SimpleNamespace as NS
import json
import sqlite3

import pytest

from game_principles import Principles, Prior, RTS, situations


def kitchen(role, pkt):
    return set(pkt["signals"]), {s: {"stock": pkt["stock"]} for s in ("milk", "sugar", "water")}


def enter(book, frame, stock=0, signals=("milk",), role="cook"):
    pkt = {"stock": stock, "signals": signals}
    book.attach(role, NS(session=book.session, tick=frame, world={}), pkt)
    return [item["key"] for item in pkt.get("principles", [])]


def book_at(path, session="a"):
    return Principles(
        path,
        "kitchen",
        session,
        [
            Prior("milk", 60, "hot", "try cold", "drink ready"),
            Prior("sugar", 80, "jar", "taste", "less sour"),
            Prior("water", 70, "glass", "drink", "less thirsty"),
        ],
        kitchen,
    )


def result(session, frame=50):
    return dict(sessionId=session, frame=frame, outcome="defeat", source="native-game-loop")


def proposal(verdict="keep", frames=None, **kwargs):
    return dict(
        principleReviews=[
            dict(key="milk", frames=frames or [1, 4], verdict=verdict, reason="visible stock changed", **kwargs)
        ]
    )


def expose(book):
    enter(book, 1)
    enter(book, 4, 2)
    assert book.prompt()


def test_priority_is_not_confidence_or_a_direct_order(tmp_path):
    notebook = book_at(tmp_path / "lessons")
    water = ["milk", "sugar", "water"]
    assert enter(notebook, 1, signals=water) == ["sugar", "water"]
    assert enter(notebook, 2, signals=water) == ["milk"]
    assert enter(notebook, 3, signals=water) == []
    assert enter(notebook, 4, signals=water, role="taster") == ["sugar", "water"]
    assert enter(notebook, 5, signals=[]) == []
    assert enter(notebook, 4) == []  # out of order
    assert enter(notebook, 6) == []  # same session, same source
    assert notebook.read(["milk"])[0]["key"] == "milk"
    assert notebook.read()[0]["verdict"] == "candidate"
    assert not notebook.store.recall("kitchen", water)
    outside = dict(stock=9, signals=water)
    notebook.attach("inventory", NS(session="other", tick=7, world={}), outside)
    assert "principles" not in outside
    assert not notebook.prompt()


def test_revise_keep_and_retire_prior_preserve_older_records_even_on_new_session(tmp_path):
    db = tmp_path / "versions"
    first, older_reader = book_at(db), book_at(db, "b")
    expose(first)
    expose(older_reader)
    review = proposal("revise", when="cold", claim="observe before acting", expect="choice", priority=8)
    assert first.finish(result("a"), review, "e1")[0]["applied"]
    assert not first.finish(result("a"), review, "again")[0]["applied"]
    assert not older_reader.finish(result("b"), proposal("retire"), "stale")[0]["applied"]
    second = book_at(db, "c")
    assert second.read()[-1]["claim"] == "observe before acting"
    assert second.read()[-1]["priority"] == 8
    expose(second)
    assert second.finish(result("c"), proposal(), "e2")[0]["applied"]
    third = book_at(db, "d")
    assert third.read()[-1]["verdict"] == "keep"
    expose(third)
    assert third.finish(result("d"), proposal("retire"), "e3")[0]["applied"]
    assert not book_at(db, "e").read(["milk"])
    with closing(sqlite3.connect(db)) as con:
        rows = con.execute(
            "SELECT source,verdict,data FROM game_experience_versions "
            "WHERE lesson='strategic-prior-milk' ORDER BY rowid"
        ).fetchall()
    assert [r[1] for r in rows] == ["candidate", "revise", "keep", "retire"]
    for i, row in enumerate(rows[1:]):
        evidence = json.loads(row[2])["lastReview"]
        assert evidence["previous"] == rows[i][0]
        assert evidence["event"] == f"e{i + 1}"
        assert [x["frame"] for x in evidence["observations"]] == [1, 4]


def test_only_an_exact_pair_shown_to_reviewer_can_change_a_prior(tmp_path):
    book = book_at(tmp_path / "no")
    enter(book, 1)
    enter(book, 4, 1)
    assert not book.finish(result("a"), proposal(), "e")
    assert book.prompt()
    enter(book, 7, 2)
    dup = proposal()
    dup["principleReviews"] *= 2
    for bad in (
        dup,
        proposal(frames=[1, 7]),
        proposal(frames=[4, 1]),
        proposal("revise"),
        proposal("revise", when="A", claim="B", expect="C", priority=True),
        proposal(frames=[True, 4]),
        {"principleReviews": [{"key": "sugar"}]},
    ):
        assert not book.finish(result("a"), bad, "e")
    for end in (
        None,
        result("other"),
        result("a", 3),
        dict(result("a"), outcome="running"),
        dict(result("a"), source="agent"),
    ):
        assert not book.finish(end, proposal(), "e")
    assert not book.finish(result("a"), proposal(), None)
    assert book.finish(result("a"), proposal(), "e")[0]["applied"]


def test_claims_require_relevant_capabilities_not_the_map_or_known_roster():
    supply = dict(
        mode="possible",
        links={"field": {"worker": 0, "site": 1}},
        capacity=True,
        rosterOffered=["worker"],
        windowSec=60,
    )
    desk = dict(
        supply=supply, pressure={"type": "unique", "offered": False}, windowSec=1, lanes={"1": {"idleSec": 1}}
    )
    pkt = dict(now={"cash": 7}, operations=desk)

    def active(role):
        return situations(role, pkt)[0]

    assert active("strategy") == {"economy", "parallel"}
    ticket = dict(link="field", missing=["worker"])
    supply["open"] = [dict(ticket, unknown=True)]
    assert "supply" not in active("strategy")
    supply["open"] = [ticket]
    assert active("strategy") == {"supply", "economy", "parallel"}
    assert active("front") == {"parallel"}
    desk["pressure"]["offered"] = True
    assert "trade" in active("front")
    assert "trade" not in active("base")
    desk["lanes"]["1"]["idleSec"] = 60
    assert "production" in active("base")
    del supply["links"]
    assert "supply" not in active("strategy")
    for bad in (None, {"worker": None}, [1], {"missing": {}}):
        supply["links"] = bad
        assert "supply" not in active("strategy")
    for mode in ("finite", "external", "unknown"):
        supply["mode"] = mode
        assert not active("base") & {"supply", "economy"}
    supply["capacity"] = False
    assert not active("strategy")
    pkt.update(previousAttempts=[{}], mission=dict(totals={"ordered": 9}, unchanged={"new": [62, 3, 1]}))
    assert active("strategy") == {"progress", "search", "replay"}
    assert active("speaker") is None


def test_reversal_is_visible_even_if_the_final_observation_matches_the_first(tmp_path):
    book = book_at(tmp_path / "reverted")
    for frame, amount in [(1, 0), (2, 1), (3, 0)]:
        enter(book, frame, amount)
    assert book.prompt()
    assert [item["frame"] for item in book.reviewed_rows["milk"]["observations"]] == [2, 3]
    assert not book.finish(result("a"), proposal(frames=[1, 2]), "old")


def test_missing_evidence_alone_cannot_invalidate_a_prior(tmp_path):
    book = book_at(tmp_path / "gap")
    enter(book, 1, dict(flow={"credits": 2}, mode="possible", sites=3))
    enter(book, 2, dict(mode="unknown", sites=3))
    enter(book, 3, dict(flow={"credits": None}, sites=3))
    assert not book.prompt()
    assert not book.finish(result("a"), proposal("retire", frames=[1, 3]), "source")
    enter(book, 4, dict(flow={"credits": 3}, sites=3))
    enter(book, 7, dict(flow={}, sites=3))
    assert book.prompt()
    assert book.finish(result("a"), proposal(), "verified-pair")[0]["applied"]


def test_duplicate_keys_are_rejected(tmp_path):
    with pytest.raises(ValueError):
        Principles(tmp_path / "dup", "rts", "s", [RTS[0]] * 2, situations)


def test_bad_optional_evidence_does_not_block_a_decision_or_poison_review(tmp_path):
    book = book_at(tmp_path / "partial")
    pkt = {}
    book.attach("cook", NS(session="a", tick=0, world={}), pkt)
    assert pkt == {"principlesUnavailable": True}
    assert not enter(book, 1, float("nan"))
    assert enter(book, 2, 2) == ["milk"]
    assert not book.prompt()

"""Replay boundaries for team movement, known contacts and per-role history."""

import pytest
from game_survey import ContactLog, Coverage, Survey, visible_contacts


@pytest.mark.parametrize("new_first", [True, False])
def test_sector_count_is_independent_of_team_order(new_first):
    log = Coverage(12)
    log.update("s", 0, [("u", (1, 2))], set(), [])
    wave = [("u", (16, 5)), ("v", (15, 1))]
    log.update("s", 2, wave if new_first else reversed(wave), set(), [])
    assert (log.moves, log.repeats, log.last_new) == (1, 0, 2)
    log.update("s", 3, [("u", (2, 2)), ("v", (3, 2))], {"u"}, [])
    assert (log.moves, log.repeats, log.last_new) == (3, 2, 2)
    assert log.screen == {(0, 0): 3}
    log.update("s", 4, [], set(), [])
    log.update("s", 5, wave, set(), [])
    assert log.moves == 3
    for session, tick in (("s", 1), ("new", 6)):
        with pytest.raises(ValueError):
            log.update(session, tick, [], set(), [])


def test_unknown_history_is_id_free_and_never_overwrites_a_new_sighting():
    contact = {"id": "past-target", "type": "A", "kind": "vehicle", "cell": [1, 2]}
    old = ContactLog()
    rows = [contact, dict(contact, id="our"), dict(contact, id="friend", relation="ally"),
            dict(contact, id="env", relation="neutral"), dict(contact, id="incomplete", cell=None)]
    old.see(1, visible_contacts(rows, {"our"}))
    old.see(3, visible_contacts([dict(contact, cell=[24, 1])], set()))
    assert old.rows() == [["A", "vehicle", "unknown", [1, 2, 1], [24, 1, 3]]]
    log = Coverage(12)
    survey = Survey({"one": {"contacts": old.rows()}}, log, "new")
    assert "past-target" not in str(survey.archive())
    assert survey.archive([25, 1], "A", 1)[0]["sector"] == [2, 0]
    assert survey.archive(kind="B") == []
    log.update("new", 0, [("u", (2, 3))], set(), [])
    first = survey.update("front", 0)
    assert [0, 0, ["A"], 0, None, {}] in first["pastAreas"]
    assert "observedByType" not in first
    assert survey.update("front", 0) == {}
    assert survey.update("base", 0) == {}
    assert survey.update("intel", 0) == first
    log.update("new", 1, [("u", (26, 5))], {"u"}, [("w", "A", "vehicle", "enemy", (27, 5))])
    assert survey.update("front", 0) == {}
    next_ = survey.update("front", 1)
    assert next_["sinceLast"] == [1, 1, 0]
    assert next_["observedByType"] == [["A", 27, 5, 1, "enemy", "vehicle"]]
    assert next_["pastAreas"][-1] == [2, 0, ["A"], 1, 1, {"A": 1}]
    assert log.read("old", 10, {}) == {}


def test_single_repeat_in_a_crowded_zone_does_not_imply_other_types_seen():
    log = Coverage(8)
    rows = [["B", "building", "unknown", [8*i, 1, i], [8*i, 1, i]] for i in range(12)]
    survey = Survey({"one": {"contacts": rows}, "two": {"contacts": [
        ["A", "vehicle", "enemy", [1, 1, 2], [1, 1, 2]]]}}, log, "new")
    log.update("new", 101, [("u", (2, 2))], {"u"}, [("x", "A", "vehicle", "enemy", (2, 1))])
    snap = survey.update("strategy", 101)
    assert snap["pastAreas"][0] == [0, 0, ["A", "B"], 101, 101, {"A": 101}]
    assert len(snap["pastAreas"]) == 6
    assert Survey({}, log, "new").update("front", 101)["passedSectors"] == 1


def test_repeating_landmarks_do_not_hide_the_rest_of_the_archive():
    log = Coverage(8)
    rows = [["X", "vehicle", "unknown", [8*i, 1, i], [8*i, 1, i]] for i in range(15)]
    survey = Survey({"one": {"contacts": rows}, "two": {"contacts": rows[:4]}}, log, "new")

    def read(role, when):
        view = survey.update(role, when)["pastAreas"]
        keys = [tuple(row[:2]) for row in view]
        assert len(view) == len(set(keys)) == 6
        assert set(keys[:4]) == {(i, 0) for i in range(4)}
        return keys

    log.update("new", 20, [("u", (1, 100))], set(), [])
    start = read("front", 20)
    # Polling, old submissions or waiting cannot churn the historical context.
    log.update("new", 30, [("u", (1, 101))], set(), [])
    assert read("front", 30) == start
    found = set(start)
    for i in range(1, 7):
        log.update("new", 30+i, [("u", (1+8*i, 101))], set(), [])
        found.update(read("front", 30+i))
    assert found == set(survey.ordered)
    # Another role has independent history even if it first looks much later.
    assert read("intel", 36) == start
    assert survey.update("front", 35) == {}
    assert survey.update("strategy", 36)["pastAreas"][0][5] == {}
    log.update("new", 51, [("u", (1, 100))], set(), [])
    assert read("intel", 51) == start
    assert len(survey.archive(kind="X", limit=100)) == 15


def test_alternating_context_does_not_mutate_the_ledger_or_reintroduce_old_types():
    log = Coverage(5)
    old = [[str(i), "unit", "unknown", [i*5, 0, i], [i*5, 0, i]] for i in range(8)]
    survey = Survey({"a": {"contacts": old}}, log, "b")
    log.update("b", 1, [], set(), [])
    before = survey.update("front", 1)["pastAreas"]
    before[0][2].append("invented")
    log.update("b", 2, [("p", (1, 0))], {"p"}, [("now", "0", "unit", "enemy", (1, 0))])
    snap = survey.update("front", 2)
    assert all(x[2] == [str(x[0])] for x in snap["pastAreas"])
    assert snap["observedByType"] == [["0", 1, 0, 2, "enemy", "unit"]]
    assert log.read("b", 2, survey.sectors)["visits"][(0, 0)] == (2, 2, {"0": 2})
    assert len(set(tuple(v[:2]) for v in snap["pastAreas"])) == 6


def test_same_ground_spans_changed_orders_but_counts_new_local_observations():
    ledger = Coverage(10)
    survey = Survey({}, ledger, "s")

    def step(tick, x, visible=()):
        units = [] if x is None else [("a", (x, 1))]
        ledger.update("s", tick, units, set(), visible)

    step(1, 1)
    survey.update("front", 1, clock=5)
    step(5, 11)
    assert "sameGround" not in survey.update("front", 5, clock=20)
    step(8, 12)
    survey.update("intel", 8, clock=30)
    contact = ("z", "kind1", "vehicle", "enemy", (19, 1))
    step(10, 1, [contact])
    # Two roles first learned the footprint at different times.
    assert survey.update("front", 10, clock=40)["sameGround"] == [20, 1, 1, 1]
    assert survey.update("intel", 10, clock=40)["sameGround"] == [10, 1, 1, 1]
    assert survey.update("front", 9, clock=100) == {}
    assert survey.update("front", 10, clock=100) == {}
    step(11, 11, [contact, ("another", *contact[1:])])
    assert survey.update("front", 11, clock=62)["sameGround"] == [42, 2, 2, 1]
    step(12, None)
    step(13, 1)
    assert survey.update("front", 13, clock=80)["sameGround"] == [60, 2, 2, 1]
    step(14, 11)
    assert survey.update("front", 14, clock=85)["sameGround"] == [65, 3, 2, 1]
    step(15, 21)
    assert "sameGround" not in survey.update("front", 15, clock=90)
    step(16, 21)
    assert survey.update("front", 16, clock=100)["sameGround"] == [10, 0, 0, 0]
    assert "sameGround" not in survey.update("intel", 16, clock=103)
    assert "sameGround" not in survey.update("strategy", 16)


def test_no_duration_without_clock_or_after_clock_rewind():
    ledger = Coverage(2)
    survey = Survey({}, ledger, "s")
    for tick, clock in enumerate([None, 25, 24, float("nan"), 60, 65], 1):
        ledger.update("s", tick, [("u", (1, 1))], set(), [])
        result = survey.update("front", tick, clock=clock)
        if tick <= 5:
            assert "sameGround" not in result
        else:
            assert result["sameGround"] == [5, 0, 0, 0]

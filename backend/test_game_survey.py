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

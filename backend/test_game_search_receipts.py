"""An old sighting and a camera order do not establish a successful search."""
import pytest

from game_survey import Coverage, SearchJournal, Survey

target = ("ephemeral", "unit", "vehicle", "enemy", (17, 3))
other = ("sibling", "unit", "vehicle", "enemy", (35, 30))


def event(key, method="send", outcome="not-sent", *, to=None, action="watch", at=1):
    par = {"target": target[0], "action": action} if to is None else {"cell": to}
    req = {"method": method, "params": par}
    return [{"key": key, "status": "queued", "at": at, "request": req},
            {"key": key, "status": "closed", "at": at + .1, "receipt": {"status": outcome}}]


def ledger():
    cover = Coverage(12)
    seen = []
    feed = SearchJournal(lambda kind, row: seen.append((kind, row)), cover)
    survey = Survey({}, cover, "match")
    return cover, feed, seen, survey


def review(cover, tick, x=9, contacts=(), extra=()):
    cover.update("match", tick, [("self", (x, 4)), *extra], {"self", *(z[0] for z in contacts)}, contacts)


def submit(feed, *events):
    for row in events:
        feed("dispatch", row)


def test_closed_miss_survives_camera_motion_and_different_unit_of_same_type():
    cover, feed, written, survey = ledger()
    review(cover, 1, contacts=[target])
    review(cover, 2, contacts=[other])
    pair = event("3.2")
    submit(feed, *pair)
    assert written == [("dispatch", i) for i in pair]
    review(cover, 3, x=13, contacts=[other])
    pending = survey.update("front", 3)["missed"]
    assert len(pending) == 1
    item = pending[0]
    assert item["order"] == "3.2" and item["status"] == "not-sent"
    assert item["sighting"] == ["unit", "enemy", 17, 3, 1]
    assert item["closest"] == [4, 3] and item["cameraOrders"] == 0
    assert "ephemeral" not in str(item)
    item["sighting"][2] = 90
    assert survey.update("intel", 3)["missed"][0]["sighting"][2] == 17
    submit(feed, *event("4.1", "look", "submitted", to={"x": 17, "y": 3}))
    submit(feed, *event("4.2", "look", "rejected", to={"x": 17, "y": 3}))
    submit(feed, *event("4.3", "move", "submitted", to={"x": 17, "y": 3}))
    review(cover, 4, x=12)
    item = survey.update("front", 4)["missed"][0]
    assert item["cameraOrders"] == 1 and item["closest"] == [4, 3]
    review(cover, 5, extra=[("other-unit", (17, 3))])
    assert survey.update("front", 5)["missed"][0]["closest"] == [0, 5]
    review(cover, 6, x=2)
    assert "missed" not in survey.update("front", 6)
    assert survey.update("intel", 6)["missed"][0]["closest"] == [0, 5]
    review(cover, 7, contacts=[target])
    assert survey.update("front", 7)["missed"] == []
    assert survey.update("front", 6) == {}
    assert cover.read("other", 7, {}) == {}


def test_accepted_command_clears_its_miss_only_and_not_a_claim_of_success():
    cover, feed, _, survey = ledger()
    review(cover, 1, contacts=[target])
    submit(feed, *event("2.1", outcome="submitted"))
    submit(feed, *event("3.1", outcome="rejected"))
    review(cover, 2)
    row = survey.update("front", 2)["missed"][0]
    assert row["previousSubmission"] == "2.1"
    submit(feed, *event("4.1", outcome="submitted", action="other"))
    review(cover, 3)
    assert "missed" not in survey.update("front", 3)
    assert survey.update("strategy", 3)["missed"][0]["order"] == "3.1"
    submit(feed, *event("5.1", outcome="submitted"))
    review(cover, 4)
    assert survey.update("front", 4)["missed"] == []


def test_never_track_unseen_objects_or_unconfirmed_and_partial_outcomes():
    cover, feed, _, survey = ledger()
    review(cover, 1)
    submit(feed, *event("6.1"))
    review(cover, 2, contacts=[target])
    for i, status in enumerate(["partial", "unknown", "cancelled"]):
        submit(feed, *event(f"x{i}", outcome=status))
    review(cover, 3)
    assert "missed" not in survey.update("front", 3)
    submit(feed, *event("7.1"))
    review(cover, 4, extra=[(target[0], target[-1])])
    assert "missed" not in survey.update("front", 4)


def test_recover_closed_journal_only_in_recorded_order_no_reissue():
    cover, feed, written, survey = ledger()
    review(cover, 1, contacts=[target])
    history = [*event("1.1", at=1.2), *event("2.1", "look", "submitted", to={"x":17,"y":3}, at=2.3)]
    stream = feed.replay(history)
    stream(1.21)
    assert not written
    review(cover, 2, x=17)
    assert "missed" not in survey.update("front", 2)
    stream(2.1)
    review(cover, 3, x=12)
    row = survey.update("front", 3)["missed"][0]
    assert row["cameraOrders"] == 0 and row["closest"] == [5, 3]
    stream(float("inf"))
    review(cover, 4, x=11)
    assert survey.update("front", 4)["missed"][0]["cameraOrders"] == 1
    assert not written


def test_never_suppress_durable_log_error_or_forward_fake_closure():
    cover, _, _, survey = ledger()
    review(cover, 1, contacts=[target])
    def broken(kind, row):
        if row.get("status") == "closed":
            raise OSError("not written")
    feed = SearchJournal(broken, cover)
    with pytest.raises(OSError):
        submit(feed, *event("1.1"))
    review(cover, 2)
    assert "missed" not in survey.update("front", 2)


def test_queued_at_first_observation_is_joined_after_the_origin_frame():
    cover, feed, written, _ = ledger()
    pair = event("a.1", at=5)
    pair[0]["origin"] = 10
    pair[1]["at"] = 5
    history = [*pair, *event("b.1", "look", "submitted", to={"x": 17, "y": 3}, at=5.1)]
    stream = feed.replay(history)
    stream(5, before_frame=10)
    review(cover, 10, contacts=[target])
    stream(6, before_frame=11)
    review(cover, 11)
    item = cover.recheck("match", 11)["missed"][0]
    assert item["order"] == "a.1" and item["cameraOrders"] == 1
    assert not written


def test_resume_an_interruption_once_and_preserve_the_writer(tmp_path):
    from game_session_log import SessionLog, read_stream, settle_interrupted

    cover = Coverage(12)
    log = SessionLog(tmp_path, lambda w: w)
    try:
        feed = SearchJournal(log, cover)
        assert feed.later == log.later
        check = Survey({}, cover, "match")
        review(cover, 1, contacts=[target])
        past = event("2.1")[:1]
        log("dispatch", past[0])
        feed.replay(past)(2)
        review(cover, 2)
        settle_interrupted(past, feed)
        assert check.update("front", 2)["missed"][0]["order"] == "2.1"
        replayed = read_stream(tmp_path, "dispatch")
        settle_interrupted(replayed, feed)
        assert [s["status"] for s in replayed] == ["queued", "closed"]
        assert read_stream(tmp_path, "dispatch") == replayed
    finally:
        log.close()


@pytest.mark.parametrize("change", ["friend", "our_offscreen_site", "type", "owner"])
def test_changed_identity_clears_submissions_open_actions_and_pending_targets(change):
    from game_world import SpatialHistory

    timeline = SpatialHistory()
    feed = SearchJournal(lambda *_: None, timeline.coverage)
    enemy = dict(id="ephemeral", owner=2, relation="enemy", type="X", kind="building", cell=dict(x=5,y=4))
    timeline.add("one", 1, [], [enemy])
    submit(feed, *event("1", outcome="submitted"), *event("2"))
    pending = event("3")
    submit(feed, pending[0])
    if change == "our_offscreen_site":
        timeline.add("one", 2, [dict(enemy, owner=1, relation="self")], [])
    else:
        values = {"friend": dict(relation="ally"), "type": dict(type="Y"), "owner":dict(owner=4)}
        timeline.add("one", 2, [], [dict(enemy, **values[change])])
    timeline.add("one", 3, [], [enemy])
    submit(feed, pending[1])
    timeline.add("one", 4, [], [])
    assert timeline.coverage.recheck("one", 4)["missed"] == []
    submit(feed, *event("4"))
    timeline.add("one", 5, [], [])
    fresh = timeline.coverage.recheck("one", 5)
    assert len(fresh["missed"]) == 1
    assert fresh["missed"][0]["previousSubmission"] is None
    assert not timeline.coverage.recheck("one", 2)["available"]
    assert not timeline.coverage.recheck("other", 5)["available"]


def test_only_real_mobile_units_can_reach_a_point_and_query_is_detached():
    from types import SimpleNamespace as NS
    from game_world import SpatialHistory
    from ra2_campaign import CampaignTools
    from ra2_realtime import is_projectile

    timeline = SpatialHistory()
    feed = SearchJournal(lambda *_: None, timeline.coverage, is_projectile)
    x = dict(id="ephemeral", owner=2, relation="enemy", type="X", kind="building", cell=dict(x=5,y=4))
    timeline.add("one", 1, [], [x])
    submit(feed, *event("2"))
    owned = [dict(x, id="site", owner=1, relation="self")]
    owned.extend(dict(x, id="P"+v, kind="aircraft", type=v, owner=1, relation="self")
                 for v in ("DMISL", "V3ROCKET", "CMISL"))
    timeline.add("one", 2, owned, [])
    assert timeline.coverage.recheck("one", 2)["missed"][0]["closest"] is None
    own_unit = dict(owned[0], id="new", kind="vehicle", cell=dict(x=6,y=10))
    timeline.add("one", 3, [*owned, own_unit], [])
    tools = NS(game=NS(timeline=timeline))
    def lookup():
        return CampaignTools.query(tools, "map", {"missed": True}, NS(session="one", tick=3))
    result = lookup()
    assert result["missed"][0]["closest"] == [6, 3]
    result["missed"][0]["sighting"].pop()
    assert lookup()["missed"][0]["sighting"] == ["X", "enemy", 5, 4, 1]

"""The shared notebook must keep a read-ahead separate from firsthand experience."""

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace as NS

import game_study as study
import pytest
from game_experience import GameExperience
from game_principles import Principles
from ra2_campaign import CampaignTools, options, preflight_study, study_observations

A = "The night train has arrived. Keep the station clock running."
B = "Deliver fresh milk to the passengers before the train leaves."


def tip(key, roles, text, watch="clock", priority=90):
    return {
        "key": key,
        "roles": roles,
        "when": "equipment is available",
        "claim": text,
        "expect": "recheck the clock",
        "sources": ["notes"],
        "watch": [watch],
        "priority": priority,
    }


def pack():
    return {
        "game": "station",
        "edition": "day",
        "checked": "2026-12-25",
        "sources": {"notes": {"title": "Station tips", "url": "https://example.org/tips"}},
        "common": [tip("service", ["base"], "replacement parts")],
        "stages": [
            {
                "id": "one",
                "title": "Arrival",
                "match": study.anchor(A, ["Title ·"]),
                "use": ["service"],
                "cards": [
                    tip("clock", ["base", "strategy"], "cover the clock", priority=99),
                    tip("gate", ["front", "intel"], "watch the far gate"),
                ],
            },
            {
                "id": "two",
                "title": "Departure",
                "match": study.anchor(B),
                "use": [],
                "cards": [tip("milk", ["front"], "cool the milk", watch="can")],
            },
        ],
    }


@pytest.fixture
def db(tmp_path):
    f = tmp_path / "character.sqlite3"
    GameExperience(f)
    return f


def test_later_shared_reading_is_scoped_revisable_and_not_an_order(db):
    old = pack()
    assert study.import_pack(db, old) == 4
    extended = pack()
    extra = tip("fuel", ["base"], "check fuel cost", "@supply", 97)
    extra["topics"] = ["service"]
    extended["common"].append(extra)
    assert study.import_pack(db, extended) == 1
    assert study.import_pack(db, extended) == 0
    key = "brief.day.shared.fuel"
    assert key not in study.prepare(db, "station", B).active
    opening = study.prepare(db, "station", A)
    assert "check fuel cost" in opening.opening("base")
    assert "check fuel cost" not in opening.opening("front")
    assert not opening.opening("speaker")
    assert not GameExperience(db).recall("station", ["service", "fuel"])
    assert not opening.lookup({"query": "fuel"})["instruction"]
    assert opening.lookup({"query": "fuel"})["items"][0]["topics"] == ["service"]
    original = opening.active[key]["card"]["origin"]
    for session, verdict in [("first", "keep"), ("later", "revise"), ("last", "retire")]:
        s = study.prepare(db, "station", A)
        assert s.active[key]["card"]["origin"] == original
        if verdict == "retire":
            assert "try smaller trains" in s.opening("base")
        engine = Principles(db, "station", session, (), lambda *_: (None, {}), study=s, observe=study_observations)
        for tick, owner, cash in [(4, 0, 10), (5, 1, 100), (6, 0, 10), (7, 0, 30)]:
            pkt = {"now": {"cash": cash, "player": owner}, "operations": {"supply": {"capacity": True}}}
            engine.attach("base", NS(session=session, tick=tick, world={}), pkt)
            if tick < 7:
                assert not engine.prompt()
        assert key in engine.prompt()
        change = dict(key=key, frames=[6, 7], reason="cost changed", verdict=verdict,
                      when="on a route", claim="try smaller trains", expect="lower cost")
        result = dict(sessionId=session, source="native-game-loop", frame=9, outcome="victory")
        applied = engine.finish(result, {"principleReviews": [change]}, "evidence")
        assert applied[0]["applied"]
    assert study.import_pack(db, extended) == 0
    assert key not in study.prepare(db, "station", A).active
    assert opening.active[key]["verdict"] == "candidate"
    assert study.import_pack(db, old) == 0


@pytest.mark.parametrize("bad", [[], ["service", "service"], ["unknown"], ["fuel"], "service"])
def test_bad_supplement_cannot_modify_chapters(db, bad):
    v = pack()
    v["common"].append(dict(tip("fuel", ["base"], "fuel"), topics=bad))
    with pytest.raises(ValueError):
        study.import_pack(db, v)
    v = pack()
    v["stages"][1]["cards"][0]["topics"] = ["service"]
    with pytest.raises(ValueError):
        study.import_pack(db, v)
    assert study.prepare(db, "station", A) is None


def test_more_reading_leaves_room_for_the_chapter_and_cannot_cross_editions(db):
    value = pack()
    for i in range(5):
        value["common"].append(dict(tip(f"fuel{i}", ["base"], f"option {i}", priority=100),
                                    topics=["service"]))
    other = pack()
    other["edition"] = "night"
    for s in other["stages"]:
        s["match"] = study.anchor("Night timetable. The next train is on platform " + s["id"])
    study.import_pack(db, value)
    study.import_pack(db, other)
    s = study.prepare(db, "station", A)
    assert s.selected("base")[0].startswith("〔关卡〕")
    assert sum("option" in x for x in s.selected("base")) == 2
    assert len(s.lookup({"query": "service", "page": 2})["items"]) == 2
    second = study.prepare(db, "station", "Night timetable. The next train is on platform one")
    assert not any("topics" in row for row in second.rows)


def test_fact_projection_uses_only_visible_lane_and_owned_position_changes():
    pkt = {"now": {"player": 0, "cash": 90, "mine": [[1, "T", 2, 3, 5, "moving", 0]],
                   "inViewOthers": [[2, "T", 1, "enemy", 3, 8]]},
           "operations": {"supply": {"capacity": True}, "lanes": {
               "a": {"idleSec": 7}, "b": {"active": ["T"]}, "c": {}}}}
    seen = study_observations("front", pkt)
    assert seen["@supply"]["0"]["jobs"] == {"a": [], "b": ["T"]}
    assert seen["@position:T"] == {"1": {"relation": "own", "hp": 5, "x": 2, "y": 3}}
    pkt["now"]["player"] = None
    assert "@supply" not in study_observations("front", pkt)


def test_before_start_no_network_no_actions_and_no_prior_leak(db, tmp_path):
    assert study.import_pack(db, pack()) == 4
    assert study.import_pack(db, pack()) == 0
    selected = study.prepare(db, "station", "Title · " + A.replace(" ", "\n"), required=True)
    assert selected.stage == "one"
    assert "cover the clock" in selected.opening("strategy")
    assert "replacement parts" in selected.opening("base")
    assert "far gate" in selected.opening("front")
    assert "far gate" in selected.opening("intel")
    assert "cover the clock" not in selected.opening("front")
    assert "cool the milk" not in str(selected.audit())
    assert not selected.opening("speaker")
    assert "cover the clock" in selected.opening("solo")
    assert "replacement parts" not in str(study.prepare(db, "station", B).audit())
    assert not GameExperience(db).recall("station", ["clock", "service", "brief.day.one.clock"])
    assert all(i["card"]["tags"] == [] for i in selected.active.values())
    assert study.prepare(db, "other", A) is None
    assert study.prepare(db, "station", B + "\n" + A) is None
    assert study.prepare(db, "station", "Wrong game " + A) is None
    assert study.prepare(db, "station", A + " altered") is None
    with pytest.raises(ValueError):
        study.prepare(db, "station", A + " altered", required=True)
    assert study.prepare(tmp_path / "missing", "station", A) is None
    assert not (tmp_path / "missing").exists()
    tool = object.__new__(CampaignTools)
    tool.study = selected
    info = tool.query("recall", {"topic": "study", "query": "clock"}, None)
    assert info["instruction"] is False
    assert info["origin"] == "external-reading" and info["trusted"] is False
    assert info["items"][0]["sources"][0]["url"] == "https://example.org/tips"
    assert "cool the milk" not in str(info)
    assert selected.lookup({"page": -1})["items"] == []
    assert selected.lookup({"query": []})["items"] == []
    assert selected.lookup({"query": "unknown"})["items"] == []


def test_bad_pack_and_reimport_cannot_override_user_changes(db):
    for bad in (
        {"instructions": "buy more"},
        {"sources": ["missing"]},
        {"priority": True},
        {"claim": "bad\nsecond command"},
        {"roles": ["speaker"]},
        {"watch": [{}]},
    ):
        v = pack()
        v["stages"][0]["cards"][0].update(bad)
        with pytest.raises(ValueError):
            study.import_pack(db, v)
    with closing(sqlite3.connect(db)) as conn:
        assert not conn.execute("SELECT 1 FROM game_experience_versions").fetchone()
    study.import_pack(db, pack())
    p = pack()
    p["stages"][0]["cards"].insert(0, tip("more", ["front"], "spare"))
    p["stages"][1]["cards"][0]["claim"] = "silent override"
    with pytest.raises(ValueError):
        study.import_pack(db, p)
    assert "spare" not in str(study.prepare(db, "station", A).audit())
    assert study.import_pack(db, pack()) == 0


def test_review_preserves_source_and_retraction(db):
    study.import_pack(db, pack())
    s = study.prepare(db, "station", A)

    def visible(role, pkt):
        return pkt["sightings"]

    reviews = Principles(db, "station", "run", (), lambda *_: (set(), {}), study=s, observe=visible)

    def frame(n, entries):
        p = {"sightings": entries}
        reviews.attach("base", NS(tick=n, session="run", world={}), p)
        assert not p.get("principles")

    frame(1, {"clock": {"id42": 10}})
    frame(2, {})
    frame(3, {"clock": {"id2": 4}})
    assert not reviews.prompt()
    frame(4, {"clock": {"id42": 6}})
    assert "cover the clock" in reviews.prompt()
    assert "cool the milk" not in reviews.prompt()
    review = {
        "principleReviews": [
            {"key": "brief.day.one.clock", "frames": [1, 4], "verdict": "retire", "reason": "clock broke"}
        ]
    }
    assert reviews.finish({}, review, "evt") == []
    result = {"sessionId": "run", "source": "native-game-loop", "frame": 5, "outcome": "defeat"}
    assert reviews.finish(result, review, "evt")[0]["applied"]
    assert study.import_pack(db, pack()) == 0
    assert "cover the clock" not in study.prepare(db, "station", A).opening("base")
    assert "cover the clock" in s.opening("base")
    assert not reviews.finish(result, review, "evt")[0]["applied"]


def test_reading_is_pinned_to_attempt(db, tmp_path):
    study.import_pack(db, pack())
    s = study.prepare(db, "station", A)
    study.pin(tmp_path, "session", s, False)
    study.pin(tmp_path, "session", s, True)
    with pytest.raises(ValueError):
        study.pin(tmp_path, "session", study.prepare(db, "station", B), True)
    with pytest.raises(ValueError):
        study.pin(tmp_path, "other", s, True)
    with pytest.raises(ValueError):
        study.pin(tmp_path, "session", None, True)
    s2 = study.prepare(db, "station", B)
    assert s2.stage == "two"
    assert "milk" in s2.opening("front")


def test_skirmish_never_requires_any_campaign_notes():
    with pytest.raises(SystemExit):
        options(
            [
                "--skill",
                "s",
                "--persona",
                "p",
                "--output",
                "d",
                "--channel",
                "c",
                "--require-study",
                "--mode",
                "skirmish",
            ]
        )


def test_shared_book_schema_and_chapter_collisions(db, tmp_path):
    path = tmp_path / "unrelated.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE old(text)")
    with pytest.raises(ValueError, match="initialized"):
        study.import_pack(path, pack())
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [("old",)]
    study.import_pack(db, pack())
    new = pack()
    new["edition"] = "other"
    with pytest.raises(ValueError, match="Multiple active"):
        study.import_pack(db, new)
    mixed = pack()
    mixed["stages"][0].update(match=study.anchor(A + " again"), cards=[tip("new", ["front"], "intruder")])
    with pytest.raises(ValueError, match="scope"):
        study.import_pack(db, mixed)
    assert study.prepare(db, "station", A + " again") is None
    assert len(study.prepare(db, "station", A).rows) == 3


def test_no_reactivation_when_a_new_edition_succeeds_a_retired_one(db):
    p = pack()
    p["stages"] = p["stages"][1:]
    study.import_pack(db, p)
    key = "brief.day.two.milk"
    book = study.prepare(db, "station", B)
    engine = Principles(
        db, "station", "trial", (), lambda *_: (None, {}), study=book, observe=lambda _, pkt: pkt
    )
    for tick in (1, 2):
        engine.attach("front", NS(session="trial", tick=tick, world={}), {"can": {"100": tick}})
    engine.prompt()
    result = {"sessionId": "trial", "source": "native-game-loop", "outcome": "victory", "frame": 5}
    decision = {"key": key, "reason": "different goal", "frames": [1, 2], "verdict": "retire"}
    assert engine.finish(result, {"principleReviews": [decision]}, "trial")[0]["applied"]
    assert study.prepare(db, "station", B) is None
    p["edition"] = "next"
    assert study.import_pack(db, p) == 2
    assert list(study.prepare(db, "station", B).active) == ["brief.next.two.milk"]


def test_evidence_is_local_to_the_subject_and_observer(db):
    study.import_pack(db, pack())
    s = study.prepare(db, "station", A)
    e = Principles(db, "station", "trial", (), lambda *_: (set(), {}), study=s, observe=study_observations)

    def see(role, n, uid, hp):
        e.attach(
            role,
            NS(session="trial", tick=n, world={}),
            {
                "now": {
                    "mine": [[uid, "clock", 4, 5, hp, 2, 1]],
                    "inViewOthers": [[uid, "clock", 2, "unknown", 8, 8]],
                }
            },
        )

    see("strategy", 1, "id1", 100)
    see("base", 2, "id1", 98)
    see("base", 3, "id2", 55)
    see("front", 4, "id2", 43)
    assert e.review_data() == {}
    see("base", 5, "id2", 40)
    key = "brief.day.one.clock"
    rows = e.review_data()
    assert [o["frame"] for o in rows[key]["observations"]] == [3, 5]
    assert "service" in str(rows)
    assert "id1" not in str(rows)
    e.note_reading("front", s.lookup({"query": "cover the clock"}))
    see("front", 7, "id2", 38)
    assert e.review_data()[key] == rows[key]
    see("front", 8, "id2", 30)
    assert [o["frame"] for o in e.review_data()[key]["observations"]] == [7, 8]
    assert "service" not in str(e.review_data()[key])


def test_preflight_refuses_deleted_or_extra_snapshot_and_permission_change(tmp_path):
    from ra2_campaign import bind_roles

    home = tmp_path / "profile"
    folder = home / "feiyu-runtime"
    folder.mkdir(parents=True)
    db = folder / "character.sqlite3"
    GameExperience(db)
    v = pack()
    v["game"] = "红警2"
    study.import_pack(db, v)
    root = tmp_path / "session"
    args = NS(brief=A, require_study=True, viewer_home=home, mode="campaign", output=root, crew=True)
    s = preflight_study(args)
    assert not root.exists()
    args.brief = A + "!"
    with pytest.raises(ValueError):
        preflight_study(args)
    assert not root.exists()
    args.brief = A
    root.mkdir()
    digest = s.binding(False)
    binding = {"session": "active"}
    bind_roles(root, None, "p", None, False, reading=digest)
    study.pin(root, "active", s, False)
    args.require_study = False
    assert preflight_study(args, binding).audit() == s.audit()
    args.local_experience = True
    with pytest.raises(ValueError):
        preflight_study(args, binding)
    args.local_experience = False
    (root / "本地机制回执.json").write_text(json.dumps({"study": digest}), "utf8")
    saved = (root / "game-roles.json").read_bytes()
    (root / "game-roles.json").write_text("{}", "utf8")
    with pytest.raises(ValueError):
        preflight_study(args, binding)
    (root / "本地机制回执.json").write_text("{}", "utf8")
    with pytest.raises(ValueError):
        preflight_study(args, binding)
    (root / study.PIN).unlink()
    assert preflight_study(args, binding) is None
    (root / "game-roles.json").write_bytes(saved)
    (root / "本地机制回执.json").write_text(json.dumps({"study": digest}), "utf8")
    with pytest.raises(ValueError):
        preflight_study(args, binding)


def test_role_delivery_and_tool_using_real_campaign_partition(db, tmp_path):
    import ra2_crew
    from game_crew import assemble
    from game_realtime import Runtime
    from game_session_log import SessionLog
    from test_realtime_delivery import Table, frame

    p = pack()
    p["common"] += [
        tip("generic" + str(n), ["front"], "common item " + str(n), priority=100) for n in range(7)
    ]
    p["stages"][0]["use"] += ["generic" + str(n) for n in range(7)]
    study.import_pack(db, p)
    study_guide = study.prepare(db, "station", A)
    assert len(study_guide.selected("front")) <= 6
    assert "far gate" in study_guide.selected("front")[0]
    adapter = Table()
    adapter.study = study_guide
    adapter.query = CampaignTools.query.__get__(adapter)
    log = SessionLog(tmp_path, lambda s: s)
    runtime = Runtime(adapter, log)
    try:
        runtime.publish(frame())
        roles = ra2_crew.roles(set(), False)
        members = {n: NS(thread=n) for n in roles.members}
        team = assemble(runtime, roles, members, adapter, tmp_path, "P", log)
        assert "cover the clock" in team.loops["base"].intro
        assert "far gate" in team.loops["intel"].intro
        assert "replacement parts" not in team.loops["front"].intro
        assert "战前资料" not in team.loops["speaker"].intro
        assert not study_guide.opening("speaker")
        assert "far gate" not in team.loops["speaker"].intro
        assert "far gate" not in team.loops["base"].intro
        assert "far gate" in team.loops["front"].intro
        player = team.loops["front"]
        player.step = 1
        player.act(
            {"steps": [{"method": "recall", "params": {"topic": "study", "query": "replacement"}}]},
            runtime.latest,
            0,
        )
        assert player.extras[-1]["answer"]["items"][0]["claim"] == "replacement parts"
        assert not runtime.by_id
    finally:
        runtime.close()
        log.close()


def test_bad_review_does_not_block_optional_unrelated_session(tmp_path):
    home = tmp_path / "profile"
    db = home / "feiyu-runtime" / "character.sqlite3"
    db.parent.mkdir(parents=True)
    book = GameExperience(db)
    data = pack()
    data["game"] = "红警2"
    study.import_pack(db, data)
    key = "brief.day.one.clock"
    item = study.prepare(db, "红警2", A).active[key]
    assert book.record("红警2", item["id"], "bad", "keep", {**item["card"], "lastReview": "old"})
    args = NS(brief=B, viewer_home=home, mode="campaign", output=tmp_path / "new")
    assert preflight_study(args) is None
    args.require_study = True
    with pytest.raises(ValueError, match="review chain"):
        preflight_study(args)
    assert not args.output.exists()

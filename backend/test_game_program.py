"""Presentation tests are deliberately independent of the game controller."""
from types import SimpleNamespace

import pytest

from game_framing import Scene, Subject, operational_views, speech_subjects
from game_program import Switcher, View, align_cut, bridge_frames, plan
from game_program_video import source_timeline
from game_timeline import CutTimeline
from ra2_program import camera_sends
import ra2_framing


def visit(t, x, how, previous=None, session="a"):
    return View(t, (x, 0), (100, 80), str(t), how, t-.1 if previous is None else previous, session)


def test_short_verified_return_only():
    switcher = Switcher()
    assert switcher.observe(visit(1, 0, "manual")) is None
    assert switcher.observe(visit(1.1, 125, "locator")) is None
    result = switcher.observe(visit(1.54, 8, "follow"))
    assert result["start"] == 1.1 and result["stop"] == 1.54
    for other in (visit(1.6, 125, "unknown"), visit(1.6, 125, "manual"), visit(1.6, 125, "automatic"),
                  visit(1.6, 125, "follow"), visit(1.6, 125, "locator", previous=.8)):
        sw = Switcher()
        sw.observe(visit(1, 0, "unknown"))
        sw.observe(other)
        assert not sw.observe(visit(2, 0, "manual"))
    for back in (visit(1.9, 1, "unknown"), visit(1.9, 205, "manual"), visit(1.9, 0, "follow", session="b"),
                 visit(4, 0, "follow"), visit(1.9, 0, "follow", previous=1.2)):
        sw = Switcher()
        sw.observe(visit(1, 0, "unknown"))
        sw.observe(visit(1.2, 122, "locator"))
        assert not sw.observe(back)


def samples():
    for i, (t, x, field) in enumerate(((0., 0, ()), (.2, 220, ()), (.4, 220, ("v",)), (.6, 0, ()))):
        yield {"at": t, "frame": i}, dict(sessionId="a", frame=i, x=x, field=field)


def sample_plan(line, **opts):
    adapter = SimpleNamespace(
        scene=lambda w: Scene((w["x"], 0), (100, 80), (Subject("v", 220, 10, 1),), ()),
        visible_points=lambda w, ids: {uid: (220, 10) for uid in ids if uid in w["field"]},
        mentions=lambda text, w: w["field"] if "target" in text else [],
    )
    moves = [dict(at=.18, key="1.1", frame=1, purpose="locator", session="a"),
             dict(at=.58, key="1.3", frame=3, purpose="manual", session="a")]
    return plan(samples(), opts.get("moves", moves), line, adapter)


@pytest.mark.parametrize("status", ["played", "interrupted"])
def test_protect_important_view_even_when_speech_starts_after_camera_arrives(status):
    line = dict(status=status, audio=True, at=.56, session="a", frame=0, step=1,
                started=.26, text="target", scope="scene")
    report = sample_plan([line])
    assert not report["bridges"] and report["speech"][0]["mentionedAt"] == [.4]
    by_id = sample_plan([dict(line, text="", focusIds=["v"])])
    assert not by_id["bridges"] and by_id["speech"][0]["visible"] == 1
    for override in (dict(audio=False), dict(scope="reflection"), dict(status="held"),
                     dict(focusIds=[]), dict(closing=True, scope="reflection"), dict(session="other"),
                     dict(started=.47, at=.63, text="other")):
        assert len(sample_plan([{**line, **override}])["bridges"]) == 1


def test_unconfirmed_or_ambiguous_motion_has_no_edit_and_mixed_sessions_fail():
    move = dict(at=.18, key="1.1", frame=1, purpose="locator", session="a")
    back = dict(at=.58, key="1.3", frame=3, purpose="manual", session="a")
    for group in ([back], [move], [move, dict(move, key="3.7"), back],
                  [dict(move, confirmedCenter=(150, 82)), back], [dict(move, frame=3), back]):
        assert not sample_plan([], moves=group)["bridges"]
    mixed = list(samples())
    mixed[-1][1]["sessionId"] = "b"
    with pytest.raises(ValueError, match="discontinuous"):
        plan(mixed, [], [], SimpleNamespace(scene=lambda _w: None))


def test_native_locate_receipt_is_independent_of_gameplay_success():
    camera = dict(state="submitted", id="p", action="camera")
    ack = dict(settled=[camera], status="confirmed", viewport=dict(x=10, y=3, width=100, height=80))
    start = dict(key="4.1", status="queued", request=dict(method="act", locate=True))
    native = [dict(phase="send", at=10, params=dict(action="camera", commandId="p", sessionId="a", observedFrame=8))]

    def purpose(receipt, queued=start):
        trace = [queued, dict(key="4.1", status="closed", receipt=receipt)]
        return next(camera_sends(trace, native))

    assert purpose(dict(status="submitted", settled=[]))["purpose"] == "unknown"
    assert purpose(dict(status="submitted", focus=dict(ack, status="rejected")))["purpose"] == "unknown"
    got = purpose(dict(status="rejected", focus=ack))
    assert got["purpose"] == "locator" and got["confirmedCenter"] == (60, 43)
    assert purpose(ack, dict(start, respondTo="user"))["purpose"] == "manual"


def test_a_manual_reaffirmation_without_a_settled_center_prevents_removing_that_view():
    rows = list(samples())
    rows.insert(3, ({"at": .57, "frame": 2}, rows[2][1]))
    rows[-1][0]["at"] = .77
    moves = [dict(at=.18, key="1.1", frame=1, purpose="locator", session="a"),
             dict(at=.25, key="2.1", frame=1, purpose="manual", session="a"),
             dict(at=.75, key="3.1", frame=3, purpose="manual", session="a")]
    proj = SimpleNamespace(scene=lambda w: Scene((w["x"], 0), (100, 80), (), ()))
    assert plan(rows, [moves[0], moves[2]], [], proj)["bridges"]
    assert not plan(rows, moves, [], proj)["bridges"]


def test_only_a_verified_child_operation_makes_a_look_a_precondition():
    lookup = dict(method="look", params=dict(settle=True))
    command = dict(after="previous", method="act", params={"action": "move"})
    for other in [dict(command, method="consult"), dict(command, method="camera-follow"),
                  dict(command, method="unknown"), dict(command, when={"event": "damage"}),
                  dict(command, after="1.3")]:
        assert not operational_views([lookup, other], 2, writes=ra2_framing.LOCATED_WRITES)
    assert operational_views([lookup, {"method": "screen"}, command], 2,
                             writes=ra2_framing.LOCATED_WRITES) == {1}


def test_visibility_and_explicit_opt_out():
    data = dict(scope="scene", text="一辆犀牛", whileVisible=["a"])
    origin = dict(perspective="viewport", viewport=dict(x=0, y=0, width=66, height=40),
                  entities=[dict(id="a", type="HTNK", relation="self", cell=dict(x=1, y=1))],
                  owned=[dict(id="a", cell=dict(x=1, y=1))])
    assert speech_subjects(ra2_framing, data, origin) == (("a",), "whileVisible")
    assert not speech_subjects(ra2_framing, dict(data, focusIds=[]), origin)[0]
    assert not speech_subjects(ra2_framing, dict(data, focusIds=["not-known"]), origin)[0]
    assert not speech_subjects(ra2_framing, data, dict(origin, perspective="other"))[0]
    assert speech_subjects(ra2_framing, dict(data, whileVisible=[], eventIds=["a"]), origin)[1] == "eventIds"
    assert speech_subjects(ra2_framing, dict(data, whileVisible=[]), origin, {"a"})[1] == "action"
    assert speech_subjects(ra2_framing, dict(data, whileVisible=[]), origin)[1] == "on-screen"
    origin["entities"].append(dict(origin["entities"][0], id="b"))
    assert not speech_subjects(ra2_framing, dict(data, whileVisible=[]), origin)[0]


def test_video_clock_guard_and_removed_menu():
    clock = dict(fps=30, frames=7200, epoch=1000, factor=1, skipMenu=[12, 32], sections=[[0, 100, 1]])
    timeline = source_timeline(clock, {"startEpoch": 1000})
    assert timeline.locate(24) is None and timeline.locate(38) == 18
    assert timeline.frames == 7200
    for bad in (dict(factor=2), dict(sections=[[0, 1, 4]]), dict(skipMenu=[8, 5]), dict(epoch=999)):
        with pytest.raises(ValueError):
            source_timeline({**clock, **bad}, {"startEpoch": 1000})


def test_both_raster_edges_required_and_strong_other_cuts_bound_mapping():
    cut = dict(key="3.1", start=2.4, stop=2.8, enter=[2.3, 2.4], leave=[2.7, 2.8])
    prog = dict(version=1, clock="epoch-seconds", bridges=[cut], boundaries=[1.9, 3.4])
    timeline = CutTimeline(30, ((0, 21), (51, 195)))
    # 30 source frames were removed before the excursion.
    def raster(key, a, b):
        return {n: (20 if n in (42, 54) else 1) for n in range(a, b)}

    edits = timeline.program_frames(prog, 0, raster)
    assert len(edits) == 1
    edit = edits[0]
    assert edit["left"] >= 27 and edit["right"] <= 72
    assert (edit["start"], edit["stop"]) == (42, 54)
    assert not set(range(42, 54)).intersection(edit["src"])
    assert edit["src"] == sorted(edit["src"])
    assert edit["right"] - edit["left"] == len(edit["src"])
    assert not timeline.program_frames(prog, 0, lambda *_: {42: 20, 54: 20})
    assert not CutTimeline(30, ((0, 78), (83, 120))).program_frames(prog, 0, raster)
    for peaks in ((72,), (72, 80, 84), (72, 84, 86)):
        scores = {n: (36 if n in peaks else 1) for n in range(30, 125)}
        assert align_cut(cut, lambda t: round(t*30), scores, 30) is None


def test_no_freeze_no_crossing_another_shot_no_synthetic_gameplay():
    from collections import Counter
    for fps in (24, 30, 60):
        for gap in range(1, round(.8*fps)+1):
            mp = bridge_frames(100, 100+gap, fps, upper=200)
            assert mp and list(mp.values()) == sorted(mp.values())
            assert mp[min(mp)] == min(mp) and mp[max(mp)] == max(mp)
            assert not set(mp.values()) & set(range(100, 100+gap))
            assert max(Counter(mp.values()).values()) <= 2
    assert not bridge_frames(100, 117, 30, lower=97, upper=120)
    assert not bridge_frames(100, 135, 30, upper=200)

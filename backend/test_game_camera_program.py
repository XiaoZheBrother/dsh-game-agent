"""One gameplay camera, two intentions. No game, synthesis or network."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from game_framing import Framing, Scene, Subject
from test_game_framing import setup


def pan(x, y):
    return {"method": "look", "params": {"cell": {"x": x, "y": y}, "settle": True}}


def order():
    return {"method": "act", "params": {"action": "move", "unit": "mine",
                                        "cell": {"x": 42, "y": 49}}, "after": "previous"}


def test_operational_look_is_a_real_prerequisite_but_does_not_release_actor_tracking():
    rt, camera, loop, tick = setup()
    camera.change(["mine"])
    jobs, _, _ = loop.issue({"steps": [pan(38, 42), order()]}, rt.latest)
    assert camera.ids == ["mine"]
    assert [j.request["method"] for j in jobs] == ["look", "act"]
    assert jobs[1].request["after"] == jobs[0].key
    rt.driver.response = "rejected"
    assert rt.execute_one()
    rt.execute_one()
    assert jobs[1].receipt["status"] == "not-sent" and len(rt.driver.sent) == 1
    assert camera.ids == ["mine"]


def test_manual_pan_and_trailing_actor_shot_still_take_over():
    rt, camera, loop, tick = setup()
    camera.change(["mine"])
    jobs, _, _ = loop.issue({"steps": [pan(38, 42), order(), pan(60, 40)]}, rt.latest)
    assert not camera.ids and camera.hold >= 7.39
    while rt.execute_one():
        pass
    assert [x[0] for x in rt.driver.sent] == [j.request for j in jobs]


def test_spoken_remote_subject_over_unrelated_damage_no_midpoint_between_fronts():
    def s(hp):
        return Scene((0., 0.), (100., 80.), (Subject("p", 240, 10, 3), Subject("q", -210, 0, hp)), ())
    f = Framing()
    f.choose(s(9), 0)
    f.choose(s(7), .2, ["p", "q"])
    shot = f.choose(s(6), .65, ["p", "q"])
    assert shot.reason == "commentary" and shot.center == (240, 10)


def test_follow_tracking_yields_to_orders_even_between_camera_preflight_and_submit():
    rt, camera, loop, tick = setup()
    camera.change(["mine"])
    camera.track()
    track = rt.pending[0]
    assert track.key.startswith("view/")
    move = order()
    del move["after"]
    rt.enqueue("4.1", move, rt.latest)
    assert rt.execute_one()
    assert rt.driver.sent[0][0] == move
    rt.execute_one()
    assert track.receipt["status"] == "not-sent"
    # The aborted camera must not be remembered as a submitted shot.
    tick(1.8)
    camera.track()
    assert rt.pending and rt.pending[0].key != track.key


def test_first_screen_after_a_temporary_pan_recovers_stationary_follow_subject():
    rt, camera, loop, tick = setup()
    camera.change(["mine"])
    camera.track()
    rt.execute_one()
    tick(2.2)
    camera.track()
    assert not rt.pending  # a clamped view is not a reason to keep requesting it
    tick(3.2)
    rt.latest.world["viewport"]["x"] += 1100
    camera.track()
    assert len(rt.pending) == 1 and rt.pending[0].key.startswith("view/")


def test_speech_at_real_playback_not_decision_and_late_end_cannot_clear_new_subject():
    from game_narration import Narration, Take
    rt, camera, loop, tick = setup()
    loop.defer = Mock()
    voice = loop.voice = Mock()
    loop.speak({"say": "看这个。", "focusIds": ["mine"]}, rt.latest)
    data, sample, jobs = voice.offer.call_args.args
    assert data["whileVisible"] == [] and data["focusIds"] == ["mine"] and not camera.cue
    player = Narration.__new__(Narration)
    player.rt, player.run, player.tools = rt, "generation", SimpleNamespace()
    player._log = Mock()
    player.pending = {}
    from threading import Event
    player._receive("add", (data, sample, jobs, Event()))
    take = player.pending[1]
    take.audio = True
    assert not take.subjects
    tick(9.5)
    player._camera(take, "starting")
    assert not camera.cue
    player._camera(take, "playing")
    first = camera.cue
    assert first.ids == ("mine",) and first.start == 9.5
    newer = Take(dict(data, step=2), (), set(), sample=sample, audio=True)
    player._camera(newer, "playing")
    player._camera(take, "played")
    assert camera.cue.step == 2
    player._camera(newer, "interrupted")
    assert not camera.cue


def test_native_preflight_yields_to_new_conditional_order_without_another_sample():
    rt, camera, loop, tick = setup()
    active = rt.pending[0]
    rt.driver.writer.withdraw_current = Mock()

    def write(req, origin, latest, left):
        attack = {"method": "act", "params": {"action": "attack", "unit": "mine", "target": "them"},
                  "react": True, "when": {"visible": ["them"]}}
        rt.enqueue("4.1", attack, latest)
        assert left() == 0
        return {"status": "not-sent", "reason": "request withdrawn"}

    rt.driver.execute_until = write
    rt.execute_one()
    rt.driver.writer.withdraw_current.assert_called_once_with()
    assert active.receipt["status"] == "not-sent"
    assert "yielded" in active.receipt["reason"]
    assert [j.key for j in rt.pending] == ["4.1"]


@pytest.mark.parametrize("reaction, predecessor", [(True, False), (False, False), (True, True), (False, True)])
def test_armed_reaction_wins_during_pan_even_if_native_pan_already_sent(reaction, predecessor):
    from game_realtime import Sample
    rt, camera, loop, tick = setup()
    camera.change(["mine"])
    request = {"method": "act", "params": {"action": "attack", "unit": "mine"},
               "when": {"visible": ["incoming"]}, "react": reaction}
    if predecessor:
        rt.enqueue("3.1", {"method": "act", "params": {"action": "move", "unit": "mine"}}, rt.latest)
        assert rt.execute_one()
        request["after"] = "3.1"
    future = rt.enqueue("4.1", request, rt.latest)
    camera.track()
    active = rt.pending[-1]
    rt.driver.writer.withdraw_current = Mock()

    def write(req, origin, latest, left):
        assert req["method"] == "look"
        world = dict(latest.world, entities=[{"id": "incoming", "relation": "enemy", "cell": {"x": 1, "y": 2}}])
        rt.publish(Sample(latest.session, latest.tick+1, world, clock=latest.clock+.1))
        assert left() == 0
        # The native writer may already have sent this command.
        return {"status": "submitted"}

    rt.driver.execute_until = write
    rt.execute_one()
    rt.driver.writer.withdraw_current.assert_called_once_with()
    assert active.receipt["status"] == "submitted" and future.ready_at is not None
    assert rt.select()[0] is future


def test_view_dependent_work_holds_the_camera_until_released():
    rt, camera, loop, tick = setup()
    camera.change(["mine"])
    rt.guard_for = lambda *_: lambda sample: None
    job = rt.enqueue("4.1", {"method": "act", "when": {"afterMs": 100}, "params": {"action": "board"}},
                     rt.latest)
    camera.track()
    assert list(rt.pending) == [job]
    rt.cancel([job.key])
    camera.track()
    assert rt.pending[0].key.startswith("view/")


def test_follow_reacquires_after_leave_and_return_between_director_ticks():
    from game_realtime import Sample
    rt, camera, loop, tick = setup()
    camera.change(["mine"])
    rt.latest.world["viewport"]["x"] = 672
    camera.track()
    assert rt.execute_one()
    origin = rt.latest
    for offset, x in enumerate((-700, 672), 1):
        view = dict(origin.world, viewport=dict(origin.world["viewport"], x=x))
        rt.publish(Sample("a", origin.tick+offset, view, clock=origin.clock+.1*offset))
    camera.track()
    assert len(rt.pending) == 1 and rt.pending[0].key.startswith("view/")


def test_manual_tail_with_follow_gets_six_seconds_from_successful_receipt():
    rt, camera, loop, tick = setup()
    first = order()
    del first["after"]
    tail = dict(pan(44, 30), after="previous")
    loop.issue({"steps": [first, tail], "follow": ["mine"]}, rt.latest)
    assert rt.execute_one()
    tick(6)
    assert rt.execute_one()
    assert camera.track_after == 12
    tick(11)
    camera.track()
    assert not rt.pending
    tick(12.1)
    camera.track()
    assert rt.pending[0].key.startswith("view/")


def test_projection_never_holds_the_command_lock():
    import threading
    rt, camera, loop, tick = setup()
    camera.change(["mine"])
    entered, release = threading.Event(), threading.Event()

    def blocked(*_):
        entered.set()
        release.wait(timeout=2)
        return {"x": 1, "y": 1}

    camera.focus = blocked
    worker = threading.Thread(target=camera.track, daemon=True)
    worker.start()
    try:
        assert entered.wait(1)
        assert rt.cv.acquire(timeout=.25)
        try:
            cmd = rt.enqueue("2.1", {"method": "act", "params": {"action": "move"}}, rt.latest)
            assert rt.execute_one() and cmd.receipt["status"] == "submitted"
            camera.change([])
        finally:
            rt.cv.release()
    finally:
        release.set()
        worker.join(timeout=2)
    assert not worker.is_alive() and not rt.pending


def test_dormant_chain_does_not_pin_camera_and_trigger_reclaims_writer():
    rt, camera, loop, tick = setup()
    camera.change(["mine"])
    wait = dict(pan(42, 49), when={"visible": ["incoming"]}, react=True)
    jobs, _, _ = loop.issue({"steps": [wait, order()]}, rt.latest)
    assert not rt.execute_one()
    camera.track()
    assert rt.pending[-1].key.startswith("view/")
    assert rt.execute_one() and rt.driver.sent[-1][0]["method"] == "look"
    assert not any(j.finished.is_set() for j in jobs)
    rt.latest.world["entities"].append({"id": "incoming", "cell": {"x": 42, "y": 49}})
    assert rt.execute_one() and jobs[0].receipt["status"] == "submitted"
    assert rt.camera_reserved()
    assert rt.execute_one() and jobs[1].receipt["status"] == "submitted"


def test_each_successful_conditional_shot_renews_its_own_hold():
    rt, camera, loop, tick = setup()
    camera.change(["mine"])
    loop.issue({"steps": [dict(pan(52, 49), when={"afterMs": n}) for n in (1000, 10000)]}, rt.latest)
    tick(3)
    assert rt.execute_one() and camera.hold == 9
    tick(12)
    assert rt.execute_one() and camera.hold == 18


def test_projection_loses_race_to_manual_renewal():
    import ra2_framing
    rt, camera, loop, tick = setup()
    rt.cancel([rt.pending[0].key])
    camera.projection = SimpleNamespace(scene=ra2_framing.scene,
                                        anchor=lambda p: camera.keep_manual() or ra2_framing.anchor(p))
    tick(2)
    assert camera.hold == 8 and not rt.pending


def test_native_pan_cancel_marker_on_speech_end_never_cancels_actor_tracking():
    rt, camera, loop, tick = setup()
    data = dict(session="a", step=42, scope="scene", focusIds=["mine"])
    camera.heard(data, rt.latest, (), "playing")
    # The previous auto pan no longer owns the shot.
    assert not rt.execute_one()
    tick(2)
    if not rt.pending:
        tick(2.6)
    assert rt.pending[0].key.startswith("view/auto/")
    spoken = rt.pending[0]
    rt.driver.writer.withdraw_current = Mock()

    def preflight(req, origin, latest, left):
        camera.heard(data, latest, (), "interrupted")
        assert left() == 0
        return {"status": "not-sent"}
    rt.driver.execute_until = preflight
    assert rt.execute_one()
    assert spoken.receipt["status"] == "not-sent"
    rt.driver.writer.withdraw_current.assert_called_once_with()
    camera.change(["mine"])
    camera.track()
    follow = rt.pending[0]

    def follow_preflight(req, origin, latest, left):
        camera.heard(data, latest, (), "playing")
        camera.heard(data, latest, (), "played")
        assert left() > 0
        return {"status": "submitted"}
    rt.driver.execute_until = follow_preflight
    assert rt.execute_one()
    assert follow.receipt["status"] == "submitted"
    rt.driver.writer.withdraw_current.assert_called_once_with()

"""Offline camera tests. They never open a game or contact a model."""

from types import SimpleNamespace

import ra2_framing
from game_framing import Framing, Scene, Subject
from game_loop import Loop
from game_realtime import Runtime, Sample
from game_senses import Follow
from ra2_campaign import CampaignTools
from test_game_pace import Driver


def world():
    return {
        "viewport": {"width": 856, "height": 736, "x": -428, "y": 1100},
        "owned": [{"id": "mine", "cell": {"x": 40, "y": 50}, "health": 100}],
        "entities": [{"id": "them", "cell": {"x": 38, "y": 50}, "relation": "enemy"}],
        "perspective": "viewport",
        "player": 0,
        "sessionId": "a",
    }


def setup():
    driver = Driver()
    driver.writer = SimpleNamespace(withdraw_current=lambda: None)
    rt = Runtime(driver, lambda *a: None, clock=lambda: rt.latest.clock)
    focus = Follow(rt, driver.focus, projection=ra2_framing)
    tools = CampaignTools(driver, SimpleNamespace(record=lambda *a: None), False, None)
    loop = Loop(rt, SimpleNamespace(thread="t"), None, "", tools, rt.log, camera=focus)
    loop.step = 1

    def tick(t):
        rt.latest = Sample("a", int(t * 100), world(), clock=t)
        focus.direct()

    tick(1)
    assert not rt.pending
    tick(1.4)
    assert len(rt.pending) == 1
    return rt, focus, loop, tick


def test_one_camera_receipt_no_new_actor_wake_or_combat_order():
    rt, _focus, loop, tick = setup()
    assert not loop.pending()
    assert rt.execute_one()
    assert rt.driver.sent[0][0]["method"] == "look"
    assert not rt.events
    tick(1.9)
    assert not rt.pending
    # Identical clamped viewport after the minimum dwell.
    tick(7.0)
    assert not rt.pending


def test_actor_can_take_control_by_native_camera_or_look():
    for req in [
        {"method": "look", "params": {"cell": {"x": 50, "y": 50}}},
        {"method": "act", "params": {"action": "camera", "cell": {"x": 50, "y": 50}}},
    ]:
        rt, _focus, loop, tick = setup()
        old = rt.pending[0]
        loop.issue({"steps": [req]}, rt.latest)
        assert old.receipt["status"] == "not-sent"
        assert rt.execute_one()
        tick(6.4)
        assert not rt.pending
        tick(8)
        tick(8.4)
        assert rt.pending[0].key.startswith("view/auto/")


def test_follow_until_released_and_cannot_win_stale_calculation():
    rt, focus, loop, tick = setup()
    loop.issue({"follow": ["mine"]}, rt.latest)
    tick(22)
    assert not rt.pending and focus.ids == ["mine"]
    loop.issue({"follow": []}, rt.latest)
    tick(30)
    focus.projection = SimpleNamespace(
        scene=ra2_framing.scene, anchor=lambda p: focus.change(["mine"]) or ra2_framing.anchor(p)
    )
    tick(31)
    assert not rt.pending


def test_battle_ahead_of_camera_and_expired_shot_discarded():
    rt, _focus, _loop, _tick = setup()
    old = rt.pending[0]
    shot = {"method": "act", "params": {"action": "move", "unit": "mine", "cell": {"x": 41, "y": 42}}}
    rt.enqueue("2.1", shot, rt.latest)
    assert rt.execute_one()
    assert rt.driver.sent == [(shot, 140)]
    rt.execute_one()
    assert old.receipt["status"] == "not-sent"
    assert "yielded" in old.receipt["reason"]
    assert len(rt.driver.sent) == 1


def test_expired_pan_never_replays_and_view_change_invalidates_old_anchor():
    for expired in (False, True):
        rt, _focus, _loop, tick = setup()
        job = rt.pending[0]
        if expired:
            tick(1.8)
        else:
            tick(1.5)
            rt.latest.world["viewport"]["x"] += 360
        rt.execute_one()
        assert job.receipt["status"] == "not-sent"
        assert not rt.driver.sent


def test_battle_arriving_before_native_camera_commit_takes_priority():
    rt, _focus, _loop, _tick = setup()
    job = rt.pending[0]

    def preflight(req, origin, latest, left):
        rt.enqueue(
            "3.1", {"method": "act", "params": {"action": "attack", "target": "them", "unit": "mine"}}, latest
        )
        assert left() == 0
        return {"status": "not-sent"}

    rt.driver.execute_until = preflight
    rt.execute_one()
    assert job.receipt["status"] == "not-sent" and rt.pending[0].key == "3.1"


def test_actor_visibility_and_offscreen_speech_do_not_leak():
    v = world()
    assert ra2_framing.scene(dict(v, perspective="other")) is None
    assert ra2_framing.scene(dict(v, targetingPower="target")) is None
    v["entities"][0]["relation"] = "neutral"
    scene = ra2_framing.scene(v)
    assert not scene.opposing
    f = Framing()
    for t in [0, 1]:
        assert f.choose(scene, t, ["them"]) is None
    assert f.choose(scene, 2, ["mine"]) is None
    assert f.choose(scene, 3, ["mine"]).reason == "commentary"


def test_same_subject_dwell_and_double_front_stay_still():
    f = Framing()
    for t in range(12):
        a, b = Subject("a", 8, 50), Subject("b", 92, 50)
        scene = Scene(
            (50, 50), (100, 100), (Subject("A", 10, 50), Subject("B", 90, 50)), (a, b) if t % 2 else (b, a)
        )
        assert f.choose(scene, t) is None


def test_generic_other_world_coordinates_and_health():
    f = Framing()
    for t, hp in enumerate((10, 9, 8)):
        shot = f.choose(Scene((0, 0), (10, 20), (Subject("tower", 6, 8, hp),), ()), t)
    assert shot.reason == "damage" and shot.center == (6, 8)


def test_projection_and_inversion_use_playfield_not_sidebar():
    assert ra2_framing.anchor((180, 2175)) == {"x": 78, "y": 72}
    v = world()
    v["entities"] = {r["id"]: r for r in v["entities"]}
    assert ra2_framing.scene(v).opposing[0].uid == "them"


def _native_scene(rt, latest):
    from unittest.mock import Mock
    from ra2_realtime import Ra2

    driver = rt.driver
    driver.check = Mock()
    driver.check.read.return_value = latest
    driver.writer = Mock()
    driver.writer.call.return_value = {"status": "submitted"}
    driver.execute_until = Ra2.execute_until.__get__(driver)
    return driver


def test_camera_yields_to_last_native_view_even_before_next_sample():
    for change in ({"viewport": dict(world()["viewport"], x=333)}, {"targetingPower": "select"}, {"terminal": True}):
        rt, _focus, _loop, _tick = setup()
        job = rt.pending[0]
        driver = _native_scene(rt, dict(world(), frame=141, **change))
        assert rt.execute_one()
        driver.writer.call.assert_not_called()
        assert job.receipt["status"] == "not-sent" and job.receipt["checkedFrame"] == 141


def test_camera_yields_to_interactive_mode_and_end_in_sampler():
    for change in ({"targetingPower": "select"}, {"terminal": True}):
        rt, _focus, _loop, _tick = setup()
        job = rt.pending[0]
        rt.latest = Sample("a", 141, dict(world(), **change), clock=1.41)
        rt.execute_one()
        assert not rt.driver.sent
        assert job.receipt["status"] == "not-sent"


def test_camera_native_preflight_keeps_valid_pan_and_manual_commands():
    for manual in (False, True):
        rt, _focus, loop, _tick = setup()
        v = dict(world(), frame=141)
        if manual:
            v["viewport"]["x"] += 500
            loop.issue({"steps": [{"method": "look", "params": {"cell": {"x": 37, "y": 18}}}]}, rt.latest)
        driver = _native_scene(rt, v)
        assert rt.execute_one()
        driver.writer.call.assert_called_once()
        assert driver.writer.call.call_args.args[1] == "pan"

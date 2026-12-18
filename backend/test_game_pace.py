"""Exercise native evidence, not an invented traverse or strategic choice."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from game_loop import Loop, parse_choice
from game_realtime import Runtime, Sample
from game_senses import Follow
from ra2_campaign import CampaignTools
from ra2_crew import owner
from ra2_realtime import Ra2


def at(t, x, members=("1",), session="g", y=9, visible=True):
    units = [dict(id=u, cell=dict(x=x + i, y=y), type="T", owner=0) for i, u in enumerate(members)]
    return Sample(
        session,
        t,
        dict(
            player=0,
            sessionId=session,
            frame=t,
            owned=units,
            entities=units if visible else [],
            production=[],
            cash=20,
            viewport={},
        ),
        at=100 + t,
        clock=float(t),
    )


def route(**overrides):
    spec = dict(
        action="move", units=["1", "2"], cells=[dict(x=3, y=9), dict(x=10, y=9), dict(x=13, y=9)], radius=1
    )
    return dict(method="route", params={**spec, **overrides})


class Driver(Ra2):
    def __init__(self):
        self.sent = []
        self.response = "submitted"
        self.actions = {"move", "attack-move"}

    def stop_writing(self):
        pass

    def diff(self, old, new):
        return []

    def execute(self, req, origin, latest):
        self.sent.append((req, latest.tick))
        return dict(status=self.response, checkedFrame=latest.tick)

    def execute_until(self, req, origin, latest, left):
        return self.execute(req, origin, latest)


class PaceTests(unittest.TestCase):
    def setUp(self):
        self.driver = Driver()
        self.rows = []
        self.t = 0
        self.rt = Runtime(self.driver, lambda k, d: self.rows.append((k, d)), clock=lambda: self.t)
        self.step(0, 0)
        self.tools = CampaignTools(self.driver, SimpleNamespace(record=lambda *a: None), False, None)
        self.loop = Loop(self.rt, SimpleNamespace(thread="A"), None, "", self.tools, self.rt.log)
        self.loop.step = 1

    def step(self, t, x, ids=("1", "2"), **kw):
        self.t = t
        self.rt.publish(at(t, x, ids, **kw))

    def issue(self, s):
        return self.loop.issue(dict(steps=[s]), self.rt.latest)[0]

    def kinds(self):
        return [e["kind"] for e in self.rt.events]

    def test_arrival_is_a_later_fact_not_ack_or_camera(self):
        self.issue(dict(method="act", params=dict(action="move", unit="1", cell=dict(x=5, y=9))))
        self.rt.execute_one()
        self.step(0, 5)
        self.step(1, 3)
        self.assertNotIn("arrived", self.kinds())
        self.step(2, 5, visible=False)
        self.step(3, 5)
        self.assertEqual([e["key"] for e in self.rt.events if e["kind"] == "arrived"], ["1.1"])
        self.assertEqual(len(self.driver.sent), 1)

    def test_no_automatic_plan_or_arrival_when_rejected(self):
        self.driver.response = "rejected"
        self.issue(dict(method="act", params=dict(action="move", unit="1", cell=dict(x=5, y=9))))
        self.rt.execute_one()
        self.step(1, 5)
        self.assertNotIn("arrived", self.kinds())
        self.assertFalse(self.rt.execute_one())

    def test_explicit_route_has_receipts_and_no_extra_actor_turn(self):
        self.assertEqual(owner(route()), "front")
        jobs = self.issue(route())
        self.assertTrue(self.rt.execute_one())
        self.assertFalse(self.rt.execute_one())
        self.step(2, 1)
        self.assertFalse(self.rt.execute_one())
        self.step(3, 3)
        self.assertTrue(self.rt.execute_one())
        self.step(4, 7)
        self.assertFalse(self.rt.execute_one())
        self.step(5, 10)
        self.assertTrue(self.rt.execute_one())
        self.step(7, 13)
        self.assertFalse(self.rt.execute_one())
        self.assertEqual([t for _, t in self.driver.sent], [0, 3, 5])
        self.assertEqual([o["params"]["cell"]["x"] for o, t in self.driver.sent], [3, 10, 13])
        self.assertEqual([j.receipt["status"] for j in jobs], ["submitted"] * 3)
        self.assertEqual(self.kinds().count("arrived"), 3)
        self.assertEqual(self.loop.step, 1)

    def test_first_rejection_or_missing_member_prevents_continuation(self):
        jobs = self.issue(route())
        self.rt.execute_one()
        self.step(2, 3, ("1",))
        self.assertFalse(self.rt.execute_one())
        self.assertEqual(len(self.driver.sent), 1)
        self.assertTrue(all(j.receipt["status"] == "not-sent" for j in jobs[1:]))
        self.assertNotIn("arrived", self.kinds())

    def test_interrupt_only_as_requested_or_when_command_superseded(self):
        jobs = self.issue(route(stopOn=["contact"]))
        self.rt.execute_one()
        self.rt.emit("damage")
        self.step(1, 3)
        self.assertTrue(self.rt.execute_one())
        self.rt.emit("contact")
        self.step(2, 10)
        self.assertFalse(self.rt.execute_one())
        self.assertEqual(jobs[2].receipt["status"], "not-sent")

    def test_new_move_replaces_pending_leg_without_resurrecting_it(self):
        jobs = self.issue(route())
        self.rt.execute_one()
        self.loop.step = 2
        self.issue(dict(method="act", params=dict(action="move", unit="1", cell=dict(x=9, y=9))))
        self.assertTrue(self.rt.execute_one())
        self.step(3, 3)
        self.assertFalse(self.rt.execute_one())
        self.assertEqual(len(self.driver.sent), 2)
        self.assertEqual(jobs[1].receipt["status"], "not-sent")
        self.assertNotIn("arrived", self.kinds())

    def test_arrival_while_replacement_is_being_submitted_cannot_revive_old_route(self):
        jobs = self.issue(route())
        self.rt.execute_one()
        self.loop.step = 2
        self.issue(dict(method="act", params=dict(action="move", unit="1", cell=dict(x=9, y=9))))
        previous = self.driver.execute

        def switched(*args):
            self.step(3, 3)
            return previous(*args)

        self.driver.execute = switched
        self.assertTrue(self.rt.execute_one())
        self.assertFalse(self.rt.execute_one())
        self.assertEqual([r["params"]["cell"]["x"] for r, _ in self.driver.sent], [3, 9])
        self.assertTrue(all(j.receipt["status"] == "not-sent" for j in jobs[1:]))

    def test_viewer_interrupt_precedes_camera_plan_and_cancel_side_effects(self):
        focus = Follow(self.rt, lambda *_: None)
        self.loop.camera = focus
        self.loop.observed_cursor = 0
        self.assertTrue(self.rt.priority_input(dict(id="msg", text="hello")))
        with self.assertRaisesRegex(ValueError, "viewer command"):
            self.loop.issue(dict(steps=[route()], follow=["1"], milestone="old", plan="old"), self.rt.latest)
        self.assertFalse(focus.ids)
        self.assertIsNone(self.loop.milestone)
        self.assertFalse(self.rt.pending)
        self.loop.observed_cursor = len(self.rt.events)
        jobs, _, _ = self.loop.issue(dict(steps=[route()], respondTo="msg"), self.rt.latest)
        self.assertTrue(all(j.viewer["id"] == "msg" for j in jobs))
        self.rt.finish()
        self.assertFalse(self.rt.priority_input({"id": "other"}))

    def test_self_cancel_in_preflight_without_viewer_or_deadline(self):
        self.driver.withdraw_current = Mock()

        def check(req, origin, sample, remaining):
            self.rt.cancel(["1.1"])
            if remaining() == 0:
                return {"status": "not-sent", "reason": "expired"}
            return self.driver.execute(req, origin, sample)

        self.driver.execute_until = check
        jobs = self.issue(route())
        self.rt.execute_one()
        self.rt.execute_one()
        self.assertFalse(self.driver.sent)
        self.assertEqual(jobs[0].receipt["reason"], "actor-cancelled")
        self.assertEqual([j.receipt["status"] for j in jobs], ["not-sent"] * 3)

    def test_order_during_preflight_stops_unissued_side_effects(self):
        self.driver.withdraw_current = Mock()

        def check(req, origin, sample, remaining):
            self.assertIsNone(remaining())
            self.rt.priority_input(dict(id="msg"))
            self.assertEqual(remaining(), 0)
            return {"status": "not-sent", "reason": "expired"}

        self.driver.execute_until = check
        jobs = self.issue(route())
        self.rt.execute_one()
        self.driver.withdraw_current.assert_called_once()
        self.assertFalse(self.driver.sent)
        self.assertEqual([j.receipt["status"] for j in jobs], ["not-sent"] * 3)
        self.assertIn("viewer", jobs[0].receipt["reason"])

    def test_actor_defined_focus_and_elapsed_time_do_not_trigger_a_move(self):
        self.loop.issue({"plan": "self-selected", "milestone": "focus"}, self.rt.latest)
        self.step(100, 0)
        self.loop.inspect = False
        self.loop.source = Mock(return_value=None)
        self.loop.step = 2
        import json

        packet = json.loads(self.loop.compose(self.rt.latest, len(self.rt.events))[0])
        self.assertEqual(packet["progress"]["samePlanSec"], 100)
        self.assertEqual(packet["progress"]["milestone"], dict(name="focus", ageSec=100))
        self.loop.issue({"milestone": ""}, self.rt.latest)
        self.assertIsNone(self.loop.milestone)
        self.assertFalse(self.rt.execute_one())

    def test_invalid_tail_or_illegal_action_never_partially_issues(self):
        for bad in [
            route(action="exit-battle"),
            route(units=[]),
            route(radius=-1),
            route(cells=[{"x": 1, "y": 2}, {}]),
            route(extra=True),
            route(stopOn="damage"),
            route(action="capture"),
            route(units=["1", "1"]),
        ]:
            with self.assertRaises((ValueError, TypeError)):
                self.issue(bad)
        self.assertFalse(self.rt.pending)
        self.assertEqual(self.driver.sent, [])

    def test_unrecognized_wake_is_reported_not_a_silent_long_wait(self):
        self.loop.act(parse_choice('{"wait":{"stopOn":["nonsense"],"durationMs":0}}'), self.rt.latest, 0)
        self.assertTrue(any("nonsense" in str(x) for x in self.loop.extras))

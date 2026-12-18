"""The same gameplay can continue while a slower, read-only model is busy."""

import json
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from game_advisor import Advisor, RecentEvidence, parse_advice
from game_loop import Loop, parse_choice
from game_match_actor import ActorTurn, MatchActor, TerraTask
from game_realtime import Runtime, Sample
from game_session_log import SessionLog, read_stream
from ra2_campaign import CampaignTools, bind_roles
from test_realtime_delivery import Table, eventually, frame


class Slow:
    thread = "advice-thread"

    def __init__(self):
        self.started, self.release = threading.Event(), threading.Event()
        self.requests = []

    def run(self, text, images, effort):
        self.requests.append(text)
        self.started.set()
        self.release.wait(5)
        return '{"goal":"找拼图的另一片","basis":"这片有缺口","answer":"可以转动"}'

    def close(self):
        self.release.set()


class DualTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.io = Table()
        self.io.guide = True
        self.log = SessionLog(self.root, lambda w: w)
        self.addCleanup(self.log.close)
        self.rt = Runtime(self.io, self.log)
        self.rt.publish(frame())
        self.addCleanup(self.rt.close)
        self.slow = Slow()
        self.advisor = Advisor(self.rt, self.slow, "拼图", self.log, interval=30, lifetime=60)
        self.addCleanup(self.advisor.close)
        self.actor = SimpleNamespace(thread="playing")
        self.loop = Loop(self.rt, self.actor, self.root, "intro", self.io, self.log, advisor=self.advisor)
        self.loop.step = 1

    def test_explicit_view_waits_for_the_requested_observation_not_just_the_receipt(self):
        self.io.observe_result = CampaignTools.observe_result
        self.io.break_observation = CampaignTools.break_observation
        self.io.execute = lambda *_: {"status": "confirmed", "frame": 4}
        order, *_ = self.loop.issue(
            {"steps": [{"method": "look", "params": {"settle": True}}]}, self.rt.latest
        )
        done = threading.Event()
        worker = threading.Thread(target=lambda: (self.loop.align_observation(order), done.set()))
        worker.start()
        self.rt.publish(frame(2))
        self.rt.emit("contact", ids=["clock"])
        # Reader and writer can make progress while a stale model call is held.
        self.assertTrue(self.rt.execute_one())
        self.rt.publish(frame(3))
        self.assertFalse(done.wait(0.04))
        self.rt.publish(frame(4))
        self.assertTrue(done.wait(0.4))
        worker.join()
        self.assertEqual(self.rt.latest.tick, 4)
        self.assertEqual(len(self.rt.by_id), 1)

    def test_view_alignment_is_optional_bounded_and_interruptible(self):
        self.io.observe_result = CampaignTools.observe_result
        self.io.break_observation = CampaignTools.break_observation
        requests = [
            {"method": "look", "params": {"settle": True}, "when": {"event": "later"}},
            {"method": "look", "params": {"settle": True}, "after": "5.1"},
            {"method": "look"},
            {"method": "pick", "params": {"settle": True}},
        ]
        order, *_ = self.loop.issue({"steps": requests}, self.rt.latest)
        with patch.object(
            self.rt.cv, "wait", side_effect=AssertionError("ordinary work must stay asynchronous")
        ):
            self.loop.align_observation(order)
        self.loop.step = 2
        order, *_ = self.loop.issue(
            {"steps": [{"method": "look", "params": {"settle": True}}]}, self.rt.latest
        )
        with patch.object(self.rt.cv, "wait", return_value=False) as sleep:
            self.loop.align_observation(order)
            self.assertLessEqual(sleep.call_args.kwargs["timeout"], 3 * self.rt.interval)
        self.rt.emit("damage", ids=["blue"])
        with patch.object(self.rt.cv, "wait", side_effect=AssertionError("urgent event")):
            self.loop.align_observation(order)

    def test_short_sighting_reaches_the_next_planner_even_if_the_camera_moves_on(self):
        self.advisor.evidence = CampaignTools.strategy_evidence

        def observe(n, others, owned=()):
            self.rt.publish(frame(n))
            self.advisor.observe(self.rt.latest, n, {"now": {"inViewOthers": others, "mine": owned}})

        observe(1, [])
        self.assertTrue(self.slow.started.wait(1))
        observe(2, [["a", "star"], ["b", "flower"], ["c", "green"]])
        observe(3, [["a", "moon"], ["d", "sky"]])
        observe(4, [["d", "sky"]], [["c", "green"]])
        self.slow.release.set()
        eventually(lambda: self.advisor.current(self.rt.latest))
        self.advisor.ask({"method": "consult", "params": {"question": "刚才呢"}}, 4)
        eventually(lambda: self.advisor.responses(self.rt.latest))
        report = json.loads(self.slow.requests[-1])
        self.assertEqual(
            report["recentlySeen"],
            [
                {"step": 2, "frame": 2, "fact": ["b", "flower"]},
                {"step": 3, "frame": 3, "fact": ["a", "moon"]},
            ],
        )
        self.assertEqual(report["observation"]["now"]["inViewOthers"], [["d", "sky"]])
        self.assertFalse(self.advisor.recent.read(self.rt.latest, 5, self.rt.clock()))

    def test_live_supplement_survives_a_late_reply_to_the_same_step(self):
        self.io.interrupts = {"change"}
        self.advisor.evidence = CampaignTools.strategy_evidence
        sample = Sample("local", 2, {"inViewOthers": [["a", 1], ["b", 1]]})
        self.rt.publish(sample)
        self.advisor.observe(sample, 1, {"now": sample.world}, ["old.png"])
        self.assertTrue(self.slow.started.wait(1))
        update = self.loop.updates(sample, len(self.rt.events))
        fresh = Sample("local", 3, {"inViewOthers": [["a", 3], ["c", 1]], "mine": [["b", 2]]})
        self.rt.publish(fresh)
        self.rt.emit("change", tick=3)
        self.assertEqual(update()["now"], fresh.world)
        self.assertEqual(self.advisor.latest[3], ())
        self.advisor.observe(sample, 1, {"now": sample.world}, supplement=True)
        self.slow.release.set()
        eventually(lambda: self.advisor.current(fresh))
        self.rt.publish(frame(4))
        self.advisor.observe(self.rt.latest, 2, {"now": {}})
        self.advisor.ask({"method": "consult", "params": {"question": "变化"}}, 2)
        eventually(lambda: self.advisor.responses(self.rt.latest))
        self.assertEqual(len(self.slow.requests), 2)
        self.assertEqual(
            json.loads(self.slow.requests[-1])["recentlySeen"],
            [
                {"step": 1, "frame": 3, "fact": ["a", 3]},
                {"step": 1, "frame": 3, "fact": ["c", 1]},
            ],
        )

    def test_history_has_no_cross_game_or_expired_sightings(self):
        mem = RecentEvidence(4, limit=2)
        first = frame(10)
        mem.add(first, 1, {"x": 1, "y": 2, "z": 3})
        self.assertEqual([r["fact"] for r in mem.read(first, 2, first.clock)], [2, 3])
        self.assertEqual(mem.read(first, 2, first.clock + 4), [])
        second = frame(1, session="other")
        self.assertEqual(mem.read(second, 2, second.clock), [])
        mem.add(second, 1, {"new": 4})
        mem.acknowledge(first, 100)
        self.assertEqual([r["fact"] for r in mem.read(second, 2, second.clock)], [4])

    def test_no_wait_for_planning_or_guide_and_one_writer(self):
        msg, _ = self.loop.compose(self.rt.latest, 0)
        self.assertNotIn("strategy", json.loads(msg))
        self.assertTrue(self.slow.started.wait(1))
        q = parse_choice('{"steps":[{"method":"guide","params":{"question":"可以转动吗"}}]}')
        done = threading.Event()
        worker = threading.Thread(target=lambda: (self.loop.act(q, self.rt.latest, 0), done.set()))
        worker.start()
        self.assertTrue(done.wait(0.5))
        worker.join()
        self.rt.publish(frame(2))
        self.loop.step += 1
        self.loop.act(parse_choice('{"method":"pick"}'), self.rt.latest, 0)
        self.assertTrue(self.rt.execute_one())
        self.assertEqual(list(self.rt.by_id), ["2.1"])
        self.slow.release.set()
        eventually(lambda: self.advisor.current(self.rt.latest))
        eventually(lambda: len(self.slow.requests) == 2)
        self.rt.publish(frame(3))
        self.loop.step += 1
        msg = json.loads(self.loop.compose(self.rt.latest, len(self.rt.events))[0])
        self.assertEqual(msg["strategy"]["advice"]["answer"], "可以转动")
        self.assertEqual(msg["strategy"]["kind"], "guide")
        self.assertEqual(len(self.rt.by_id), 1)
        self.assertTrue(any(r["status"] == "superseded" for r in read_stream(self.root, "strategy")))

    def test_advice_is_never_an_order_and_stale_results_disappear(self):
        for value in (
            '{"steps":[{"method":"pick"}]}',
            '{"goal":"ok","say":"hi"}',
            '{"goal":"x","goal":"y"}',
            '{"goal":{"method":"write"}}',
            "{}",
        ):
            with self.assertRaises(ValueError):
                parse_advice(value)
        self.slow.release.set()
        self.loop.compose(self.rt.latest, 0)
        eventually(lambda: self.advisor.current(self.rt.latest))
        self.assertIsNone(self.advisor.current(frame(3, session="next")))
        stale = Sample("local", 8, {}, clock=self.rt.latest.clock + 61)
        self.assertIsNone(self.advisor.current(stale))
        self.assertFalse(self.rt.by_id)

    def test_termination_discards_inflight_suggestion(self):
        self.loop.compose(self.rt.latest, 0)
        self.assertTrue(self.slow.started.wait(1))
        self.rt.finish(result={"outcome": "win"})
        self.slow.release.set()
        self.advisor.close()
        self.assertIsNone(self.advisor.current(self.rt.latest))
        self.assertFalse(self.rt.by_id)
        self.assertFalse(any(e["kind"] == "advice" for e in self.rt.events))

    def test_observation_updates_coalesce_only_new_events(self):
        self.io.interrupts = {"change"}
        s = self.rt.latest
        poll = self.loop.updates(s, 0)
        self.assertIsNone(poll())
        self.rt.emit("receipt", status="accepted")
        self.assertIsNone(poll())
        self.rt.publish(frame(7))
        self.rt.emit("change", ids=["blue"])
        self.rt.emit("change", ids=["red"])
        news = poll()
        self.assertEqual(news["step"], 1)
        self.assertEqual(news["now"]["frame"], 7)
        self.assertEqual(news["transitions"]["change"]["n"], 2)
        self.loop.speak({"say": "轮到我啦", "eventIndex": 3}, s, cursor=0)
        self.assertEqual(self.loop.said[-1]["eventAt"], self.rt.events[2]["at"])
        self.loop.speak({"say": "等等", "eventIndex": 1}, s, cursor=0)
        self.assertIsNone(self.loop.said[-1]["eventIndex"])
        self.assertIsNone(poll())
        self.assertEqual(self.loop.cursor, 0)
        self.rt.finish()
        self.assertIsNone(poll())

    def test_continuous_signal_leaves_interrupt_free_for_new_subject(self):
        self.io.interrupts = {"busy"}
        self.io.continuous_signals = {"busy"}
        self.rt.emit("busy", ids=["a", "b"])
        s, cursor = self.rt.snapshot()
        poll = self.loop.updates(s, cursor)
        self.rt.emit("busy", ids=["a"])
        self.assertIsNone(poll())
        self.rt.emit("busy", ids=["b", "c"])
        window = poll()["transitions"]["busy"]
        self.assertEqual(window["n"], 2)
        self.assertEqual(window["latest"]["ids"], ["b", "c"])
        self.assertEqual(self.loop.cursor, 0)
        self.assertEqual(len(self.rt.events), 3)
        self.rt.emit("busy", ids=["a"], changed="deadline")
        self.assertIsNotNone(poll())

    def test_prompts_do_not_block_writer_or_duplicate_guide_calls(self):
        self.loop.compose(self.rt.latest, 0)
        self.assertTrue(self.slow.started.wait(1))
        q = {"method": "guide", "params": {"question": "how"}}
        for _ in range(3):
            self.advisor.ask(q, 1)
        self.slow.release.set()
        eventually(lambda: len(self.slow.requests) == 2)
        self.advisor.close()
        self.assertEqual(len(self.slow.requests), 2)
        self.assertFalse(self.rt.by_id)

    def test_guide_cannot_leak_through_expired_events(self):
        self.loop.compose(self.rt.latest, 0)
        self.assertTrue(self.slow.started.wait(1))
        for q in ("one", "two"):
            self.advisor.ask({"method": "consult", "params": {"question": q}}, 1)
        self.slow.release.set()
        eventually(lambda: len(self.advisor.responses(self.rt.latest)) == 2)
        pending = self.advisor.responses(self.rt.latest)
        self.assertEqual([r["question"] for r in pending], ["one", "two"])
        self.advisor.acknowledge([pending[0]["requestId"]])
        self.assertEqual(len(self.advisor.responses(self.rt.latest)), 1)
        late = Sample("local", 9, {"frame": 9}, clock=self.rt.latest.clock + 61)
        self.assertEqual(self.advisor.responses(late), [])
        self.assertFalse(any("response" in ev for ev in self.rt.events))

    def test_no_second_controller_on_resume_or_web_escalation(self):
        active = {"requested": "p", "session": "x", "thread": "f", "guideEnabled": False}
        with self.assertRaises(RuntimeError):
            bind_roles(self.root, active, "p", None, True)
        self.assertFalse((self.root / "game-roles.json").exists())
        secondary = self.root / "strategy"
        secondary.mkdir()
        (secondary / "model-binding.json").write_text(
            json.dumps({**active, "requested": "s", "thread": "a"})
        )
        with self.assertRaises(RuntimeError):
            bind_roles(self.root, active, "p", None, False)
        self.assertFalse((self.root / "game-roles.json").exists())

    def test_interrupted_reconnect_does_not_spawn_new_controller(self):
        handle = ActorTurn.__new__(ActorTurn)
        handle.actor = Mock()
        handle.actor.ask.side_effect = ConnectionError("disconnect")
        handle.actor.close.side_effect = handle.interrupt
        handle.thread = "t"
        handle.log = self.log
        handle.cancel = threading.Event()
        handle.args = ()
        handle.opts = {}
        with patch("game_match_actor.MatchActor") as new_actor, self.assertRaises(ConnectionError):
            handle.run("ignored")
        new_actor.assert_not_called()

    def test_recover_dead_pipe_before_exit_and_reject_replacement_thread(self):
        with patch("game_match_actor.MatchActor") as factory:
            old, other = Mock(thread="right"), Mock(thread="wrong")
            old.proc.poll.return_value = None
            old.ask.side_effect = BrokenPipeError()
            factory.side_effect = [old, other]
            handle = ActorTurn(self.root, "test", "player", False, self.log)
            with self.assertRaisesRegex(RuntimeError, "original thread"):
                handle.run("original")
            self.assertIs(handle.actor, old)
            with self.assertRaisesRegex(RuntimeError, "closing"):
                handle.run("another turn")
            other.close.assert_called_once()
            other.ask.assert_not_called()
            self.assertEqual(factory.call_count, 2)

    def test_restoring_requires_both_original_bindings_before_spawning(self):
        with patch.object(TerraTask, "__init__", return_value=None) as start:
            with self.assertRaisesRegex(RuntimeError, "Missing original"):
                MatchActor(self.root, "game", self.root / "lost", expected_thread="only")
            start.assert_not_called()

    def test_planner_interval_starts_at_actual_dispatch(self):
        self.rt.clock = Mock(return_value=0)

        def observe(now):
            self.rt.clock.return_value = now
            self.advisor.observe(Sample("local", now, {}, clock=now), now, {})

        observe(0)
        self.assertTrue(self.slow.started.wait(1))
        observe(30)
        observe(65)
        self.slow.release.set()
        eventually(lambda: len(self.slow.requests) == 2)
        with self.advisor.cv:
            observe(66)
            self.assertFalse(self.advisor.pending)
            observe(96)
            self.assertEqual(len(self.advisor.pending), 1)

    def test_continuous_events_cannot_starve_update_or_send_it_twice(self):
        model = MatchActor.__new__(MatchActor)
        model.cancel = threading.Event()
        model.logger = self.log
        model._emit = None
        model._answers = set()
        model._turn_id = "active"
        model.thread = "only"
        model.seq = 9
        model._steer_id = None
        model._updates = lambda: {"step": 3, "now": {"frame": 10}, "transitions": {"change": {}}}
        model.send = Mock()
        with patch.object(
            TerraTask,
            "event",
            side_effect=[{"method": "notice"}] * 80 + [{"id": 10, "result": {"turnId": "active"}}],
        ):
            for _ in range(81):
                model.event(time.monotonic() + 1)
        model.send.assert_called_once()
        self.assertEqual(model.send.call_args.args[0]["params"]["expectedTurnId"], "active")
        self.assertEqual([x["status"] for x in read_stream(self.root, "steering")], ["sent", "accepted"])

    def test_advisory_has_no_dynamic_memory_or_other_mcp(self):
        model = MatchActor.__new__(MatchActor)
        model.advisory = True
        model.model = "strategy"
        cfg = {
            "mcp_servers": {"old": {"enabled": False}, "dynamic": {"command": "node", "enabled": True}}
        }
        with patch.object(
            TerraTask, "rpc", return_value={"model": "strategy", "thread": {"id": "a"}}
        ) as rpc:
            model.rpc("thread/start", {"config": cfg})
        self.assertEqual(rpc.call_args.args[1]["config"]["mcp_servers"], {"old": {"enabled": False}})
        self.assertTrue(cfg["mcp_servers"]["dynamic"]["enabled"])

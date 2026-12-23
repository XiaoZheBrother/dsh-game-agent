import json
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock
from unittest.mock import patch as swap

from game_conditions import event_matches
from game_loop import Loop, for_actor, parse_choice
from game_match_actor import MatchActor, TerraTask
from game_realtime import (
    Runtime,
    Sample,
    check_journal,
    exclusive_output,
    patch,
    restore,
)
from game_session_log import (
    SessionLog,
    past_actions,
    read_samples,
    read_stream,
    restore_context,
    step_history,
)
from game_world import EventWindow, SpatialHistory
from ra2_realtime import (
    Ra2,
    Reader,
    changes,
    display,
    sanitize,
    snapshot,
    validate_targets,
)


def unit(uid="1", x=0, hp=100, owner=0):
    return {
        "id": uid,
        "owner": owner,
        "kind": "infantry",
        "type": "U",
        "health": hp,
        "cell": {"x": x, "y": 0},
    }


def sample(t=1, key="a"):
    return Sample(
        key,
        t,
        {
            "sessionId": key,
            "frame": t,
            "player": 0,
            "owned": [unit()],
            "entities": [unit()],
            "cash": 100,
            "viewport": {},
        },
    )


class IO:
    def __init__(self):
        self.calls = []
        self.answer = "submitted"

    def execute(self, request, origin, latest):
        self.calls.append(request["method"])
        return {"status": self.answer, "checkedFrame": latest.tick}

    def ready(self, rule, latest):
        return rule.get("product") is None or latest.tick >= 3

    def diff(self, prev, now):
        return []


class RealtimeTests(unittest.TestCase):
    def test_non_rts_game_controls_which_state_and_condition_mean_ready(self):
        # A puzzle with two independent actions. The scheduler knows neither
        # what a tile is, nor when it may be scored.
        class Puzzle:
            def __init__(self):
                self.calls = []

            def diff(self, old, new):
                return []

            def ready(self, condition, sample):
                return sample.world["revealed"] == condition["tile"]

            def execute(self, request, origin, latest):
                self.calls.append((latest.tick, request["method"]))
                return {"status": "submitted"}

            def state(self, sample, previous):
                return dict(sample.world)

            def record(self, *args):
                pass

        game = Puzzle()
        rt = Runtime(game, lambda *a: None)
        rt.publish(Sample("board", 1, {"revealed": None}))
        actor = Mock(thread="one")
        with tempfile.TemporaryDirectory() as folder:
            loop = Loop(
                rt,
                actor,
                Path(folder),
                "",
                game,
                lambda *a: None,
                transition=lambda old, new, receipt: {"shown": new["revealed"]},
            )
            loop.step = 1
            loop.act(
                {
                    "steps": [
                        {"method": "score", "when": {"tile": "a"}},
                        {"method": "turn", "when": {"tile": None}},
                    ],
                    "wait": {"durationMs": 0, "stopOn": ["changed"]},
                },
                rt.latest,
                0,
            )
            self.assertTrue(rt.execute_one())
            self.assertFalse(rt.execute_one())
            rt.publish(Sample("board", 2, {"revealed": "a"}))
            self.assertTrue(rt.execute_one())
            rt.publish(Sample("board", 3, {"revealed": "a"}))
            payload, images = loop.compose(rt.latest, len(rt.events))
            msg = json.loads(payload)
            self.assertEqual(msg["outcomes"][0]["laterObservation"], {"shown": "a"})
            self.assertEqual(game.calls, [(1, "turn"), (2, "score")])
            self.assertEqual(images, [])
            self.assertEqual(loop.said, [])

    def test_concurrent_events_do_not_hide_earlier_objects(self):
        w = EventWindow()
        w.add([{"index": 1, "kind": "changed", "ids": ["left", "right"]}])
        row = w.add([{"index": 2, "kind": "changed", "ids": ["right", "middle"]}])["changed"]
        self.assertEqual(row["otherIds"], ["left"])
        self.assertEqual(row["latest"]["ids"], ["right", "middle"])
        self.assertEqual(row["n"], 2)
        row = w.add([{"index": 3, "kind": "changed", "ids": ["middle", "right", "left"]}])["changed"]
        self.assertNotIn("otherIds", row)

    def test_voice_is_not_echoed_as_a_second_source(self):
        row = {"step": 7, "text": "hello", "at": 5}
        packet = {
            "step": 8,
            "sampledAt": 6.23,
            "speechToAudience": [row],
            "now": {"ready": False},
            "following": [],
            "playback": dict(row, status="played"),
            "hud": [{"text": "new"}],
            "transitions": {"hud": {"latest": {"text": "new"}}, "other": {"n": 1}},
        }
        compressed = for_actor(packet)
        self.assertEqual(compressed["speechToAudience"][0]["ageMs"], 1230)
        self.assertEqual(compressed["following"], [])
        self.assertNotIn("text", compressed["playback"])
        self.assertIn("text", packet["playback"])
        self.assertEqual(compressed["hud"], packet["hud"])
        self.assertEqual(compressed["transitions"], {"other": {"n": 1}})
        packet["playback"]["step"] = 1
        self.assertEqual(for_actor(packet)["playback"]["text"], "hello")

    def test_slow_preflight_does_not_commit_on_an_older_frame(self):
        origin = sample(30)
        driver = Ra2.__new__(Ra2)
        driver.actions = {"stop"}
        driver.writer = Mock()
        driver.check = Mock()
        driver.check.read.return_value = origin.world
        result = driver.execute(
            {"method": "act", "params": {"action": "stop", "unit": "1"}}, origin, sample(32)
        )
        self.assertEqual(result["status"], "not-sent")
        self.assertEqual(result["checkedFrame"], 30)
        driver.writer.call.assert_not_called()

    def test_non_rts_wait_rejects_invalid_fields(self):
        with self.assertRaises(ValueError):
            parse_choice('{"wait":{"stopOn":[{}]}}')
        with self.assertRaises(ValueError):
            parse_choice('{"steps":[{"method":"select","params":{"weight":NaN}}]}')

    def test_stale_keepalive_retries_only_a_read(self):
        r = Reader(1, "isolated")
        r.http = Mock()
        r.http.request.side_effect = [ConnectionAbortedError(10053, "expired"), None]
        reply = r.http.getresponse.return_value
        reply.status = 200
        reply.read.side_effect = lambda: json.dumps(
            {"id": json.loads(r.http.request.call_args.args[2])["id"], "result": {"frame": 19}}
        )
        self.assertEqual(r.read("observe")["frame"], 19)
        self.assertEqual(r.http.request.call_count, 2)
        r.http.close.assert_called_once()
        with self.assertRaises(ValueError):
            r.read("command")
        self.assertEqual(r.http.request.call_count, 2)
        r.http.request.side_effect = None
        reply.read.side_effect = None
        reply.read.return_value = b'{"id":"foreign","result":{}}'
        with self.assertRaises(ConnectionError):
            r.read("observe")
        self.assertEqual(r.http.request.call_count, 3)

    def test_new_member_reports_nearby_candidates_without_assuming_producer(self):
        a, b = sample(5), sample(6)
        a.world["owned"] += [
            dict(unit("a", x=6), kind="building", type="NAHAND"),
            dict(unit("b", x=8), kind="building", type="GAPILE"),
        ]
        b.world["owned"] = a.world["owned"] + [unit("15", x=7)]
        events = list(changes(a.world, b.world))
        arrival = next(e for e in events if e["kind"] == "first-location")
        self.assertTrue(event_matches(arrival, {"event": "first-location", "subject": 15}))
        self.assertTrue(event_matches(arrival, {"event": "first-location", "subjects": ["x", "15"]}))
        self.assertFalse(event_matches(arrival, {"event": "first-location", "subjects": ["a", "b"]}))
        report = arrival["units"]
        self.assertEqual(
            report,
            [
                {
                    "unit": "15",
                    "type": "U",
                    "cell": {"x": 7, "y": 0},
                    "frame": 6,
                    "candidateDistances": {"a": 1, "b": 1},
                }
            ],
        )
        self.assertFalse(list(changes(b.world, b.world)))

    def setUp(self):
        self.io = IO()
        self.clock = 0
        self.rt = Runtime(self.io, lambda *a: None, clock=lambda: self.clock)
        self.src = sample()
        self.rt.publish(self.src)

    def action(self, key, **kw):
        return self.rt.enqueue(key, dict(method=key, **kw), self.src)

    def test_stale_context_does_not_pass_game_boundary(self):
        job = self.action("X")
        self.rt.publish(sample(2, "b"))
        self.assertEqual(job.receipt["status"], "not-sent")
        self.assertFalse(self.rt.execute_one())
        with self.assertRaises(ValueError):
            self.action("Y")

    def test_does_not_repeat_on_disconnect(self):
        self.io.answer = "unknown"
        a = self.action("a")
        b = self.action("b")
        self.rt.execute_one()
        self.assertIs(a, self.action("a"))
        self.assertEqual(b.receipt["status"], "not-sent")
        self.assertTrue(self.rt.fault)
        self.assertEqual(self.io.calls, ["a"])

    def test_expiration_cancellation_and_conditional_trigger(self):
        a = self.action("a", when={"product": "X"})
        self.action("B")
        c = self.action("C", when={"event": "contact"}, expiresMs=90)
        d = self.action("D", when={"event": "contact"})
        self.rt.cancel(["D"])
        self.rt.execute_one()
        self.assertEqual(self.io.calls, ["B"])
        self.clock = 0.1
        self.rt.emit("contact")
        self.assertFalse(self.rt.execute_one())
        self.rt.publish(sample(3))
        self.rt.execute_one()
        self.assertEqual(self.io.calls, ["B", "a"])
        self.assertTrue(a.finished.is_set())
        self.assertEqual(c.receipt["reason"], "expired")
        self.assertEqual(d.receipt["reason"], "actor-cancelled")

    def test_rejected_prerequisite_stops_only_dependents(self):
        self.io.answer = "rejected"
        self.action("one")
        b = self.action("two", after="one")
        self.action("three")
        self.rt.execute_one()
        self.rt.execute_one()
        self.assertEqual(self.io.calls, ["one", "three"])
        self.assertEqual(b.receipt["status"], "not-sent")

    def test_reader_is_alive_during_native_write(self):
        fired = threading.Event()
        release = threading.Event()

        def slow(*args):
            fired.set()
            release.wait(2)
            return {"status": "submitted"}

        self.io.execute = slow
        self.io.observe = lambda: sample(self.rt.samples + 1)
        self.rt.interval = 0.01
        self.action("a")
        self.rt.start()
        try:
            self.assertTrue(fired.wait(1))
            self.assertFalse(self.rt.execute_one())
            start = self.rt.samples
            with self.rt.cv:
                self.assertTrue(self.rt.cv.wait_for(lambda: self.rt.samples >= start + 3, 1))
        finally:
            release.set()
            self.rt.close()

    def test_observed_then_lost_is_not_defeat(self):
        a, b = sample(1), sample(2)
        a.world["entities"].append(unit("8", owner=1))
        self.assertEqual(list(changes(a.world, b.world)), [{"kind": "left-view", "ids": ["8"]}])
        self.assertEqual(
            validate_targets(b.world, "act", {"unit": "1", "target": "8"})["status"], "not-sent"
        )
        b.world["owned"].append(unit("9"))
        self.assertEqual(validate_targets(b.world, "order-group", {"units": ["9", "1"]})["missing"], ["9"])

    def test_real_raw_session_required_and_partial_camera_loss(self):
        a = sample(3, "12345678-aaaa-4111-acff-111111111111")
        driver = Ra2.__new__(Ra2)
        driver.actions = {"stop"}
        driver.writer = Mock()
        driver.check = Mock()
        driver.check.read.return_value = dict(a.world, sessionId=a.session[:8])
        req = {"method": "act", "params": {"action": "stop", "unit": "1"}}
        self.assertEqual(driver.execute(req, a, a)["status"], "not-sent")
        driver.writer.call.assert_not_called()
        driver.check.read.return_value = dict(a.world, entities=[], owned=[dict(unit(), type="NAHAND")])
        driver.writer.call.side_effect = ConnectionError()
        self.assertEqual(
            driver.execute({"method": "set-primary", "params": {"unit": "1"}}, a, a)["status"], "unknown"
        )

    def test_action_disallows_foreign_nested_envelope(self):
        for order in ({"action": "stop", "sessionId": "different"}, {"action": "exit-battle"}):
            with self.assertRaises(ValueError):
                sanitize("batch", {"orders": [order]}, {"stop"})
            with self.assertRaises(ValueError):
                sanitize("place-building", {"afterOrders": [order]}, {"stop"})

    def test_no_stale_or_consumed_receipt_on_failed_turn(self):
        job = self.action("one")
        self.rt.publish(sample(23))
        self.rt.execute_one()
        t = Mock()
        t.state.return_value = {}
        l = Loop(self.rt, None, None, None, t, lambda *a: None)
        l.source = lambda: None
        self.assertEqual(l.received(sample(20)), [])
        self.assertEqual(l.received(sample(23)), [])
        self.assertFalse(job.key in l.receipts)
        l.extras.append({"guide": "answer"})
        l.compose(sample(24), len(self.rt.events))
        self.assertTrue(l.extras)
        self.assertEqual(l.received(sample(24))[0]["id"], "one")
        l.cursor, l.receipts = l.inflight
        self.assertEqual(l.received(sample(25)), [])

    def test_single_method_preserves_when(self):
        v = parse_choice('{"method":"a","when":{"product":"X"},"expiresMs":80,"after":"1.1"}')
        self.assertEqual(v["steps"][0]["when"], {"product": "X"})
        self.assertEqual(v["steps"][0]["expiresMs"], 80)
        self.assertEqual(v["steps"][0]["after"], "1.1")

    def test_directory_lock_and_latest_write_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            with exclusive_output(Path(tmp)), self.assertRaises(RuntimeError), exclusive_output(Path(tmp)):
                pass
            with exclusive_output(Path(tmp)):
                pass
        ok = {"key": "x", "status": "closed", "receipt": {"status": "confirmed"}}
        check_journal([{"key": "x", "status": "checking"}, ok])
        for suffix in [
            {"key": "x", "status": "checking"},
            {"key": "x", "status": "closed", "receipt": {"status": "unknown"}},
        ]:
            with self.assertRaises(RuntimeError):
                check_journal([ok, suffix])

    def test_stop_command_during_preflight_and_save_partial_camera(self):
        driver = Ra2.__new__(Ra2)
        driver.actions = {"stop", "attack"}
        driver.writer, driver.check = Mock(), Mock()
        driver.check.read.return_value = dict(
            self.src.world, entities=[], owned=[dict(unit(), type="NAHAND")]
        )
        driver.writer.call.return_value = {"status": "confirmed", "frame": 1}
        result = driver.execute({"method": "set-primary", "params": {"building": "1"}}, self.src, self.src)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["operation"]["status"], "not-sent")
        self.assertEqual(result["focus"]["status"], "confirmed")
        driver.writer.call.reset_mock()
        self.rt.driver = driver

        def disconnect(method):
            self.rt.finish(error="lost connection")
            return self.src.world

        driver.check.read.side_effect = disconnect
        job = self.rt.enqueue("one", {"method": "act", "params": {"action": "stop", "unit": "1"}}, self.src)
        self.rt.execute_one()
        self.assertEqual(job.receipt["status"], "not-sent")
        driver.writer.stop_writing.assert_called_once()
        driver.writer.call.assert_not_called()

    def test_expiry_during_preflight_skips_native_submission(self):
        driver = Ra2.__new__(Ra2)
        driver.actions = {"stop"}
        driver.writer, driver.check = Mock(), Mock()
        self.rt.driver = driver

        def delayed(method):
            self.clock = 1
            return sample(7).world

        driver.check.read.side_effect = delayed
        job = self.rt.enqueue(
            "1.1", {"method": "act", "params": {"action": "stop", "unit": "1"}, "expiresMs": 700}, self.src
        )
        self.assertTrue(self.rt.execute_one())
        self.assertEqual(job.receipt["status"], "not-sent")
        self.assertEqual(job.receipt["reason"], "expired")
        driver.writer.call.assert_not_called()

    def test_jsonl_resume_with_unicode_paragraphs_and_no_final_newline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            value = {"say": "a\u2028b\u2029c"}
            dest = root / "choices.jsonl"
            dest.write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")
            log = SessionLog(root, snapshot)
            log("choices", value)
            log.close()
            self.assertEqual(read_stream(root, "choices"), [value, value])

    def test_result_does_not_supersede_unresolved_receipt(self):
        def slow_reply(*args):
            self.rt.finish(result={"outcome": "victory"})
            return {"status": "unknown"}

        self.io.execute = slow_reply
        self.action("uncertain")
        self.rt.execute_one()
        self.assertEqual(self.rt.result, {"outcome": "victory"})
        self.assertIn("uncertain", self.rt.fault)

    def test_terminal_during_interruption_needs_no_battlefield(self):
        driver = Ra2.__new__(Ra2)
        driver.sensor, driver.laststatus = Mock(), 0
        driver.page = driver.session = driver.latest = None
        driver.expected_session = "second"
        result = {"sessionId": "second", "frame": 380, "outcome": "victory", "source":"native-game-loop"}
        driver.sensor.read.return_value = {
            "pageId": "X",
            "runtime": {"battlefield": {"ready": False}, "battleResult": result},
        }
        done = driver.observe()
        self.assertEqual((done.session, done.tick, done.world), ("second", 380, {"terminal": result}))
        driver.sensor.read.assert_called_once_with("ui.status")
        result["source"] = "prediction"
        with self.assertRaises(ConnectionError):
            driver.observe()
        result["source"] = "native-game-loop"
        driver.session = None
        driver.expected_session = "another-match"
        with self.assertRaises(ConnectionError):
            driver.observe()

    def test_restore_after_last_native_write_before_enrichment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trace = SessionLog(root, snapshot)
            trace("cycles", {"step": 6})
            trace("cycles", {"step": 7})
            trace("choices", {"step": 6, "decision": {"plan": "probe"}, "frame": 95})
            trace("inputs", {"input": {"step": 6, "outcomes": [{"id": "5.1"}]}})
            trace("inputs", {"input": {"step": 7, "outcomes": [{"id": "6.1"}]}})
            for k in ("5.1", "6.1", "6.2"):
                trace(
                    "dispatch", {"key": k, "origin": 95, "status": "queued", "request": {"method": "play"}}
                )
                if k != "6.2":
                    trace("dispatch", {"key": k, "status": "checking"})
                    trace("dispatch", {"key": k, "status": "closed", "receipt": {"status": "submitted"}})
            loop = Loop(self.rt, None, root, None, None, trace)
            restore_context(loop, read_stream(root, "dispatch"))
            self.assertEqual((loop.step, loop.plan), (7, "probe"))
            self.assertEqual([r["id"] for r in loop.extras[0]["recoveredReceipts"]], ["6.1", "6.2"])
            self.assertEqual(
                [r["result"]["status"] for r in past_actions(root)], ["submitted", "submitted", "not-sent"]
            )
            self.assertEqual(step_history(root, 6)["outcomes"][0]["receipt"]["status"], "submitted")
            self.assertFalse(self.rt.by_id)
            trace.close()

    def test_new_segment_survives_partial_gzip_header_or_footer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "observations.jsonl.gz"
            for i in (1, 2):
                log = SessionLog(root, snapshot)
                log.sample(sample(i))
                log.close()
            self.assertEqual([row[0]["frame"] for row in read_samples(archive)], [1, 2])
            archive.write_bytes(archive.read_bytes()[:-6])
            missed = []
            frames = [row[0]["frame"] for row in read_samples(archive, on_truncated=missed.append)]
            self.assertEqual(missed, [archive])
            self.assertEqual(frames[-1], 2)
            archive.write_bytes(b"\x1f")
            self.assertEqual(
                [row[0]["frame"] for row in read_samples(archive, on_truncated=missed.append)], [2]
            )
            self.assertEqual(missed, [archive, archive])

    def test_partial_poll_timeout_does_not_end_owner_review(self):
        actor = MatchActor.__new__(MatchActor)
        actor.cancel, actor.events = threading.Event(), queue.Queue()
        actor._updates, actor._turn_id = lambda: None, "turn"
        actor._answers, actor._steer_id = set(), None
        # Exercise the installed transport, which wraps queue.Empty as TimeoutError.
        message = {"method": "review-ready"}
        timer = threading.Timer(.25, lambda: actor.events.put(message))
        timer.start()
        try:
            self.assertEqual(actor._next_event(time.monotonic() + 3), message)
        finally:
            timer.join()
        with self.assertRaises(queue.Empty):
            actor._next_event(time.monotonic() + .03)
        actor.events.put(None)
        with self.assertRaisesRegex(RuntimeError, "disconnect"):
            actor._next_event(time.monotonic() + 1)
        actor.cancel.set()
        with self.assertRaisesRegex(RuntimeError, "closing"):
            actor._next_event(time.monotonic() + 1)

    def test_thread_scope(self):
        a = MatchActor.__new__(MatchActor)
        a.level, a.model, a.logger = "low", "match-specific", None
        with swap.object(
            TerraTask, "rpc", return_value={"thread": {"id": "t"}, "model": "match-specific"}
        ) as called:
            a.rpc("thread/start", {})
            self.assertEqual(called.call_args.args[1]["model"], "match-specific")
            with self.assertRaises(RuntimeError):
                a.rpc("thread/resume", {"threadId": "else"})
        with (
            swap.object(TerraTask, "rpc", return_value={"thread": {"id": "t"}, "model": "default"}),
            self.assertRaises(RuntimeError),
        ):
            a.rpc("thread/start", {})

    def test_spatial_history_is_local_and_class_specific(self):
        h = SpatialHistory()
        h.add(
            "run1",
            1,
            [unit(x=11)],
            [unit("8", x=4, owner=1)],
            terrain=[{"kind": "water", "cell": {"x": 4, "y": 1}}],
        )
        h.add("run1", 2, [unit(x=12)], [])
        report = h.read()
        self.assertEqual(report["travelByType"], [[0, 0, 1, 0, "U", 1]])
        self.assertEqual(report["lastSeenOnly"][0][3], "unknown")
        self.assertFalse(report["observedTerrain"])
        with self.assertRaises(ValueError):
            h.add("run2", 3, [], [])

    def test_log_replay_preserves_absent_null_and_zero(self):
        a = {"a": {"b": 1, "c": 0}, "d": None, "e": False}
        b = {"a": {"c": None}, "e": True, "f": []}
        self.assertEqual(restore(a, patch(a, b)), b)
        s = sample(1)
        self.assertEqual(display(s.world)["mine"][0][-1], 1)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            log = SessionLog(path, snapshot)
            expected = []
            for i in range(202):
                current = sample(i)
                current.world["owned"][0]["cell"]["x"] = i
                log.sample(current)
                expected.append(snapshot(current.world))
            log.close()
            self.assertEqual([o for _, o in read_samples(path / "observations.jsonl.gz")], expected)

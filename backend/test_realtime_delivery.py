"""Regression checks using a tiny game with no RA2 rules."""

import json
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from game_loop import Loop, for_actor, parse_choice
from game_narration import Narration
from game_realtime import Runtime, Sample, atomic
from game_session_log import SessionLog, read_stream, restore_context, summarize
from game_timeline import CutTimeline
from game_turn import Turn
from ra2_campaign import CampaignTools


class Table:
    wake = frozenset({"change"})

    def __init__(self):
        self.started = threading.Event()

    def diff(self, *_):
        return []

    def execute(self, req, *args):
        self.started.set()
        return {"status": "submitted"}

    def visibility(self, sample):
        return sample.world.get("visible", [])

    def state(self, sample, previous):
        return sample.world

    def record(self, *_):
        pass


def frame(n=1, visible=("blue",), session="local"):
    return Sample(session, n, {"frame": n, "visible": list(visible)})


def eventually(check, seconds=2):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        result = check()
        if result:
            return result
        time.sleep(0.005)
    raise AssertionError("no expected event before timeout")


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.io = Table()
        self.log = SessionLog(self.root, lambda w: w)
        self.addCleanup(self.log.close)
        self.rt = Runtime(self.io, self.log)
        self.rt.publish(frame())
        self.addCleanup(self.rt.close)
        self.actor = SimpleNamespace(thread="only")
        self.loop = Loop(self.rt, self.actor, self.root, "intro", self.io, self.log)
        self.loop.step = 1

    def test_actions_not_behind_audio(self):
        done = threading.Event()

        def stalled(*_):
            done.set()
            self.assertIn("1.1", self.rt.by_id)

        self.loop.voice = SimpleNamespace(submit=stalled)
        self.loop.act(parse_choice('{"method":"pick","say":"蓝色！"}'), self.rt.latest, 0)
        self.assertTrue(done.is_set())

    def test_no_action_can_escape_a_failed_write_ahead_record(self):
        def faulty(*args):
            raise OSError("disk full")

        self.rt.log = faulty
        with self.assertRaises(OSError):
            self.rt.enqueue("1.1", {"method": "pick"}, self.rt.latest)
        self.rt.log = self.log
        self.assertFalse(self.rt.execute_one())
        self.assertEqual(self.rt.by_id, {})

    def test_torn_auxiliary_lines_do_not_replay_a_committed_action(self):
        tail = b'{"step":2,"text":"\xe9'
        for name, row in (
            ("inputs", {"input": {"step": 1}}),
            ("现场原话", {"step": 1, "text": "one"}),
            ("播报回执", {"step": 1, "started": 17, "text": "ok", "status": "played"}),
        ):
            (self.root / (name + ".jsonl")).write_bytes(json.dumps(row).encode() + b"\n" + tail)
        self.log("commits", {"step": 1, "decision": {"method": "pick"}, "kind": "commit"})
        self.log(
            "dispatch", {"key": "1.1", "status": "queued", "origin": 12, "request": {"method": "pick"}}
        )
        self.log("dispatch", {"key": "1.1", "status": "closed", "receipt": {"status": "submitted"}})
        with self.assertWarns(RuntimeWarning):
            restore_context(self.loop, read_stream(self.root, "dispatch"))
            voice = self.narrate()
        self.assertEqual([r["step"] for r in voice.context()["heard"]], [1])
        self.assertEqual(self.loop.extras[0]["recoveredReceipts"][0]["result"]["status"], "submitted")
        self.assertFalse(self.rt.by_id)
        with self.assertWarns(RuntimeWarning):
            self.log("现场原话", {"step": 3, "text": "later"})
            self.assertEqual([r["step"] for r in read_stream(self.root, "现场原话")], [1, 3])
        self.assertIn(tail, (self.root / "现场原话.jsonl").read_bytes())
        (self.root / "choices.jsonl").write_bytes(tail)
        with self.assertRaises(ValueError):
            read_stream(self.root, "choices")

    def test_completing_during_capture_does_not_disappear_from_the_turn(self):
        sample = self.rt.latest
        self.rt.enqueue("1.1", {"method": "pick"}, sample)

        def save(*_):
            self.assertTrue(self.rt.execute_one())

        self.loop.eyes = SimpleNamespace(save=save)
        first = json.loads(self.loop.compose(sample, 0)[0])
        self.assertEqual([r["id"] for r in first["outstanding"]], ["1.1"])
        self.loop.eyes = None
        later = json.loads(self.loop.compose(sample, 0)[0])
        self.assertEqual([r["id"] for r in later["waitingForObservation"]], ["1.1"])
        self.rt.publish(frame(2))
        self.loop.transition = lambda *_: {"observed": True}
        final = json.loads(self.loop.compose(self.rt.latest, 1)[0])
        self.assertEqual([r["id"] for r in final["outcomes"]], ["1.1"])

    def test_invalid_tag_does_not_switch_to_ordinary_fallback(self):
        for record in [
            '{"reaction":1,"method":"pick"}',
            '{"reaction":1,"say":"ok","commit":1}',
            '{"reaction":1,"say":"ok","method":"pick"}',
            '{"commit":1,"say":"hi"}',
            '{"commit":1,"method":"pick","say":"ok"}',
            '{"commit":1,"method":"pick","alien":null}',
        ]:
            with self.subTest(record=record), self.assertRaises(ValueError):
                Turn(1, parse_choice, lambda *_: self.fail("dispatch")).finish(record)
        self.assertEqual(
            Turn(1, parse_choice, None).finish('{"commit":1,"method":"pick"}')["method"], "pick"
        )
        self.assertEqual(Turn(1, parse_choice, None).finish('{"say":"yes","method":"pick"}')["say"], "yes")

    def test_turn_error_after_commit_is_not_a_noop_or_a_replay(self):
        def stream(request, paths, effort, emit):
            emit("a", '{"commit":1,"method":"pick"}\n')
            self.rt.execute_one()
            raise RuntimeError("turn failed")

        self.actor.stream = stream
        choice, release, spoken, warn = self.loop.decide(self.rt.latest, 0, "", [])
        self.assertTrue(warn)
        self.assertEqual(release[0][0].receipt["status"], "submitted")
        self.assertFalse(spoken)
        self.assertEqual(choice["method"], "pick")
        self.assertFalse(self.rt.pending)
        self.assertEqual(len(read_stream(self.root, "commits")), 1)
        self.loop.step = 2

        def reroute(request, paths, effort, emit):
            emit("a", '{"reaction":2,"say":"ok"}\n')
            raise RuntimeError("model rerouted")

        self.actor.stream = reroute
        with self.assertRaisesRegex(RuntimeError, "rerouted"):
            self.loop.decide(self.rt.latest, 0, "", [])

    def test_followup_must_not_pay_per_command_wait(self):
        answer = {"steps": [{"method": "jump"}, {"method": "turn"}]}
        self.rt.publish(frame(2))
        t = time.monotonic()
        self.loop.act(answer, frame(1), 0)
        self.assertLess(time.monotonic() - t, 0.25)
        self.assertEqual(len(self.loop.pending()), 2)

    def test_same_frame_receipt_under_two_clocks_and_log_trim(self):
        panel = [{"type": f"v{i}", "progress": i, "available": False, "price": 0} for i in range(40)]
        partial = {"status": "partial", "commandId": "a", "settled": [{"id": "a", "state": "rejected"}]}
        ok = {
            "status": "submitted",
            "commandId": "b",
            "settled": [{"id": "b", "state": "submitted"}],
            "events": [],
        }
        pkt = {
            "now": {"sidebar": panel, "mine": [["A", 1]]},
            "outcomes": [{"id": "1.1", "result": partial}, {"id": "1.2", "result": ok}],
        }
        wire = for_actor(pkt, CampaignTools.wire_state)
        t = wire["now"]["sidebar"]
        self.assertEqual([dict(zip(t["fields"], row, strict=True)) for row in t["rows"]], panel)
        self.assertIs(pkt["now"]["sidebar"], panel)
        self.assertEqual(wire["outcomes"][0]["result"], partial)
        self.assertNotIn("commandId", wire["outcomes"][1]["result"])
        self.assertEqual(ok["settled"][0]["id"], "b")
        for name, entry in (
            ("cycles", {"at": 10.0, "step": 1}),
            ("dispatch", {"key": "1.2", "status": "queued", "at": 10.2}),
            ("commits", {"kind": "commit", "step": 1, "at": 10.2}),
            ("decisions", {"step": 1, "phase": "play", "at": 10.7, "elapsed": 0.7, "ok": True}),
        ):
            self.log(name, entry)
        metrics = summarize(self.root)
        self.assertEqual(metrics["turnToQueueMs"]["median"], 200.0)
        self.assertEqual(metrics["queueBeforeAnswerMs"]["median"], 500.0)
        self.assertIsNone(metrics["nativeAckMs"])

    def test_camera_submission_and_confirmed_settle_are_distinct(self):
        from unittest.mock import Mock

        from ra2_realtime import Ra2

        a = Sample("box", 12, {"sessionId": "box", "frame": 12, "entities": [], "owned": []})
        driver = Ra2.__new__(Ra2)
        driver.actions = set()
        driver.writer = Mock()
        driver.check = Mock()
        driver.check.read.return_value = a.world
        for p, operation, status in (
            ({"cell": [2, 3]}, "pan", "submitted"),
            ({"x": 2, "y": 3, "settle": True}, "look", "confirmed"),
            ({"cell": [2, 3], "settle": True}, "look", "confirmed"),
        ):
            driver.writer.call.return_value = {"status": status}
            ret = driver.execute({"method": "look", "params": p}, a, a)
            driver.writer.call.assert_called_with("box", operation, {"cell": {"x": 2, "y": 3}})
            self.assertEqual(ret["status"], status)

    def test_first_sealed_action_reaches_writer_before_trailing_speech(self):
        head = '{"commit":1,"method":"pick"}'

        def stream(request, paths, effort, emit):
            emit("id", head)
            self.assertFalse(self.rt.by_id)
            emit("id", '\n{"say":"ok')
            self.assertTrue(self.rt.execute_one())
            self.assertEqual(self.loop.said, [])
            emit("id", '"}')
            return head + '\n{"say":"ok"}'

        self.actor.stream = stream
        sample = self.rt.latest
        choice, release, spoken, warning = self.loop.decide(sample, 0, "test", [])
        self.assertFalse(warning)
        self.rt.publish(frame(2))
        self.loop.act(choice, sample, 0, released=release, spoken=spoken)
        self.assertEqual(len(self.loop.said), 1)
        self.assertEqual(len(self.rt.by_id), 1)
        self.assertEqual(len(read_stream(self.root, "commits")), 1)
        self.assertFalse(self.rt.pending)

    def test_early_reaction_can_run_while_controller_is_deciding(self):
        head = '{"reaction":1,"say":"blue!","whileVisible":["blue"]}'

        def stream(request, paths, effort, emit):
            emit("id", head + "\n")
            self.assertEqual(len(self.loop.said), 1)
            self.assertFalse(self.rt.by_id)
            return head + '\n{"method":"pick"}'

        self.actor.stream = stream
        sample = self.rt.latest
        choice, release, spoken, warning = self.loop.decide(sample, 0, "test", [])
        self.assertFalse(warning)
        self.rt.publish(frame(2))
        self.loop.act(choice, sample, 0, released=release, spoken=spoken)
        self.assertEqual(len(self.loop.said), 1)
        self.assertEqual(len(self.rt.pending), 1)

    def test_malformed_tail_cannot_undo_or_replay_a_released_action(self):
        sent = []
        turn = Turn(12, parse_choice, lambda k, v: sent.append(v))
        line = '{"commit":12,"steps":[{"method":"pick"}]}'
        turn.feed("a", line + "\n")
        turn.feed("a", line + "\n")
        self.assertEqual(turn.finish(line + '\n{"method":"again"}'), sent[0])
        self.assertEqual(len(sent), 1)
        self.assertTrue(turn.warning)
        for invalid in [
            '{"commit":11,"method":"pick"}',
            '{"commit":12,"method":"pick","method":"again"}',
            '{"commit":12,"method":"pick","say":"bad"}',
            '{"method":"pick"}',
            '{"reaction":12,"method":"pick"}',
        ]:
            Turn(12, parse_choice, lambda k, v: sent.append(v)).feed("a", invalid + "\n")
        self.assertEqual(len(sent), 1)

    def test_broken_stream_keeps_the_command_with_its_receipt(self):
        def stream(request, paths, effort, emit):
            emit("a", '{"commit":1,"method":"pick"}\n')
            raise ValueError("connection recovered")

        self.actor.stream = stream
        choice, release, spoken, warn = self.loop.decide(self.rt.latest, 0, "", [])
        self.assertTrue(warn)
        self.assertEqual(len(release[0]), 1)
        self.assertFalse(spoken)
        self.assertEqual(choice["method"], "pick")
        self.assertEqual(list(self.rt.by_id), ["1.1"])

    def narrate(self, render=lambda line: b"voice"):
        voice = Narration(self.root, self.rt, self.io, render)
        self.addCleanup(voice.close)
        self.loop.voice = voice
        return voice

    def header(self):
        # A Windows reader may collide with os.replace between two complete
        # snapshots. Never mistake sharing denial for a withdrawn offer.
        for attempt in range(9):
            try:
                return json.loads((self.root / "播放现场.json").read_text("utf8"))
            except PermissionError:
                if attempt == 8:
                    raise
                time.sleep(0.006)

    def offer(self):
        try:
            return self.header().get("offer")
        except FileNotFoundError:
            return None

    def test_blocked_tts_and_archive_do_not_block_next_two_actions(self):
        tts, release, archive = threading.Event(), threading.Event(), threading.Event()

        def render(_):
            tts.set()
            release.wait(3)
            return b"a"

        def stalled():
            archive.set()
            release.wait(3)

        self.narrate(render)
        self.addCleanup(release.set)
        self.log.later(stalled)
        self.assertTrue(archive.wait(1))
        self.loop.speak({"say": "one"}, self.rt.latest)
        self.assertTrue(tts.wait(1))
        for step in (2, 3):
            self.loop.step = step
            initial = self.rt.latest
            self.rt.publish(frame(step))
            self.loop.act(parse_choice('{"method":"pick"}'), initial, len(self.rt.events))
            self.assertTrue(self.rt.execute_one())
            self.assertFalse(release.is_set())
        self.assertEqual(sorted(self.rt.by_id), ["2.1", "3.1"])
        release.set()
        self.assertEqual(eventually(self.offer)["text"], "one")

    def test_departure_during_tts_yields_review_not_a_false_spoken_line(self):
        started, release = threading.Event(), threading.Event()

        def render(_):
            started.set()
            release.wait(3)
            return b"ok"

        voice = self.narrate(render)
        self.addCleanup(release.set)
        self.loop.speak({"say": "blue", "whileVisible": ["blue"]}, self.rt.latest)
        self.assertTrue(started.wait(1))
        self.rt.publish(frame(2, ()))
        release.set()
        feedback = eventually(lambda: voice.context()["review"])
        self.assertEqual(feedback[0]["reason"], "left-view")
        packet = json.loads(self.loop.compose(self.rt.latest, 0)[0])
        self.assertEqual(packet["speechReview"][0]["missing"], ["blue"])
        self.assertNotIn("speechToAudience", packet)
        self.assertFalse(self.offer())
        voice.ack_review([1])
        eventually(lambda: not voice.context()["review"])

    def test_ready_but_unplayed_job_becomes_invalid_after_failed_receipt(self):
        voice = self.narrate()
        job = self.rt.enqueue("1.1", {"method": "pick"}, self.rt.latest)
        self.loop.speak({"say": "yes"}, self.rt.latest, [job])
        self.assertEqual(eventually(self.offer)["step"], 1)
        self.rt.cancel(["1.1"])
        note = eventually(lambda: voice.context()["review"])[0]
        self.assertEqual(note["receipts"][0]["status"], "not-sent")
        self.assertIsNone(self.offer())
        self.loop.step = 2
        self.loop.speak({"say": "it did not go through", "speechMode": "reflection"}, self.rt.latest, [job])
        self.assertEqual(eventually(self.offer)["step"], 2)
        self.assertFalse(voice.context()["heard"])

    def test_unspecified_subject_is_bound_to_originally_visible_target(self):
        voice = self.narrate()
        self.io.speech_subjects = CampaignTools.speech_subjects
        s = frame(1)
        s.world["entities"] = [{"id": "blue"}]
        job = self.rt.enqueue("1.1", {"method": "pick", "params": {"target": "blue"}}, self.rt.latest)
        self.rt.publish(frame(2, ()))
        self.loop.speak({"say": "blue"}, s, [job])
        note = eventually(lambda: voice.context()["review"])[0]
        self.assertEqual(note["missing"], ["blue"])
        self.assertFalse(self.offer())

    def test_priority_bypasses_stuck_normal_tts_but_not_an_active_line(self):
        started, release = threading.Event(), threading.Event()

        def render(text):
            if text == "slow":
                started.set()
                release.wait(3)
            return b"ok"

        voice = self.narrate(render)
        self.addCleanup(release.set)
        self.loop.speak({"say": "slow"}, self.rt.latest)
        self.assertTrue(started.wait(1))
        self.loop.step = 2
        self.loop.speak({"say": "new", "urgent": True}, self.rt.latest)
        offer = eventually(self.offer)
        self.assertEqual(offer["step"], 2)
        self.assertEqual(voice.context()["review"][0]["by"], 2)
        ack = {**offer, "status": "playing", "started": time.time(), "run": voice.run}
        atomic(self.root / "播报状态.json", ack)
        eventually(lambda: voice.context()["current"])
        self.loop.step = 3
        self.loop.speak({"say": "latest", "urgent": True}, self.rt.latest)
        eventually(lambda: voice.context()["pending"])
        self.assertFalse(self.offer())
        atomic(self.root / "播报状态.json", dict(ack, status="played"))
        self.assertEqual(eventually(self.offer)["step"], 3)
        eventually(lambda: voice.context()["heard"])
        self.assertEqual([r["step"] for r in voice.context()["heard"]], [2])
        release.set()

    def test_presentation_honours_end_and_allows_only_new_closing(self):
        voice = self.narrate()
        self.loop.speak({"say": "early"}, self.rt.latest)
        eventually(self.offer)
        self.rt.publish(Sample("local", 4, {"terminal": {"outcome": "done"}}))
        eventually(lambda: self.offer() is None)
        self.loop.step = 2
        self.loop.speak({"say": "finished"}, self.rt.latest, closing=True)
        voice.finish_recording(1)
        self.assertEqual(eventually(self.offer)["text"], "finished")

    def test_stale_unbound_scene_goes_to_author_for_review(self):
        voice = self.narrate()
        old = Sample("local", 1, {}, at=time.time() - 90)
        self.loop.speak({"say": "right now"}, old)
        eventually(lambda: voice.context()["review"] or self.offer(), 0.5)
        self.assertIsNone(self.offer())
        self.assertEqual(voice.context()["review"][0]["reason"], "scene-aged")
        self.loop.step = 2
        self.loop.speak({"say": "earlier", "speechMode": "reflection"}, old)
        self.assertEqual(eventually(self.offer)["text"], "earlier")

    def test_prepared_ticket_can_only_be_authorized_for_the_same_scene(self):
        voice = self.narrate()
        self.loop.speak({"say": "blue?", "whileVisible": ["blue"]}, self.rt.latest)
        eventually(self.offer)
        ticket = {"run": voice.run, "session": "local", "step": 1, "ticket": "a"}

        def approved():
            return self.header().get("ticket")

        atomic(self.root / "播报预检.json", ticket)
        self.assertEqual(eventually(approved), "a")
        self.rt.publish(frame(2, ()))
        atomic(self.root / "播报预检.json", dict(ticket, ticket="b"))
        eventually(lambda: voice.context()["review"])
        self.assertIsNone(approved())
        self.assertIsNone(self.offer())

    def test_event_anchor_rechecked_before_queued_speech_even_after_recent_decision(self):
        voice = self.narrate()
        self.rt.emit("hud", seen=time.time() - 2)
        self.loop.speak({"say": "look", "validForMs": 800, "eventIndex": 1}, self.rt.latest, cursor=1)
        held = eventually(lambda: voice.context()["review"])[0]
        self.assertEqual(held["eventIndex"], 1)
        self.assertGreaterEqual(held["ageMs"], 1900)
        self.assertFalse(self.offer())
        for bad in (0, -5, 1.2, True, "100"):
            with self.assertRaises(ValueError):
                parse_choice(json.dumps({"say": "x", "validForMs": bad}))

    def test_new_urgent_survives_stalled_urgent_synthesis(self):
        started, go = threading.Event(), threading.Event()

        def tts(text):
            if text == "first":
                started.set()
                go.wait(2)
            return b"ok"

        voice = self.narrate(tts)
        self.addCleanup(go.set)
        self.loop.speak({"say": "first", "urgent": True}, self.rt.latest)
        self.assertTrue(started.wait(1))
        self.loop.step = 2
        self.loop.speak({"say": "new", "urgent": True}, self.rt.latest)
        self.assertEqual(eventually(self.offer, 0.65)["text"], "new")
        go.set()
        self.assertIn("superseded", [n["reason"] for n in voice.context()["review"]])

    def test_final_line_waits_until_previous_playback_finishes_before_offering(self):
        voice = self.narrate()
        self.loop.speak({"say": "one"}, self.rt.latest)
        ack = dict(eventually(self.offer), run=voice.run, status="playing", started=time.time())
        atomic(self.root / "播报状态.json", ack)
        eventually(lambda: voice.context()["current"] and not self.offer())
        self.rt.publish(Sample("local", 4, {"terminal": {"outcome": "done"}}))
        self.loop.step = 2
        self.loop.speak({"say": "end"}, self.rt.latest, closing=True)
        eventually(lambda: (self.root / "现场配音" / "2.mp3").exists())
        self.assertFalse(voice.last_render.wait(0.08))
        atomic(self.root / "播报状态.json", dict(ack, status="played"))
        voice.finish_recording(1)
        self.assertEqual(self.offer()["step"], 2)

    def test_edited_clocks_never_relabel_what_viewers_heard(self):
        cut = CutTimeline(30, ((0, 60), (180, 300)))
        base = {"eventAt": 106.25, "started": 109, "status": "played"}
        result = cut.track(
            [
                dict(base, step=1),
                dict(base, step=2, scope="reflection"),
                dict(base, step=3, eventAt=102),
                dict(base, step=4, status="held"),
            ],
            100,
        )
        self.assertEqual([r["anchor"] for r in result[:2]], [2.25, 5.0])
        self.assertEqual(result[2]["reason"], "outside-cut")
        self.assertEqual(result[3]["reason"], "not-played")
        self.assertEqual(result[0]["liveAt"], 109)
        with self.assertRaises(ValueError):
            CutTimeline(30, ((0, 22), (15, 44)))

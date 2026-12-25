"""Campaign, skirmish and the resident service should never run different controllers."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import game_entry
import ra2_campaign
import ra2_skirmish
from game_adapter import Ra2Adapter
from game_director import GameDirector, GameStore
from game_realtime import Runtime, Sample
from game_rounds import GameRounds
from ra2_realtime import Ra2

TEAM = dict(front="fast", base="base", intel="eyes", strategy="slow", speaker="voice")


class EntryTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.channel = "test-" + uuid4().hex
        self.skill = self.root / "test-skill"
        (self.skill / "scripts").mkdir(parents=True)
        (self.skill / "scripts" / "ra2ctl.mts").touch()
        self.home = self.root / "home"
        local = self.home / "dsh-game-agent"
        local.mkdir(parents=True)
        self.profile = local / "realtime.json"
        self.store = GameStore(self.root / "local.sqlite3")
        self.profile.write_text(
            json.dumps(
                dict(
                    engine=game_entry.ENGINE,
                    digest=game_entry.verify()["digest"],
                    models=TEAM,
                    experience=str(self.store.path),
                    ocr=True,
                )
            ),
            "utf8",
        )
        self.model = SimpleNamespace(
            home=self.home,
            persona=self.root / "soul",
            decide=Mock(),
            classify=Mock(return_value={"kind": "command"}),
        )
        self.args = [
            "--skill",
            str(self.skill),
            "--channel",
            self.channel,
            "--persona",
            str(self.model.persona),
            "--viewer-home",
            str(self.home),
            "--output",
            str(self.root / "campaign"),
        ]

    def plugin(self):
        self.adapter = Ra2Adapter(self.skill, self.channel)
        self.addCleanup(self.adapter.claim.close)
        director = GameDirector(self.store, self.model, self.adapter)
        self.addCleanup(director.stop_event.set)
        self.adapter.observe = Mock(side_effect=AssertionError("old observation path"))
        self.adapter.execute = Mock(side_effect=AssertionError("old action path"))
        self.adapter.native_status = Mock(
            return_value=dict(runtime=dict(battlefield=dict(ready=True, sessionId="match-A")))
        )
        director.rounds = GameRounds(self.store, self.adapter)
        return director

    def test_same_core_models_and_isolated_guide(self):
        director = self.plugin()
        self.assertIs(ra2_skirmish.main, ra2_campaign.main)
        cases = (
            ra2_campaign.options(self.args + ["--brief", "real mission"]),
            ra2_skirmish.options(self.args, default_mode="skirmish"),
            director.realtime.arguments("match-A"),
        )
        self.assertEqual([a.mode for a in cases], ["campaign", "skirmish", "skirmish"])
        for args in cases:
            self.assertTrue(args.ocr)
            self.assertFalse(args.guide)
            self.assertEqual(ra2_campaign.crew_routing(args), TEAM)
            self.assertEqual(args.experience, self.store.path)
            self.assertEqual(game_entry.verify(args.expected_digest), director.realtime.build)
        custom = ra2_campaign.options(self.args + ["--brief", "x", "--model", "my-actor"])
        self.assertFalse(custom.crew)
        self.assertEqual(custom.model, "my-actor")
        from_profile = ra2_campaign.options(self.args + ["--brief", "mission", "--event-driven"])
        self.assertTrue(from_profile.event_driven and from_profile.crew)
        self.assertEqual(ra2_campaign.crew_routing(from_profile), TEAM)

    def test_camera_switches_and_profile_are_shared_across_all_entries(self):
        profile = json.loads(self.profile.read_text("utf8"))
        director = self.plugin()
        self.assertFalse(director.realtime.arguments("match-A").no_auto_camera)
        self.profile.write_text(json.dumps(dict(profile, autoCamera=False)), "utf8")
        self.assertTrue(director.realtime.arguments("match-A").no_auto_camera)
        for mode in ("campaign", "skirmish"):
            flags = self.args + ["--mode", mode, "--brief", "basic"]
            self.assertTrue(ra2_campaign.options(flags).no_auto_camera)
            self.assertFalse(ra2_campaign.options(flags + ["--auto-camera"]).no_auto_camera)
            self.assertTrue(ra2_campaign.options(flags + ["--no-auto-camera"]).no_auto_camera)
        self.profile.write_text(json.dumps(dict(profile, autoCamera="false")), "utf8")
        with self.assertRaisesRegex(ValueError, "autoCamera"):
            director.realtime.arguments("match-A")

    def test_shared_play_check_is_read_only_and_rejects_conflicting_modes(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        import ra2_play

        with patch.object(ra2_campaign, "run_owned", side_effect=AssertionError("started a game")):
            for mode in ("campaign", "skirmish"):
                flags = self.args + ["--mode", mode, "--check", "--no-auto-camera"]
                if mode == "campaign":
                    flags += ["--brief", "test-only brief"]
                output = StringIO()
                with redirect_stdout(output):
                    ra2_play.cli(flags)
                info = json.loads(output.getvalue())
                self.assertEqual(info["mode"], mode)
                self.assertEqual(info["digest"], game_entry.verify()["digest"])
                self.assertFalse(info["launch"] or info["autoCamera"])
                self.assertEqual(info["models"], TEAM)
                self.assertFalse((self.root / "campaign").exists())
            for invalid in ([], ["--mode", "campaign"],
                            ["--mode", "skirmish", "--require-study"],
                            ["--mode", "campaign", "--mode", "skirmish"],
                            ["--mode", "skirmish", "--auto-camera", "--no-auto-camera"]):
                with self.assertRaises(SystemExit), redirect_stderr(StringIO()):
                    ra2_play.cli(self.args + ["--check", *invalid])
        output_dir = self.root / "campaign"
        output_dir.mkdir()
        game_entry.bind_mode(output_dir, "skirmish", channel="different")
        with self.assertRaisesRegex(RuntimeError, "channel"):
            ra2_play.cli(self.args + ["--check", "--mode", "skirmish"])

    def test_check_does_not_approve_unresolved_receipts_or_changed_roles(self):
        import ra2_play

        target = self.root / "campaign"
        target.mkdir()
        flags = [*self.args, "--mode", "skirmish", "--check"]
        (target / "dispatch.jsonl").write_text('{"key":"1.1","status":"checking"}\n', "utf8")
        with self.assertRaisesRegex(RuntimeError, "original receipts"):
            ra2_play.cli(flags)
        (target / "dispatch.jsonl").write_text("", "utf8")
        game_entry.bind_mode(target, "skirmish", "S", channel=self.channel)
        model = target / "model-binding.json"
        model.write_text(json.dumps({"session": "S", "requested": "different"}), "utf8")
        with self.assertRaisesRegex(RuntimeError, "Different model"):
            ra2_play.cli(flags)
        model.write_text(json.dumps({"session": "S", "requested": "fast", "guideEnabled": True}), "utf8")
        with self.assertRaisesRegex(RuntimeError, "web access"):
            ra2_play.cli(flags)
        model.write_text(json.dumps({"session": "other", "requested": "fast"}), "utf8")
        with self.assertRaisesRegex(RuntimeError, "session"):
            ra2_play.cli(flags)
        self.assertEqual({p.name for p in target.iterdir()},
                         {"dispatch.jsonl", "model-binding.json", "match-mode.json"})

    def test_shared_play_dispatches_one_selected_mode_to_same_controller(self):
        import ra2_play

        for mode in ("campaign", "skirmish"):
            with patch.object(ra2_campaign, "run_owned") as run:
                ra2_play.cli(self.args + ["--mode", mode, "--brief", "test"])
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0].mode, mode)

    def test_new_game_modules_from_an_older_backend_are_rejected(self):
        for name in ("ra2_viewer", "game_senses", "game_tactical_memory", "ra2_tactical_memory"):
            with patch.dict(sys.modules, {name: SimpleNamespace(__file__=str(self.root / (name + ".py")))}):
                with self.assertRaisesRegex(RuntimeError, "Mixed game backends"):
                    game_entry.verify()

    def test_offline_evidence_never_enables_a_missing_role_or_chooses_a_model(self):
        from contextlib import redirect_stderr
        from io import StringIO

        path = self.root / "offline.json"
        args = self.args + ["--brief", "x", "--local-benchmark", str(path)]
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            ra2_campaign.options(args)
        args += ["--event-driven", "--local-advice-port", "58123", "--local-delegation"]
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            ra2_campaign.options(args)
        args += ["--local-model-id", "advisor-a"]
        for mode in ("campaign", "skirmish"):
            cfg = ra2_campaign.options(args, default_mode=mode)
            self.assertEqual((cfg.local_benchmark, cfg.local_model_id, cfg.mode), (path, "advisor-a", mode))
            self.assertEqual(ra2_campaign.crew_routing(cfg), TEAM)
            self.assertFalse(path.exists())

    def test_resume_retains_no_authority_or_numbers_from_an_earlier_model(self):
        self.assertFalse(ra2_campaign.offline_reset(self.root, "same", "other", None))
        archive = self.root / "cooperation.jsonl"
        archive.write_text(json.dumps(dict(session="same", status="offline",
                                           evidence={"label": "old", "scores": {"wait": [7, 11]}}))+"\n")
        self.assertFalse(ra2_campaign.offline_reset(self.root, "unrelated", "new", None))
        for enabled in (None, "other"):
            empty = ra2_campaign.offline_reset(self.root, "same", enabled, None)
            self.assertIn("已失效", empty)
            self.assertIn("无有效离线统计", empty)
            self.assertNotIn("old", empty)
            self.assertNotIn("7/11", empty)
        current = ra2_campaign.offline_reset(self.root, "same", "new", {"source": "a"*64})
        self.assertIn("重新提供", current)
        self.assertIn(game_entry.LOADED_DIGEST[:12], current)
        self.assertIn("new", current)

    def test_no_mixing_old_modules_digests_or_session_modes(self):
        for name in ("ra2_crew", "game_supply", "game_principles", "game_ballot_replay", "game_formation",
                     "game_operations", "ra2_operations"):
            with patch.dict(sys.modules, {name: SimpleNamespace(__file__=str(self.root / (name + ".py")))}):
                with self.assertRaisesRegex(RuntimeError, "Mixed game backends"):
                    game_entry.verify()
        args = ra2_campaign.options(self.args + ["--brief", "x"])
        args.expected_digest = "outdated"
        with self.assertRaisesRegex(RuntimeError, "backend changed"):
            ra2_campaign.main(args)
        self.assertFalse(args.output.exists())
        game_entry.bind_mode(self.root, "skirmish", "A")
        for mode, key in (("campaign", "A"), ("skirmish", "B")):
            with self.assertRaisesRegex(RuntimeError, "mode or session"):
                game_entry.bind_mode(self.root, mode, key)

    def test_next_game_requires_valid_build_and_resolved_original_receipt(self):
        director = self.plugin()
        director.set_enabled(True)
        rounds = director.rounds
        rounds.configure(True)
        rounds.clock = lambda: 100
        self.adapter.next_battle = Mock(return_value={})
        self.adapter.native_status.return_value = {
            "features": ["replay-native-settings-v1"],
            "runtime": {
                "battleResult": {"source": "native-game-loop", "outcome": "victory", "sessionId": "match-A"}
            },
        }
        rt = director.realtime
        rt.run_once()
        rounds.clock = lambda: 117
        with patch.object(game_entry, "LOADED_DIGEST", "replaced"):
            with self.assertRaisesRegex(RuntimeError, "changed"):
                rt.run_once()
        root = rt.arguments("match-A").output
        root.mkdir(parents=True, exist_ok=True)
        journal = root / "dispatch.jsonl"
        journal.write_text('{"key":"1.1","status":"checking"}\n', "utf8")
        with self.assertRaisesRegex(RuntimeError, "original receipts"):
            rt.run_once()
        self.adapter.next_battle.assert_not_called()
        with journal.open("a", encoding="utf8") as f:
            f.write('{"key":"1.1","status":"closed","receipt":{"status":"submitted"}}\n')
        director.stop_event.set()
        rounds.poll(director)
        self.adapter.next_battle.assert_not_called()
        director.stop_event.clear()
        with patch.object(rt, "verify_restart", side_effect=lambda session: rounds.configure(False)):
            rt.run_once()
        self.adapter.next_battle.assert_not_called()
        rounds.configure(True)
        rt.run_once()
        rt.run_once()
        self.adapter.next_battle.assert_called_once()

    def test_live_modules_cannot_impersonate_new_build(self):
        d = self.plugin()
        with patch.object(game_entry, "LOADED_DIGEST", "abc"):
            with self.assertRaisesRegex(RuntimeError, "running process"):
                d.realtime.arguments("session")
        d.realtime.build = {**d.realtime.build, "digest": "from another release"}
        with self.assertRaisesRegex(RuntimeError, "Loaded game backend"):
            d.realtime.arguments("session")

    def test_same_session_label_different_channels_do_not_resume_each_other(self):
        d = self.plugin()
        a = d.realtime.arguments("overlap")
        with patch.object(self.adapter, "channel", "B"):
            b = d.realtime.arguments("overlap")
        self.assertNotEqual(a.output, b.output)
        game_entry.bind_mode(self.root, "campaign", "s", channel="A")
        with self.assertRaisesRegex(RuntimeError, "channel"):
            game_entry.bind_mode(self.root, "campaign", "s", channel="B")

    def test_resume_keeps_prior_routing_and_experience(self):
        root = self.root / "campaign"
        root.mkdir()
        (root / "战役经验.sqlite3").touch()
        (root / "game-roles.json").write_text(
            json.dumps(dict(player="original", planner=None, guideEnabled=False))
        )
        args = ra2_campaign.options(self.args + ["--brief", "same"])
        self.assertEqual(args.model, "original")
        self.assertFalse(args.crew)
        self.assertIsNone(args.experience)

    def test_single_owner_pause_and_no_fallback(self):
        d = self.plugin()
        ctl = d.realtime
        with patch("ra2_live.main") as start:
            ctl.run_once()
            start.assert_not_called()
            d.set_enabled(True)
            ctl.run_once()
            start.assert_called_once()
            self.assertIs(start.call_args.args[0].host, ctl)
            self.assertEqual(self.adapter.native_status.call_count, 1)
            with self.assertRaisesRegex(ValueError, "频道"):
                Ra2Adapter(self.skill, self.channel)
            with patch("ra2_realtime.Writer"):
                driver = Ra2(
                    ctl.root,
                    self.skill,
                    self.channel,
                    15180,
                    Mock(),
                    expected_session="match-A",
                    adapter=self.adapter,
                )
                driver.close()
                self.assertFalse(self.adapter.claim.closed)
            rt = Runtime(Mock(), Mock())
            self.assertTrue(ctl.attach(rt))
            with self.assertRaisesRegex(RuntimeError, "already running"):
                ctl.attach(rt)
            d.tick()
            self.adapter.observe.assert_not_called()
            self.model.decide.assert_not_called()
            d.set_enabled(False)
            self.assertTrue(rt.end.is_set())
            ctl.detach(rt)
            d.set_enabled(True)
            self.assertFalse(ctl.attach(Runtime(Mock(), Mock())))

    def test_classified_command_wakes_roles_only_for_its_current_match(self):
        d = self.plugin()
        d.set_enabled(True)
        with patch("ra2_live.main"):
            d.realtime.run_once()
        rt = Runtime(Mock(diff=Mock(return_value=[]), travel=None), Mock())
        s = Sample("match-A", 23, {})
        self.assertTrue(d.realtime.attach(rt))
        rt.publish(s)
        old = rt.enqueue("1.1", {"method": "act"}, s)
        d.submit("x", "a real command", "message-A")
        d.tick()
        self.assertEqual(old.receipt["status"], "not-sent")
        self.assertEqual(
            [e["message"]["id"] for e in rt.events if e["kind"] == "viewer-command"], ["message-A"]
        )
        self.assertIsNone(d.submit("x", "a real command", "message-A"))
        self.assertFalse(d.realtime.accept(dict(id="other", match="match-B")))
        self.model.decide.assert_not_called()
        self.adapter.execute.assert_not_called()
        with self.assertRaisesRegex(ValueError, "viewer command"):
            rt.enqueue("2.1", {"method": "act"}, s, observed_cursor=0)
        self.assertFalse(rt.pending)

    def test_queued_viewer_command_cannot_cross_same_match_pause(self):
        d = self.plugin()

        def start():
            d.set_enabled(True)
            with patch("ra2_live.main"):
                d.realtime.run_once()
            rt = Runtime(Mock(diff=Mock(return_value=[]), travel=None), Mock())
            self.assertTrue(d.realtime.attach(rt))
            rt.publish(Sample("match-A", 22, {}))
            return rt

        old = start()

        def classify(_):
            d.set_enabled(False)
            d.realtime.detach(old)
            new = start()
            new.enqueue("1.1", {"method": "act"}, new.latest)
            return {"kind": "command"}

        self.model.classify.side_effect = classify
        d.submit("x", "command", "c")
        d.tick()
        self.assertTrue(d.enabled)
        self.assertEqual(len(d.realtime.rt.pending), 1)
        self.assertFalse(d.realtime.rt.events)
        self.assertEqual(d.replies[-1]["kind"], "cancelled")

    def test_live_chat_leaves_decisions_and_action_queue_alone(self):
        d = self.plugin()
        d.set_enabled(True)
        with patch("ra2_live.main"):
            d.realtime.run_once()
        rt = Runtime(Mock(diff=Mock(return_value=[]), travel=None), Mock())
        self.assertTrue(d.realtime.attach(rt))
        s = Sample("match-A", 25, {"frame": 25})
        rt.publish(s)
        old = rt.enqueue("1.1", {"method": "act"}, s)
        self.model.classify.return_value = {"kind": "chat"}
        d.submit("x", "hi", "b")
        d.tick()
        self.assertEqual(list(rt.pending), [old])
        self.assertFalse(rt.events)
        self.assertEqual(d.reply_jobs.qsize(), 1)
        self.assertTrue(d.enabled)
        self.model.decide.assert_not_called()
        self.adapter.observe.assert_not_called()

    def test_verified_observation_written_once_and_ambiguous_work_excluded(self):
        driver = Mock(diff=Mock(return_value=[]), travel=None, actions=set(), adapter=None)
        tools = ra2_campaign.CampaignTools(driver, self.store, False, self.root)
        rt = Runtime(driver, Mock())
        rt.on_observed = tools.record_observation

        def world(k):
            return Sample("match-A", k, dict(sessionId="match-A", frame=k))

        rt.publish(world(1))
        for n, status in enumerate(("not-sent", "rejected", "submitted")):
            driver.execute_until.return_value = {"status": status, "checkedFrame": 4}
            rt.enqueue(f"{n + 1}.1", {"method": "act", "params": {}}, rt.latest)
            rt.execute_one()
        rt.publish(world(4))
        self.assertEqual(self.store.events(), [])
        rt.publish(world(5))
        rt.publish(world(6))
        tools.record_observation(rt.by_id["3.1"], world(6))
        [step] = self.store.events()
        self.assertEqual(
            (step["kind"], step["data"]["actionId"], step["data"]["after"]["frame"]), ("step", "3.1", 5)
        )
        self.assertEqual(step["data"]["receipt"]["status"], "submitted")
        self.assertTrue(self.store.learn("test", [step["id"]]))

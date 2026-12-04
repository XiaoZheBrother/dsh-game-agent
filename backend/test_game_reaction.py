import json
import unittest
from game_reaction import ChoiceResult, GameReaction


class ReactionTests(unittest.TestCase):
    def test_empty_speech_can_be_confirmed_without_speaking_private_text(self):
        for confirmed in ("", "我想再听听。"):
            replies = iter([{"floor":"speak", "say":"", "audience":"未经确认的旧文字"},
                            {"say":confirmed}])
            session = GameReaction(lambda _: next(replies))
            heard = []
            session.step({"line":"真的？"}, [], None, heard.append)
            self.assertEqual(heard, [confirmed] if confirmed else [])
            self.assertEqual(session.events[-1]["type"], "player_speech" if confirmed else "speech_confirmation")

    def test_action_turn_can_continue_silently_or_speak_without_floor_metadata(self):
        answers = iter([{}, {"say":"Wait, that was yours?"}, {"floor":"listen","say":"unused"}])
        session = GameReaction(lambda _: next(answers))
        spoken = []
        for line in ("A photo falls out.", "I lost it.", "Thanks."):
            session.step({"line":line}, [], None, spoken.append)
        self.assertEqual(spoken, ["Wait, that was yours?"])
        self.assertEqual([e["value"] for e in session.events if e["type"] == "floor"],
                         ["listen", "speak", "listen"])

    def test_freeform_wait_does_not_suppress_the_response_it_was_waiting_for(self):
        session = GameReaction(lambda _: {"wait_for":"when someone notices the photo"})
        session.step({"line":"A photo falls out."}, [], None, self.fail)
        prompts = []
        resumed = GameReaction(lambda prompt: prompts.append(prompt) or {"say":"Yours?"}, session.events)
        heard = []
        resumed.step({"speaker":"clerk","line":"My photo!"}, [], None, heard.append)
        self.assertEqual(heard, ["Yours?"])
        self.assertEqual(json.loads(prompts[0].splitlines()[-1])["wait_intent"],
                         "when someone notices the photo")

    def test_restore_legacy_wait_prose_keeps_receipt_and_reopens_floor(self):
        history = [{"type":"game_screen","id":0,"data":{"speaker":"clerk","line":"Hello"}},
                   {"type":"floor","value":"listen","wait_for":"when the owner identifies the photo"}]
        requests = []
        g = GameReaction(lambda q: requests.append(q) or {}, history)
        self.assertEqual(g.events[-1], history[-1])
        g.step({"speaker":"clerk","line":"My photo!"}, [], None, self.fail)
        self.assertEqual(json.loads(requests[0].splitlines()[-1])["wait_intent"], history[-1]["wait_for"])

    def test_wait_for_other_then_decide_after_observing(self):
        prompts = []
        responses = iter([
            {"action":"open", "floor":{"value":"listen","wait_for":"other"}, "guess":"someone is hiding"},

            {"floor":"speak","say":"It's empty."},
            {"floor":"listen","evidence":{"id":1,"quote":"someone is hiding"}},
        ])
        def infer(prompt):
            prompts.append(prompt)
            return next(responses)
        session = GameReaction(infer)
        speech = []
        session.step({"line":"closed"}, ["open"], lambda _: {"speaker_role":"player","line":"Hello?"}, speech.append)
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("Hello?", prompts[0])
        session.step({"speaker_role":"other","line":"Empty."}, [], None, speech.append)
        self.assertIn("Empty.", prompts[1])
        session.step({"line":"next"}, [], None, speech.append)
        self.assertEqual(speech, ["It's empty."])
        self.assertFalse(any(e["type"]=="source_quote" for e in session.events))
        self.assertIn({"type":"thought","channel":"private","status":"unconfirmed","text":"someone is hiding"}, session.events)

    def test_wait_interrupted_by_ending_and_exact_quote(self):
        plans = iter([{"floor":"listen","wait_for":"other"}, {"floor":"listen","evidence":{"id":0,"quote":"closed"}}])
        session = GameReaction(lambda _: next(plans))
        session.step({"line":"door closed"}, [], None, self.fail)
        session.step({"end":"done"}, [], None, self.fail)
        self.assertEqual(session.events[-2], {"type":"source_quote","source":0,"quote":"closed"})

    def test_immediate_speech_and_failed_action(self):
        actions = []
        def fail(action):
            actions.append(action)
            raise RuntimeError("not sent")
        plans = iter([{"floor":"speak","action":"try","say":"Here goes"}])
        session = GameReaction(lambda _: next(plans))
        with self.assertRaises(RuntimeError):
            session.step({"line":"ready"}, ["try"], fail, actions.append)
        self.assertEqual(actions, ["Here goes","try"])
        self.assertFalse(any(e["type"]=="action" for e in session.events))
    def test_private_thought_is_not_a_script_or_a_quote_source(self):
        calls = []
        def infer(_):
            calls.append(1)
            return {"floor":"speak","guess":"secret","intent":"explain in full","say":"[[0|Hello]]!"}
        session = GameReaction(infer)
        speech = []
        session.step({"line":"Hello there"}, [], None, speech.append)
        self.assertEqual(speech, ["Hello!"])
        self.assertEqual(len(calls), 1)
        session.infer = lambda _: {"floor":"speak","say":"[[0|secret]]"}
        session.step({"line":"new"}, [], None, speech.append)
        self.assertFalse(session.events[-1]["spoken"])
        self.assertEqual(speech, ["Hello!"])

    def test_public_field_alias_is_audible_and_thought_alone_is_never_spoken(self):
        plans = iter([{"floor":"speak","player_speech":"Wait a second."},
                      {"floor":"speak","guess":"maybe she meant something else"}])
        session = GameReaction(lambda _: next(plans))
        spoken = []
        session.step({"line":"Hi"}, [], None, spoken.append)
        with self.assertRaises(ValueError):
            session.step({"line":"Bye"}, [], None, spoken.append)
        self.assertEqual(spoken, ["Wait a second."])

    def test_shared_viewpoint_and_separate_listeners_survive_restore(self):
        old = [{"type":"player_speech","text":"Hello"},
               {"type":"game_screen","id":1,"data":{"speaker_role":"player","line":"Hello"}}]
        session = GameReaction(lambda _: {"floor":"listen"}, old, viewpoint="captain")
        session.observe({"speaker_role":"player", "line_channel":"scene_dialogue",
                         "addressees":["crew"], "line":"Hello", "options":["Leave"]})
        session.observe({"speaker_role":"player", "line_channel":"private",
                         "addressees":["crew"], "line":"I wonder"})
        self.assertEqual(session.events[0]["channel"], "audience")
        self.assertEqual(session.events[1]["data"]["line_channel"], "unknown")
        self.assertEqual(session.events[2]["data"]["addressees"], ["crew"])
        self.assertEqual(session.events[3]["data"]["addressees"], [])
        self.assertNotIn("line_channel", old[1]["data"])

    def test_structured_audience_speech_and_exact_button(self):
        answer = {"floor": {"value": "speak"}, "action": {"value": "Answer"},
                  "speech": {"channel": "audience", "text": "Here goes."}}
        session = GameReaction(lambda _: answer)
        spoken = []
        session.step({"line": "Ready?"}, ["Answer"], lambda _: {"options": ["Next"]}, spoken.append)
        self.assertEqual(spoken, ["Here goes."])
        answer["speech"]["channel"] = "private"
        with self.assertRaises(ValueError):
            session.step({"line": "Next"}, [], None, spoken.append)
        self.assertEqual(spoken, ["Here goes."])

    def test_choice_receipt_after_execution_reaches_next_decision(self):
        for result in (ChoiceResult({"end": "done"}, "dialogue", "pilot", ("navigator",), "Stay"),
                       ChoiceResult({"end": "done"}, "action")):
            prompts = []
            answers = iter([{"floor":"speak", "say":"Maybe.", "action":"OK"}, {"floor":"listen"}])
            def infer(prompt):
                prompts.append(prompt)
                return next(answers)
            session = GameReaction(infer)
            session.step({}, ["OK", "Leave"], lambda _: result, lambda _: None)
            receipt = next(e for e in session.events if e["type"] == "action")
            self.assertEqual(receipt["source"], 0)
            self.assertNotIn('"kind": "dialogue"', prompts[0])
            self.assertIn('"channel": "audience"', prompts[1])
            self.assertEqual(receipt["kind"], result.kind)
            if result.kind == "dialogue":
                self.assertEqual((receipt["speaker"],receipt["addressees"],receipt["line"]),
                                 ("pilot", ["navigator"], "Stay"))
                self.assertIn('"line": "Stay"', prompts[1])
            else:
                self.assertNotIn("line", receipt)
                self.assertNotIn("addressees", receipt)

    def test_pre_speech_comparison_and_selective_check(self):
        import json
        requests = []
        answers = iter([{"floor":"speak","say":"Maybe a pilot."},
                        {"floor":"listen"},
                        {"floor":"speak","say":"The pilot left.","plot_claims":["The pilot left."]},
                        {"edits":[{"original":"The pilot","replacement":"Someone"}],"reason":"identity uncertain"}])
        def infer(prompt):
            requests.append(json.loads(prompt.splitlines()[-1]))
            return next(answers)
        session = GameReaction(infer)
        spoken = []
        for line in ("Hello", "A footstep", "A door closes"):
            session.step({"line":line}, [], None, spoken.append)
        comparison = requests[2]["comparison"]
        timeline = requests[2]["history"]
        self.assertEqual(timeline[comparison["last_audience_position"]]["text"], "Maybe a pilot.")
        self.assertEqual([timeline[i]["data"]["line"] for i in comparison["new_game_positions"]],
                         ["A footstep", "A door closes"])
        self.assertEqual(requests[3]["draft"], "The pilot left.")
        self.assertEqual(spoken, ["Maybe a pilot.","Someone left."])

    def test_fact_check_changes_only_original_spans_and_keeps_reason_private(self):
        from game_reaction import apply_fact_edits
        with self.assertRaises(ValueError):
            apply_fact_edits("Hello.", {"keep":True, "silent":True})
        text = "We saw a captain and a pilot. I miss them."
        edits = [{"original":"a pilot","replacement":"a captain"},
                 {"original":"a captain","replacement":"a visitor"}]
        self.assertEqual(apply_fact_edits(text, {"edits":edits,"reason":"internal"}),
                         "We saw a visitor and a captain. I miss them.")
        for invalid in ([{"original":"We","replacement":"I"},{"original":"We saw","replacement":""}],
                        [{"original":" a ","replacement":" " }]):
            with self.assertRaises(ValueError):
                apply_fact_edits(text, {"edits":invalid})

    def test_invalid_review_cannot_block_game_action_or_send_internal_reason(self):
        decisions = iter([{"floor":"speak","action":"Enter","say":"Hello.","plot_claims":["arrival"]},
                          {"edits":[]},{"say":"I am checking facts."}])
        g = GameReaction(lambda _:next(decisions))
        moves, spoken = [], []
        def execute(action):
            moves.append(action)
            return {"options":["Continue"]}
        g.step({"line":"A door"}, ["Enter"], execute, spoken.append)
        self.assertEqual((moves,spoken), (["Enter"],[]))
        self.assertEqual(sum(e["type"]=="fact_review_rejected" for e in g.events),2)

    def test_waiting_updates_read_position_without_fabricating_speech(self):
        g = GameReaction(lambda _: {"floor":"listen","wait_for":"host"})
        g.step({"line":"A question","speaker":"host"}, [], None, self.fail)
        g.step({"line":"I accept","speaker":"player"}, [], None, self.fail)
        g.observe({"line":"Welcome!","speaker":"host"})
        ctx = GameReaction(g.infer, g.events).decision_context()
        history = ctx["history"]
        self.assertEqual(history[ctx["current_screen_position"]]["data"]["line"], "Welcome!")
        self.assertEqual(history[ctx["last_acknowledged_screen_position"]]["data"]["line"], "I accept")
        self.assertIsNone(ctx["comparison"]["last_audience_position"])

    def test_unsent_scene_reply_requires_an_audience_decision(self):
        for revision, expected in [({}, []), ({"audience_text":"I wish I could ask."}, ["I wish I could ask."])]:
            answers = iter([{"say":"You heard me?", "channel":"scene_dialogue"}, revision])
            g = GameReaction(lambda _:next(answers))
            spoken = []
            g.step({"line":"The character sits down."}, [], None, spoken.append)
            self.assertEqual(spoken, expected)
            self.assertFalse(any(e["type"] == "action" for e in g.events))

    def test_live_player_can_read_an_older_line_without_performing_a_draft_action(self):
        history = [{"type":"player_speech","text":"Earlier remark."},
                   {"type":"player_speech","text":"I just said this."}]
        answers = iter([{"read_speech":[0, 0, -1, True], "say":"premature"},
                        {"say":"Ready."}])
        inputs = []
        def infer(prompt):
            inputs.append(json.loads(prompt.splitlines()[-1]))
            return next(answers)
        g = GameReaction(infer, history)
        spoken = []
        g.step({"line":"Did you say that?"}, [], None, spoken.append)
        self.assertEqual(inputs[0]["history"][0]["archived_at"], 0)
        self.assertNotIn("text", inputs[0]["history"][0])
        self.assertEqual(inputs[0]["history"][1]["text"], history[1]["text"])
        self.assertEqual(inputs[1]["history"][0]["text"], history[0]["text"])
        self.assertEqual(spoken, ["Ready."])
        self.assertEqual(g.events[0]["text"], history[0]["text"])

    def test_repeat_remains_the_players_choice_on_the_new_screen(self):
        for explicit in (False, True):
            prompts = []
            answers = iter([{"say":"Wait!"}, {"say":"Wait!"}, {"repeat":explicit}])
            def infer(prompt):
                prompts.append(json.loads(prompt.splitlines()[-1]))
                return next(answers)
            g = GameReaction(infer)
            spoken = []
            for line in ("One step.", "Another step."):
                g.step({"line":line}, [], None, spoken.append)
            visible = [e for e in prompts[-1]["history"] if e.get("currently_visible")]
            self.assertEqual([e["data"]["line"] for e in visible], ["Another step."])
            self.assertEqual(spoken, ["Wait!"] * (1 + explicit))

    def test_ending_note_quote_resolves_from_its_own_source_only(self):
        for ref, expected in [("note:0|try again", ["try again"]), ("note:3|try again", []),
                              ("note:0|I wanted to win", []), ("0|try again", [])]:
            answers = iter([{"floor":"listen","save_for_after_play":"try again"},
                            {"floor":"listen"}, {"floor":"speak","say":"[[" + ref + "]]"}, {"say":""}])
            session = GameReaction(lambda _: next(answers))
            spoken = []
            session.step({"line":"hello"}, [], None, spoken.append)
            session.step({"end":"finished"}, [], None, spoken.append)
            session.reflect(spoken.append)
            self.assertEqual(spoken, expected)

    def test_optional_ending_note_survives_restore_and_never_auto_speaks(self):
        g = GameReaction(lambda _: {"floor":"listen","save_for_after_play":"A hunch about doors."})
        g.step({"line":"Open?"}, [], None, self.fail)
        self.assertNotIn("A hunch about doors.", json.dumps(g.decision_context()))
        g = GameReaction(lambda _: {"floor":"listen"}, g.events)
        g.step({"end":"Home"}, [], None, self.fail)
        self.assertNotIn("after_play_notes", g.decision_context())
        prompts = []
        g.infer = lambda prompt: prompts.append(prompt) or {"floor":"listen"}
        g.reflect(self.fail)
        note, = json.loads(prompts[0].splitlines()[-1])["after_play_notes"]
        self.assertNotIn("after_play_notes", g.decision_context())
        self.assertEqual((note["text"], note["source"], note["channel"]), ("A hunch about doors.", 0, "private"))

    def test_current_observation_has_one_copy_and_undelivered_text_stays_in_audit(self):
        g = GameReaction(lambda _: {})
        g.observe({"chapter":"bridge","line":"The lantern goes out."})
        g.restore({"type":"speech_edit","draft":"I won.","selected":""})
        ctx = g.decision_context()
        self.assertEqual(ctx["scene_context"]["current_observations"], [0])
        self.assertEqual(json.dumps(ctx).count("The lantern goes out."), 1)
        self.assertNotIn("I won.", json.dumps(ctx))
        self.assertEqual(g.events[-1]["draft"], "I won.")

    def test_speak_then_wait_across_action_and_resume_on_matching_speaker(self):
        spoken = []
        actions = []
        plans = iter([{"floor":"speak","say":"Here we go","wait_for":"captain"},
                      {"action":"Enter","floor":"speak","say":"must not play"},
                      {"floor":"listen"}])
        session = GameReaction(lambda _: next(plans))
        session.step({"speaker":"guide"}, [], None, spoken.append)
        session = GameReaction(session.infer, session.events)
        session.step({"speaker":"pilot"}, [], None, spoken.append)
        def enter(value):
            actions.append(value)
            return {"speaker":"captain","line":"Welcome"}
        session.step({"speaker_role":"interface"}, ["Enter"], enter, spoken.append)
        self.assertEqual(actions, ["Enter"])
        self.assertEqual(spoken, ["Here we go"])
        self.assertIsNone(session.wait_for)
        self.assertEqual(len([e for e in session.events if e["type"]=="continued_wait"]), 2)

    def test_role_expectation_is_private_recallable_and_not_a_fact_source(self):
        plans = iter([{"floor":"listen","expectation":"I hope they wait."},
                      {"floor":"speak","say":"Maybe they waited.","plot_claims":[]},
                      {"floor":"speak","say":"[[0|I hope they wait.]]"}, {"say":""}])
        session = GameReaction(lambda _: next(plans), viewpoint="traveler")
        spoken = []
        session.step({"line":"Departures"}, [], None, spoken.append)
        restored = GameReaction(session.infer, session.events, viewpoint="traveler")
        expectation = next(e for e in restored.events if e["type"]=="role_expectation")
        self.assertEqual((expectation["channel"], expectation["viewpoint"]), ("private","traveler"))
        restored.step({"line":"The platform"}, [], None, spoken.append)
        restored.step({"line":"The station"}, [], None, spoken.append)
        self.assertEqual(spoken, ["Maybe they waited."])


    def test_unavailable_choice_is_never_applied_or_spoken(self):
        answers = iter([{"action":"wrong", "floor":"speak", "say":"I went there."},
                        {"action":"Stay"}])
        g = GameReaction(lambda _: next(answers))
        moves, speech = [], []
        def execute(action):
            moves.append(action)
            return {"options":["Continue"]}
        g.step({"line":"Choose"}, ["Stay"], execute, speech.append)
        self.assertEqual(moves, ["Stay"])
        self.assertEqual(speech, [])
        self.assertEqual([e["proposed"] for e in g.events if e["type"]=="unsubmitted_choice"], ["wrong"])

    def test_action_receipt_shape_executes_matching_button_once(self):
        moves = []
        g = GameReaction(lambda _: {"type":"action","value":"Enter"},
                         audience_channels=("游戏画面","游戏原声"))
        def enter(value):
            moves.append(value)
            return {"options":["Continue"]}
        g.step({"line":"A door"}, ["Enter"], enter, self.fail)
        self.assertEqual(moves, ["Enter"])
        self.assertEqual(g.decision_context()["audience_channels"], ("游戏画面","游戏原声"))

    def test_bad_quote_can_be_rephrased_without_reselecting_action(self):
        answers = iter([{"floor":"speak","action":"Go","say":"[[0|「Hello」]]"},
                        {"say":"They greeted me."}])
        session = GameReaction(lambda _:next(answers))
        actions, spoken = [], []
        def execute(value):
            actions.append(value)
            return {"options":["Next"]}
        session.step({"line":"Hello"}, ["Go"], execute, spoken.append)
        self.assertEqual(actions, ["Go"])
        self.assertEqual(spoken, ["They greeted me."])
        self.assertTrue(any(e["type"]=="quote_rejected" for e in session.events))

    def test_scene_transition_and_voluntary_draft_ending(self):
        answers = iter([{"floor":"speak","speech_draft":"We arrived. I wonder where next."},
                        {"say":"We arrived."}])
        g = GameReaction(lambda _:next(answers))
        g.observe({"scene_id":"harbor","line":"You raise a lantern."})
        g.restore({"type":"thought","text":"Call a boat"})
        g.restore({"type":"action","kind":"action","value":"Board train"})
        spoken = []
        g.step({"scene_id":"station","line":"You arrive."}, [], None, spoken.append)
        panel = g.scene_context()
        self.assertEqual(panel["prior_executed"][-1]["value"], "Board train")
        self.assertEqual(panel["prior_observations"][-1]["data"]["line"], "You raise a lantern.")
        self.assertEqual(panel["prior_subjective"][-1]["text"], "Call a boat")
        self.assertEqual([e["data"]["line"] for e in panel["current_observations"]], ["You arrive."])
        self.assertEqual(spoken, ["We arrived."])

    def test_claim_source_keeps_its_scene_and_excludes_private_associations(self):
        g = GameReaction(lambda _: {})
        g.observe({"scene_id":"station","line":"A red bag."})
        g.restore({"id":1,"type":"thought","text":"Maybe it is hers."})
        g.observe({"scene_id":"lobby","line":"A traveler puts down a bag."})
        sources = g.claim_sources([{"source":1},{"evidence":{"id":0}},{"source":0}])
        self.assertEqual([(s["observed_in"],s["receipt"]["id"]) for s in sources], [("station",0)])
        self.assertEqual(g.scene_context()["scene"], "lobby")

    def test_editor_reads_the_playable_line_with_evidence_separate(self):
        seen, spoken = [], []
        def infer(prompt):
            seen.append(json.loads(prompt.rsplit("\n", 1)[1]))
            if len(seen) == 1:
                return {"floor":"speak", "speech_draft":"Which door? [[0|Which door?]]",
                        "evidence":{"id":0,"quote":"Which door?"}}
            return {"say":"The red one."}
        g = GameReaction(infer)
        g.step({"speaker":"guide","line":"Which door?"}, [], None, spoken.append)
        self.assertEqual(seen[1]["draft"], "Which door? Which door?")
        self.assertEqual(seen[1]["references"], [{"source":0,"literal":"Which door?"}])
        self.assertEqual(spoken, ["The red one."])

    def test_settled_words_are_delivered_without_an_editor_even_with_stale_draft(self):
        spoken = []
        def infer(_):
            self.fail("Unexpected editorial pass")
        g = GameReaction(infer)
        g._deliver({"floor":"speak","say":"Oh.","speech_draft":"old draft"}, spoken.append)
        self.assertEqual(spoken, ["Oh."])

    def test_draft_can_be_kept_or_left_unsaid(self):
        for edit, expected in [({"keep":True}, ["One more thing."]), ({"say":""}, [])]:
            answers = iter([{"floor":"speak","speech_draft":"One more thing."}, edit])
            g = GameReaction(lambda _:next(answers))
            spoken = []
            g.step({"line":"End"}, [], None, spoken.append)
            self.assertEqual(spoken, expected)

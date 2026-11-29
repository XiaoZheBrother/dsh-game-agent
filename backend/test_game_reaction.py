import unittest
from game_reaction import GameReaction


class ReactionTests(unittest.TestCase):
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
        self.assertIn({"type":"thought","status":"unconfirmed","text":"someone is hiding"}, session.events)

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
        with self.assertRaises(ValueError):
            session.step({"line":"new"}, [], None, speech.append)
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

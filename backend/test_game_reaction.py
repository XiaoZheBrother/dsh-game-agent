import unittest
from game_reaction import GameReaction


class ReactionTests(unittest.TestCase):
    def test_wait_for_other_then_decide_after_observing(self):
        prompts = []
        responses = iter([
            {"action":"open", "floor":{"value":"listen","wait_for":"other"}, "guess":"someone is hiding"},
            {"floor":"speak","intent":"surprise"},
            {"say":"It's empty."},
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
        plans = iter([{"floor":"speak","intent":"try","action":"try"},{"say":"Here goes"}])
        session = GameReaction(lambda _: next(plans))
        with self.assertRaises(RuntimeError):
            session.step({"line":"ready"}, ["try"], fail, actions.append)
        self.assertEqual(actions, ["Here goes","try"])
        self.assertFalse(any(e["type"]=="action" for e in session.events))

import unittest
from game_reaction import GameReaction


class ReactionTests(unittest.TestCase):
    def test_wait_for_actual_result_and_keep_own_guess_separate(self):
        prompts = []
        responses = iter([
            {"action": "open", "guess": "someone is hiding"},
            {"floor": "speak", "say": "It's empty.", "evidence": {"id": 3, "quote": "empty"}},
            {"floor": "listen", "evidence": {"id": 1, "quote": "someone is hiding"}},
        ])
        def infer(prompt):
            prompts.append(prompt)
            return next(responses)
        session = GameReaction(infer)
        speech = []
        session.step({"line":"closed", "options":["open"]}, ["open"],
                     lambda _: {"line":"empty"}, speech.append)
        self.assertNotIn("empty", prompts[0])
        self.assertIn("empty", prompts[1])
        session.step({"line":"next"}, [], None, speech.append)
        self.assertEqual(speech, ["It's empty."])
        self.assertEqual([e["quote"] for e in session.events if e["type"]=="source_quote"], ["empty"])
        self.assertIn({"type":"thought","status":"unconfirmed","text":"someone is hiding"}, session.events)

    def test_immediate_speech_and_failed_action(self):
        actions = []
        def fail(action):
            actions.append(action)
            raise RuntimeError("not sent")
        session = GameReaction(lambda _: {"floor":"speak","say":"Here goes","action":"try"})
        with self.assertRaises(RuntimeError):
            session.step({"line":"ready"}, ["try"], fail, actions.append)
        self.assertEqual(actions, ["Here goes","try"])
        self.assertFalse(any(e["type"]=="action" for e in session.events))

import unittest
from game_observation import review_sources, recall_audit


class ObservationTest(unittest.TestCase):
    def test_audience_recipient_is_not_a_sender(self):
        events = [
            {"type": "game_screen", "data": {"line": "hi", "speaker": "npc"}},
            {"type": "audience_message", "sender": "viewer", "text": "hello"},
            {"type": "player_speech", "channel": "audience", "text": "wow"},
            {"type": "audience_message", "sender": "later", "text": "future"}]
        rows = review_sources(events, 2)
        self.assertEqual([r["origin"] for r in rows], ["game_screen", "audience_message", "own_commentary"])
        self.assertEqual(rows[1]["speaker"], "viewer")

    def test_read_absent_empty_and_unconfirmed(self):
        actions = [{"action": "launch"}, {"action": "recall", "observation": {"results": []}},
                   {"action": "recall"}]
        report = recall_audit(actions, automatic_recommendations=False, read_actions={"recall"})
        self.assertEqual([r["returned"] for r in report["requested_reads"]], [[], None])

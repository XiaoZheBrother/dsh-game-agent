import tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from action_receipt import action_receipt
from game_episodic import optional_recollections
from practice_marks import learning_observations

class FeedbackTests(unittest.TestCase):
    def test_only_observed_different_targets_are_mismatches(self):
        def row(dispatch, executed, actual):
            receipt = dict(dispatch=dispatch, executed=executed, selectedTarget="gem",
                           actualEffect={"status":"caught","target":actual})
            return dict(actionReceipt=receipt, attemptId="round", level=1)
        rows = [row("not_sent",False,{"id":"pig"}), row("sent",True,{}),
                row("sent",True,{"id":"gem"}), row("sent",True,{"id":"pig"})]
        result = learning_observations(dict(decisions=rows, levels=[]))
        self.assertEqual([x["step"] for x in result["confirmedMismatches"]], [4])
        with self.assertRaises(ValueError):
            action_receipt("collect","gem",dispatch="not_sent",executed=False,effect={"gain":2})

    def test_optional_memory_can_change_without_reconfiguring(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)/"feiyu-runtime"
            root.mkdir()
            cfg=root/"episodic-config.json"
            cfg.write_text("{}", encoding="utf8")
            self.assertEqual(optional_recollections(folder,"game","same"), [])
            cfg.write_text('{"python":"python"}', encoding="utf8")
            with patch("game_episodic.subprocess.run") as runner:
                runner.return_value.stdout='["first"]'
                self.assertEqual(optional_recollections(folder,"game","same"), ["first"])
                runner.return_value.stdout='["updated"]'
                self.assertEqual(optional_recollections(folder,"game","same"), ["updated"])

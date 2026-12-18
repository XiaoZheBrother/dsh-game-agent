"""Only execute the actor's explicit interaction with the same visible objects."""

import copy
import unittest
from unittest.mock import Mock

from game_realtime import Sample
from ra2_realtime import Ra2


class BuildingInteractionTests(unittest.TestCase):
    def setUp(self):
        self.d = Ra2.__new__(Ra2)
        self.d.actions = {"capture", "attack", "stop"}
        self.d.writer, self.d.check = Mock(), Mock()
        self.d.writer.call.return_value = {"status": "submitted", "commandId": "unique"}
        a = {
            "id": "17",
            "kind": "infantry",
            "type": "SENGINEER",
            "owner": 0,
            "health": 75,
        }
        b = {
            "id": "33",
            "kind": "building",
            "type": "GATECH",
            "owner": 1,
            "relation": "unknown",
        }
        self.view = {
            "sessionId": "test",
            "frame": 20,
            "player": 0,
            "owned": [a],
            "entities": [a, b],
        }
        self.d.check.read.return_value = self.view
        self.prev = Sample("test", 19, copy.deepcopy(self.view))
        self.action = {"action": "capture", "unit": "17", "target": "33"}

    def run_order(self, args=None, method="act"):
        return self.d.execute(
            {"method": method, "params": args or self.action}, self.prev, self.prev
        )

    def test_original_capture_intent_and_native_click_are_distinct(self):
        receipt = self.run_order()
        self.assertEqual(receipt["status"], "submitted")
        self.assertFalse(receipt["verified"])
        self.assertEqual(self.action["action"], "capture")
        self.d.writer.call.assert_called_once_with(
            "test", "act", dict(self.action, action="attack")
        )
        self.assertEqual(
            receipt["requestedInteractions"], [dict(self.action, requestedOrder=1)]
        )

    def test_capture_uses_object_click_even_if_legacy_alias_absent(self):
        self.d.actions.remove("capture")
        self.assertEqual(self.run_order()["status"],"submitted")
        self.assertEqual(self.d.writer.call.call_args.args[2]["action"],"attack")
        self.assertEqual(self.run_order({"orders":[self.action]}, "batch")["status"],"submitted")
        self.assertEqual(self.d.writer.call.call_args.args[2]["orders"][0]["action"],"attack")

    def test_old_facade_and_new_driver_use_the_same_click(self):
        from game_adapter import Ra2Adapter
        from game_director import UnsubmittedPlanError
        api = Ra2Adapter.__new__(Ra2Adapter)
        api.observe = Mock(return_value=self.view)
        api.call = Mock(return_value=(0,[{"state":"submitted"}]))
        response=api.execute("act",self.action,"test",origin=self.prev.world)
        self.assertFalse(response["verified"])
        api.call.assert_called_once_with("act",{**self.action,"sessionId":"test","action":"attack"})
        self.view["entities"][1]["owner"]=3
        with self.assertRaises(UnsubmittedPlanError):
            api.execute("act",self.action,"test",origin=self.prev.world)
        self.assertEqual(api.call.call_count,1)

    def test_cancelled_batch_item_remains_a_request_only(self):
        stopped = {"id": "one", "action": "stop", "state": "rejected"}
        self.d.writer.call.return_value = {"status": "rejected", "settled": [stopped]}
        first = {"action": "stop", "unit": "17"}
        result = self.run_order(
            {"orders": [first, self.action], "onRejected": "stop"}, "batch"
        )
        self.assertNotIn("interactions", result)
        self.assertEqual(result["settled"], [stopped])
        self.assertEqual(
            result["requestedInteractions"], [dict(self.action, requestedOrder=2)]
        )
        self.assertFalse(result["verified"])

    def test_preserves_oil_and_only_normalizes_the_capture_in_order_list(self):
        self.view["entities"][1].update(type="CAOILD", relation="neutral")
        self.prev.world["entities"][1].update(type="CAOILD", relation="neutral")
        self.run_order()
        self.d.writer.call.assert_called_once_with("test", "act", self.action)
        self.view["entities"][1].update(type="GAPILE", relation="enemy")
        self.prev.world["entities"][1].update(type="GAPILE", relation="enemy")
        other = {"action": "stop", "unit": "11"}
        self.run_order({"orders": [other, self.action]}, "batch")
        self.assertEqual(
            self.d.writer.call.call_args.args[2]["orders"],
            [other, dict(self.action, action="attack")],
        )

    def test_cannot_retarget_or_accidentally_command_a_different_unit(self):
        for who, change in [
            (0, {"type": "E1"}),
            (0, {"owner": 3}),
            (0, {"health": 0}),
            (1, {"owner": 0}),
            (1, {"owner": 2}),
            (1, {"health": 0}),
            (1, {"kind": "unit"}),
            (1, {"id": "42"}),
            (1, {"relation": "ally"}),
        ]:
            with self.subTest(change=change):
                self.view = copy.deepcopy(self.prev.world)
                self.view["entities"][who].update(change)
                self.d.check.read.return_value = self.view
                self.assertEqual(self.run_order()["status"], "not-sent")
        self.d.writer.call.assert_not_called()

    def test_one_only_and_no_implicit_retry(self):
        self.assertEqual(
            self.run_order(dict(self.action, units=["17", "2"]))["status"], "not-sent"
        )
        self.d.writer.call.assert_not_called()
        self.d.writer.call.return_value = {"status": "unknown"}
        result = self.run_order(
            {"action": "capture", "units": ["17"], "target": "33"}, "order-group"
        )
        self.assertEqual(result["status"], "unknown")
        self.d.writer.call.assert_called_once_with(
            "test", "act", dict(self.action, action="attack")
        )

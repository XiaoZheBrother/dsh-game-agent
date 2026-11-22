import unittest
from game_planning import pre_action_clock

class PreActionClockTests(unittest.TestCase):
    def test_time_can_expire_between_decision_and_execution(self):
        self.assertEqual(pre_action_clock(12,5,4)['action'],'proceed')
        self.assertEqual(pre_action_clock(7,5,4)['action'],'replan')
        self.assertEqual(pre_action_clock(7,5,4,True)['action'],'proceed')
        for missing in (None,0):
            self.assertEqual(pre_action_clock(missing,5,0,True)['action'],'replan')

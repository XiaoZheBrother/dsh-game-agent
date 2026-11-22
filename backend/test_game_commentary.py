import unittest
from game_commentary import GameCommentary


class PlaybackProgressTests(unittest.TestCase):
    def test_progress_is_checked_after_synthesis(self):
        box = GameCommentary()
        before = dict(round="first", moment=1)
        later = dict(round="first", moment=2)
        for scope, still_valid in (("moment", False), ("round", True)):
            with self.subTest(scope=scope):
                box.offer("我想说的话", progress=before, scope=scope)
                ready = box.take()
                self.assertTrue(box.valid(ready, before))
                self.assertEqual(box.valid(ready, later), still_valid)
                self.assertFalse(box.valid(ready, dict(round="second", moment=1)))

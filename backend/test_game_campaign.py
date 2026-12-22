"""The next attempt can remember a location. Nothing in a memory is an order."""

import json
import tempfile
import unittest
from pathlib import Path

from game_campaign import Archive, Memories, board_key
from game_campaign_evidence import Trace


def base(overrides=()):
    return tuple(overrides) or (("Castle", 0, 1), ("Post", 2, 1))


def sample(session, origin=100, *, verdict="defeat", level="level", reverse=False):
    key = board_key("sample", level, 0, base(), ())
    obj = Trace(session, key, origin)
    obj.order("4.1", "move", 22, ["1"], None, (9, 5))
    for i, pos in enumerate([(3, 5), (4, 5), (5, 5), (6, 5), (7, 4) if not reverse else (6, 6)]):
        obj.observe(
            origin + i / 3,
            20 + i,
            [("1", "pawn", pos[0], pos[1], 80 if i < 3 or reverse else 54)],
            [("8", "Post", 2, 1, i >= 1, 400 if not i or reverse else 50)],
        )
    return obj.finish(origin + 2, 26, verdict, "我以为那边可以走。")


class MemoryTests(unittest.TestCase):
    def test_level_and_first_positions_guard_recall(self):
        k = board_key("sample", " stage 1 ", 0, base(), ())
        self.assertEqual(k, board_key("sample", "stage  1", 0, reversed(base()), ()))
        for game, level, player, first in [
            ("sample", "stage 2", 0, base()),
            ("sample", "stage 1", 1, base()),
            ("sample", "stage 1", 0, [("Castle", 9, 1)]),
            ("other", "stage 1", 0, base()),
        ]:
            self.assertNotEqual(k, board_key(game, level, player, first, ()))
        self.assertIsNone(board_key("sample", "stage 1", 0, (), ()))

    def test_evidence_held_out_and_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "e.sqlite"
            own = Archive(path, "p")
            loss = sample("loss")
            self.assertTrue(own.save(loss))
            self.assertFalse(own.save(loss))
            self.assertTrue(own.save(sample("won", 200, verdict="victory", reverse=True)))
            with self.assertRaises(ValueError):
                own.save(dict(loss, outcome="victory"))
            self.assertEqual([], Archive(path, "other").load(loss["scope"], "new", 300))
            self.assertEqual([], own.load(loss["scope"], "loss", 150))
            self.assertEqual([], own.load(loss["scope"], "new", 102))
            self.assertEqual(["loss"], [z["session"] for z in own.load(loss["scope"], "won", 200)])
            history = own.load(loss["scope"], "next", 300)
            self.assertEqual(["won", "loss"], [z["session"] for z in history])
            self.assertEqual([], own.load("another", "new", 300))
            self.assertEqual(2, len(Memories(history).opening()["attempts"]))
            # No connection left holding a file.
            path.rename(Path(d) / "after.sqlite")

    def test_account_for_reversal_without_promoting_memory_to_control(self):
        m = Memories([sample("win", 200, verdict="victory", reverse=True), sample("loss")])
        result = m.query((5, 5), "pawn")
        self.assertEqual(["victory", "defeat"], [r["result"] for r in result["paths"]])
        self.assertEqual([[6, 5], [6, 6]], result["paths"][0]["nextCells"])
        self.assertEqual(26, result["paths"][1]["observedDrop"])
        self.assertNotIn("order", result["paths"][1])
        self.assertEqual("4.1", m.query((6, 5), "pawn")["paths"][1]["order"])
        self.assertEqual([], m.query((120, 42), "pawn")["paths"])
        self.assertEqual([], m.query((5, 5), "aircraft")["paths"])
        for key in ("steps", "tasks", "when", "units", "do", "target", "unit", "authorization"):
            self.assertNotIn('"' + key + '":', json.dumps(result))
        self.assertIn("我以为", json.dumps(m.opening(), ensure_ascii=False))
        self.assertLess(len(json.dumps(m.opening(), ensure_ascii=False)), 2500)

    def test_no_fake_path_through_fog_teleport_or_damage_after_a_gap(self):
        t = Trace("x", "s", 0)
        for tick, at, pos, hp in [
            (3, 0, 8, 100),
            (4, 0.2, 9, 100),
            (7, 0.5, 18, 70),
            (9, 4, 19, 20),
            (10, 4.1, 20, 18),
        ]:
            t.observe(at, tick, [("same", "pawn", pos, 7, hp)], [])
        hist = Memories([t.finish(5, 11, "victory", "")])
        self.assertEqual([[9, 7]], hist.query((8, 7), "pawn")["paths"][0]["nextCells"])
        self.assertFalse(hist.query((18, 7), "pawn")["paths"])
        self.assertEqual(2, hist.query((19, 7), "pawn")["paths"][0]["observedDrop"])
        self.assertEqual(0, hist.query((8, 7), "pawn")["paths"][0]["observedDrop"])

    def test_recall_on_contact_separate_for_roles_no_loop_no_old_unit_ids(self):
        m = Memories([sample("loss")])
        words = {"movers": [("abc", "pawn", 5, 5, 80)], "buildings": [], "hud": []}
        for role in ("front", "intel", "strategy"):
            hint = m.observe(role, 120, **words)
            self.assertTrue(hint)
            self.assertEqual({}, m.observe(role, 124, **words))
            self.assertNotIn("abc", json.dumps(hint))
        # The commentator and the base don't need a stream of every old movement.
        for role in ("speaker", "base"):
            self.assertFalse(m.observe(role, 120, **words))
            self.assertIn("thenPlace", m.observe(role, 125, [], [("new", "Post", 2, 1, True, 400)], []))
        # A previously lost position became relevant in the present.
        y = m.observe("front", 130, [], [("new", "Post", 2, 1, True, 400)], [])
        self.assertTrue(y)
        self.assertIn("defeat", json.dumps(y))
        self.assertFalse(m.observe("front", 129, [], [("new", "Post", 2, 1, True, 400)], []))
        self.assertFalse(m.observe("front", 132, [], [("new", "Post", 2, 1, True, 400)], []))

import os
import json
import sqlite3
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from game_dsh_actor import DshGameActor


class TransportTests(unittest.TestCase):
    def test_opening_expression_notes_belong_to_the_player(self):
        actor = DshGameActor("node", "cli", "patch", {})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "character.sqlite3"
            db = sqlite3.connect(path)
            db.execute("create table experiences(id, kind, source, body)")
            for key, kind, author in [("mine", "expression_learning", "Fish"),
                                      ("advice", "expression_feedback", "Coach"),
                                      ("other", "expression_learning", "Other")]:
                db.execute("insert into experiences values(?,?,?,?)",
                           (key, kind, "session", json.dumps(dict(author=author, takeaway=key))))
            db.commit()
            db.close()
            session = actor.game_session("player", memory_store=path, character="Fish")
            self.assertEqual(session.decision_context()["own_past_expression_notes"],
                             (dict(id="mine", source="session", text="mine"),))
            self.assertEqual(session.events, [])

    @unittest.skipUnless(shutil.which("node"), "Node is required for the DSH launcher")
    def test_long_unicode_input_survives_cli_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            cli = Path(directory) / "demo.mjs"
            cli.write_text("export function runCli(){console.log(JSON.stringify({type:'final',text:process.argv.at(-1)}))}", "utf8")
            actor = DshGameActor(shutil.which("node"), cli, Path(directory)/"patch", os.environ.copy())
            text = "角色与画面\n" * 10000
            self.assertEqual(actor.ask(text), text)

    def test_unexecuted_plain_reply_can_be_recovered_as_one_decision(self):
        actor = DshGameActor("node", "cli", "patch", {})
        with patch.object(actor, "ask", side_effect=["I would go.", '{"action":"Go"}']) as ask:
            self.assertEqual(actor.ask_object("Choose."), {"action":"Go"})
            self.assertEqual(ask.call_count, 2)
        with patch.object(actor, "ask", return_value="no decision"):
            with self.assertRaises(ValueError):
                actor.ask_object("Choose.")

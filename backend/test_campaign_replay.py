"""Replays use only completed local recordings and cannot instruct the game."""

import gzip
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from game_campaign import Memories
from game_campaign_review import evidence, reflection_context
from game_experience import GameExperience
from game_local_memory import LocalBook, remember
from game_realtime import Sample, atomic, compact, patch
from ra2_campaign_memory import (
    PIN,
    CampaignMemory,
    ObservationBook,
    from_match,
    profile,
)
from ra2_campaign_receipts import accepted_orders


def stream(root, name, *rows):
    (root / (name + ".jsonl")).write_text("".join(compact(r) + "\n" for r in rows), "utf8")


def state(session, frame, x, health=90):
    def obj(uid, kind, name, col, hp):
        return {"id": uid, "owner": 0, "kind": kind, "type": name, "cell": {"x": col, "y": 5}, "health": hp}

    data = {"b": obj("b", "building", "fort", 4, health), "a": obj("a", "infantry", "pawn", x, 30)}
    return {
        "sessionId": session,
        "player": 0,
        "frame": frame,
        "perspective": "viewport",
        "entities": data,
        "owned": data,
    }


def journal(path, samples):
    with gzip.open(path, "wt", encoding="utf8") as out:
        for sample in samples:
            out.write(
                compact({"at": sample.at, "frame": sample.tick, "delta": patch(None, sample.world)}) + "\n"
            )


def receipt(session="one", at=100):
    intent = {"action": "move", "unit": "a", "cell": [2, 5]}
    sent = dict(intent, cell={"x": 2, "y": 5}, sessionId=session, commandId="c", observedFrame=10)
    command = {
        "key": "3.1",
        "origin": 10,
        "at": at + 0.01,
        "status": "queued",
        "request": {"method": "act", "params": intent},
    }
    closed = {
        "key": "3.1",
        "at": at + 0.24,
        "status": "closed",
        "receipt": {
            "commandId": "c",
            "status": "submitted",
            "checkedFrame": 11,
            "settled": [{"id": "c", "action": "move", "state": "submitted"}],
        },
    }
    send = {"at": at + 0.05, "phase": "send", "request": "r", "params": sent}
    ack = {
        "at": at + 0.16,
        "phase": "settled",
        "request": "r",
        "commandId": "c",
        "result": {"commandId": "c", "state": "submitted"},
    }
    return command, closed, send, ack


def announcement(sid, tick, at):
    return {
        "session": sid,
        "kind": "hud",
        "tick": tick,
        "at": at,
        "lines": [{"confidence": 0.96, "text": "基地目标已完成"}],
    }


class ReplayTests(unittest.TestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.home = Path(storage.name)
        self.db = self.home / "book.db"

    def attempt(self, sid="one", t=100, result="defeat", finish=False):
        root = self.home / sid
        root.mkdir()
        obs = [
            Sample(sid, 10 + i, state(sid, 10 + i, x, 90 if i < 2 else 60), t + i * 0.2)
            for i, x in enumerate((0, 0, 1, 2, 3))
        ]
        journal(root / "observations.jsonl.gz", obs)
        book = CampaignMemory.start(self.db, self.home, root, "level", obs[0], False)
        native = {"source": "native-game-loop", "outcome": result, "sessionId": sid, "frame": 16, "player": 0}
        atomic(root / "原生结算.json", native)
        atomic(
            root / "本地机制回执.json",
            {"mode": "campaign", "brief": "level", "thread": "thread", "campaignBinding": book.binding},
        )
        atomic(root / "model-binding.json", {"session": sid, "thread": "thread"})
        atomic(root / "match-mode.json", {"mode": "campaign", "session": sid})
        atomic(root / "结束反馈.json", {"at": t + 5, "fault": None})
        atomic(
            root / "自主复盘.json",
            {
                "session": sid,
                "reviewedAt": t + 3,
                "review": "我以为过关了，结果结算得晚。",
                "revisit": {"order": "3.1", "idea": "先看门有没有开"},
            },
        )
        atomic(root / "录制时钟.json", {"startEpoch": t - 1})
        stream(root, "result", {"at": t + 2, "result": native})
        a, b, c, d = receipt(sid, t)
        stream(root, "dispatch", a, b)
        stream(root, "native", c, d)
        stream(
            root,
            "events",
            announcement("alien", 10, t),
            announcement(sid, 11, t - 1),
            announcement(sid, 13, t + 0.61),
        )
        if finish:
            book.finish(root)
        return root, book, obs

    def test_loss_then_win_and_trace_provenance(self):
        root, first, _ = self.attempt(finish=True)
        self.assertEqual("", first.intro([]))
        first.finish(root)
        self.assertFalse(json.loads((root / "同关背板.json").read_text("utf8"))["added"])
        win, second, samples = self.attempt("two", 200, "victory", True)
        self.assertEqual({"one"}, set(second.old.pin))
        self.assertIn("我以为", second.intro([]))
        self.assertNotIn(
            "我以为",
            second.intro(
                [{"result": {"sessionId": "one"}, "notes": {"review": second.old.items[0]["review"]}}]
            ),
        )
        question = second.ask(samples[3], {"center": {"x": 1, "y": 5}, "type": "pawn"})["paths"][0]
        self.assertEqual((11, 13), (question["submitted"], question["observedArrival"]))
        self.assertNotIn("order", second.ask(samples[3], {"center": [2, 5]})["paths"][0])
        self.assertIn("error", second.ask(samples[0], {"center": [False, 5]}))
        self.assertIn("error", second.ask(Sample("other", 13, {}), {}))
        report = json.loads((win / "成败对照.json").read_text("utf8"))
        self.assertEqual("defeat", report["previous"][0]["result"])
        self.assertEqual("victory", report["current"]["result"])
        self.assertEqual("3.1", report["current"]["revisit"]["submission"]["step"])
        cue = report["previous"][0]["sameSignal"][0]["then"]
        self.assertEqual(13, cue["frame"])
        self.assertEqual({"pawn": 1}, cue["nearby"]["myVisibleWithin5"])
        self.assertEqual(60, cue["nearby"]["hp"])

    def test_late_hud_same_tick_once_and_no_new_authority(self):
        self.attempt(finish=True)
        _, book, obs = self.attempt("two", 200)
        book.near("front", obs[3], {})
        packet = {"hud": [announcement("two", 13, 200.68)]}
        self.assertIn("thenHUD", book.near("front", obs[3], packet))
        self.assertFalse(book.near("front", obs[3], packet))
        self.assertIn("thenHUD", book.near("strategy", obs[3], packet))
        proxy = ObservationBook(LocalBook([], []), book)
        ballot = {"candidates": {"x": {"mine": True, "cell": [1, 5], "type": "pawn"}}}
        self.assertEqual([], proxy.recall(ballot, control=True))
        note = proxy.recall(ballot, control=False)
        self.assertFalse(note[0]["verified"])
        self.assertEqual("campaign:one", note[0]["source"])
        ballot["candidates"]["x"].update(mine=False)
        self.assertFalse(proxy.recall(ballot, control=False))

    def test_missing_and_tampered_bindings_do_not_resume(self):
        self.attempt(finish=True)
        root, _, samples = self.attempt("two", 200)

        def resume():
            return CampaignMemory.start(self.db, self.home, root, "level", samples[-1], True)

        self.attempt("lateimport", 160, "victory", True)
        self.assertEqual({"one"}, set(resume().old.pin))
        actual = (root / PIN).read_bytes()
        atomic(root / PIN, dict(json.loads(actual), records={}))
        with self.assertRaises(ValueError):
            resume()
        (root / PIN).unlink()
        with self.assertRaises(ValueError):
            resume()
        (root / PIN).write_bytes(actual)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE game_campaign_attempts_v1 SET payload='{}' WHERE session='one'")
        with self.assertRaises(ValueError):
            resume()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("DROP TABLE game_campaign_attempts_v1")
        with self.assertRaises(ValueError):
            resume()
        self.db.unlink()
        with self.assertRaises(ValueError):
            resume()

    def test_controlled_scope_in_book(self):
        GameExperience(self.db)
        row = {
            "session": "one",
            "campaignScope": "place",
            "native": {"sessionId": "one", "source": "native-game-loop", "outcome": "victory"},
            "reflection": {"review": "会合点的小车在桥上等了一会，才继续往前走。"},
        }
        self.assertTrue(remember(self.db, "g", "campaign", "e", row)["added"])
        for scope, sessions, expected in [
            ("place", ["one"], 1),
            ("place", ["two"], 0),
            ("other", ["one"], 0),
            (None, [], 0),
        ]:
            b = LocalBook.capture(
                "g", "two", database=self.db, campaign_scope=scope, campaign_sessions=sessions
            )
            self.assertFalse(b.warnings)
            self.assertEqual(expected, len(b.cards))

    def test_pin_and_native_outcome_must_be_bound(self):
        for i, (file, override) in enumerate(
            [
                ("本地机制回执", {"mode": "skirmish"}),
                ("model-binding", {"session": "foreign"}),
                ("原生结算", {"outcome": "victory"}),
                ("结束反馈", {"fault": "crashed"}),
                ("match-mode", {"session": "foreign"}),
            ]
        ):
            root, book, _ = self.attempt("case" + str(i))
            path = root / (file + ".json")
            atomic(path, {**json.loads(path.read_text("utf8")), **override})
            with self.assertRaises(ValueError):
                book.finish(root)
        self.assertFalse(self.db.exists())

    def test_offline_import_cannot_detach_a_signed_recording_from_its_opening(self):
        for ix, (name, change) in enumerate(
            [
                ("本地机制回执.json", {"brief": "different"}),
                ("本地机制回执.json", {"campaignBinding": "other"}),
                (PIN, {"session": "other"}),
                (PIN, {"scope": "other"}),
                (PIN, None),
            ]
        ):
            root, _, _ = self.attempt(f"wrong{ix}")
            path = root / name
            if change is None:
                path.unlink()
            else:
                atomic(path, {**json.loads(path.read_text("utf8")), **change})
            with self.assertRaises(ValueError):
                from_match(root, legacy=True)

    def test_selected_id_is_reused_by_another_unit_after_click(self):
        root, _, samples = self.attempt()
        a, b, *_ = receipt()
        proof = {
            "via": "player-ui",
            "action": "move",
            "request": "u",
            "requested": ["a"],
            "selected": ["a"],
            "selectionMatched": True,
            "selectionFrame": 10,
            "session": "one",
        }
        click = dict(proof, clickFrame=11, frame=11, click=[50, 100], cell=[2, 5])
        b["receipt"] = dict(click, status="submitted")
        stream(root, "dispatch", a, b)
        stream(
            root,
            "player-ui",
            dict(proof, phase="selection", at=100.03),
            dict(click, at=100.10, phase="dispatch"),
            dict(b["receipt"], phase="settled", at=100.2),
        )
        for s in samples:
            s.world["owned"] = {"b": s.world["owned"]["b"]}
            s.world["entities"]["a"].update(owner=1, relation="ally")
        journal(root / "observations.jsonl.gz", samples)
        self.assertEqual(13, from_match(root)["orders"][0]["atTarget"])
        for s in samples[2:]:
            s.world["entities"]["a"].update(owner=2, relation="enemy", type="foreignUnit")
        journal(root / "observations.jsonl.gz", samples)
        result = from_match(root)
        self.assertEqual(1, result["orders"][0]["untracked"])
        self.assertNotIn("atTarget", result["revisit"]["submission"])
        self.assertNotIn("foreignUnit", json.dumps(result))
        samples[2].world["entities"]["a"].update(owner=1, relation="ally", type="pawn")
        for s in samples[3:]:
            s.world["entities"]["a"].update(owner=0, relation="self", type="pawn")
            s.world["owned"]["a"] = s.world["entities"]["a"]
        journal(root / "observations.jsonl.gz", samples)
        result = from_match(root)
        self.assertNotIn("atTarget", result["orders"][0])
        self.assertFalse(Memories([result]).query((1, 5), "pawn")["paths"])

    def test_review_excludes_late_choices_from_the_same_session(self):
        self.attempt(finish=True)
        root, book, _ = self.attempt("two", 200)
        ref = next(iter(book.old.by_ref))
        stream(
            root,
            "choices",
            {"at": 201, "step": 1, "decision": {"plan": ref + " ontime"}},
            {"at": 203, "step": 2, "decision": {"plan": ref + " late"}},
        )
        rendered = book.review_context(root)
        self.assertIn("ontime", rendered)
        self.assertNotIn("late", rendered)

    def test_foreign_or_stale_actor_rows_do_not_count_as_on_screen(self):
        root, book, _ = self.attempt()
        cue = {"previousAttempts": {"thenHit": 1}, "status": "accepted", "role": "front", "step": 1}
        stream(root, "steering", dict(cue, at=90), dict(cue, at=101, session="another"))
        stream(root, "strategy", dict(cue, at=101, status="started", sourceStep=1, sessionId="another"))
        stream(root, "inputs", {"at": 101, "input": dict(cue, sampledAt=100.9, now={"sessionId": "foreign"})})
        stream(
            root,
            "播报回执",
            {"status": "played", "audio": True, "session": "one", "step": 9, "started": 103, "closing": True},
            {
                "status": "played",
                "audio": True,
                "session": "one",
                "step": 10,
                "started": 106,
                "closing": True,
            },
        )
        record = evidence(root, book.old, from_match(root))
        self.assertFalse(record["timeline"])
        self.assertEqual([9], [r["step"] for r in record["played"]])

    def test_torn_and_restored_streams_never_join(self):
        root, _, samples = self.attempt()
        stage = root / "observations.jsonl.gz"
        journal(stage, samples[:3])
        stage.write_bytes(stage.read_bytes()[:-6])
        with self.assertRaises(EOFError):
            from_match(root)
        followup = root / "observations.resume-0001.jsonl.gz"
        journal(followup, samples[3:])
        with self.assertRaises(EOFError):
            from_match(root)
        stream(root, "recovery", {"truncated": stage.name})
        report = from_match(root)
        self.assertEqual([[12, 13]], report["recoveryGaps"])
        self.assertNotIn("atTarget", report["orders"][0])
        self.assertFalse(Memories([report]).query((1, 5))["paths"])
        samples[-1].world["sessionId"] = "other"
        journal(followup, samples[3:])
        with self.assertRaises(ValueError):
            from_match(root)

    def test_no_matching_receipt_means_no_claim_about_command(self):
        root, _, _ = self.attempt()
        a, b, c, d = receipt()
        for mods in [
            {"at": 101},
            {"request": "bogus"},
            {"session": "other"},
            {"result": dict(d["result"], sessionId="other")},
        ]:
            stream(root, "native", c, {**d, **mods})
            item = from_match(root)
            self.assertFalse(item.get("revisit"))
            self.assertFalse(item["orders"])
            self.assertTrue(Memories([item]).query((1, 5))["paths"])
        for mods in [
            {"unit": "b"},
            {"cell": {"x": 2, "y": 6}},
            {"observedFrame": 9},
            {"sessionId": "other"},
        ]:
            stream(root, "native", dict(c, params={**c["params"], **mods}), d)
            self.assertFalse(accepted_orders(root, "one")[0])
        stream(root, "native", c, d)
        stream(root, "dispatch", a, b, dict(a, key="4.1"), dict(b, key="4.1"))
        self.assertFalse(accepted_orders(root, "one")[0])
        stream(root, "dispatch", a)
        self.assertEqual(["incomplete"], accepted_orders(root, "one")[1])

    def test_multiple_submissions_require_each_ack(self):
        a, b, c, d = receipt()
        a["request"]["params"] = {"action": "produce", "type": "pawn", "count": 2}
        c["params"] = {
            "action": "produce",
            "type": "pawn",
            "commandId": "c",
            "sessionId": "one",
            "observedFrame": 10,
        }
        b["receipt"]["settled"][0].update(action="produce")
        b["receipt"]["settled"].append({"id": "d", "action": "produce", "state": "submitted"})
        stream(self.home, "dispatch", a, b)
        stream(self.home, "native", c, d)
        self.assertFalse(accepted_orders(self.home, "one")[0])
        f = dict(c, request="q", params=dict(c["params"], commandId="d"))
        s = dict(d, commandId="d", request="q", result=dict(d["result"], commandId="d"))
        stream(self.home, "native", c, d, f, s)
        self.assertEqual(2, accepted_orders(self.home, "one")[0][0][-1])
        b["receipt"].pop("commandId")
        b["receipt"]["completed"] = [
            {"index": i, "action": "produce", "commandId": cid, "state": "submitted"}
            for i, cid in enumerate(["c", "d"])
        ]
        stream(self.home, "dispatch", a, b)
        self.assertEqual(2, accepted_orders(self.home, "one")[0][0][-1])
        a["request"] = {
            "method": "batch",
            "params": {"orders": [{"action": "produce", "type": "pawn", "count": 2}]},
        }
        from game_dispatch import Execution
        from ra2_realtime import dispatch_plan
        from types import SimpleNamespace
        plan = dispatch_plan(a["request"], SimpleNamespace(world={"sidebar":[]}))
        parts = [dict(status="submitted",commandId=p["id"],settled=[p]) for p in b["receipt"]["settled"]]
        combined = Execution(parts[:-1]).close(parts[-1],plan)
        stream(self.home,"dispatch",a,dict(b,receipt=combined))
        self.assertEqual(["3.1/1","3.1/2"],[r[1] for r in accepted_orders(self.home,"one")[0]])
        parts[1]["commandId"]="unrelated"
        self.assertNotIn("completed",Execution(parts[:-1]).close(parts[-1],plan))
        stream(self.home, "dispatch", a, b)
        self.assertEqual(["3.1/1", "3.1/2"], [r[1] for r in accepted_orders(self.home, "one")[0]])
        b["receipt"]["completed"][1]["index"] = 0
        stream(self.home, "dispatch", a, b)
        self.assertFalse(accepted_orders(self.home, "one")[0])
        b["receipt"]["completed"][1]["index"] = 1
        stream(self.home, "dispatch", a, b)
        f["params"]["type"] = "b"
        stream(self.home, "native", c, d, f, s)
        self.assertFalse(accepted_orders(self.home, "one")[0])

    def test_single_cell_requires_matching_submitted_and_observed_placement(self):
        a, b, c, d = receipt()
        cell = {"x": 2, "y": 5}
        c["params"].pop("unit")
        c["params"].update(action="place", type="post")
        b["receipt"].pop("commandId")
        b["receipt"]["settled"][0].update(action="place")
        proof = {
            "event": "building-confirmed",
            "building": {"id": "self", "relation": "self", "cell": cell, "type": "post"},
        }
        b["receipt"].update(
            status="confirmed",
            events=[{"event": "placement-submitted", "commandId": "c", "cell": cell, "type": "post"}, proof],
        )
        stream(self.home, "native", c, d)
        for positions, expected in [({"cell": [2, 5]}, 1), ({"cells": [cell]}, 1), ({"cell": [2, 6]}, 0)]:
            a["request"] = {"method": "place-building", "params": {"type": "post", **positions}}
            stream(self.home, "dispatch", a, b)
            self.assertEqual(expected, len(accepted_orders(self.home, "one")[0]))
        proof["building"]["relation"] = "enemy"
        a["request"]["params"]["cell"] = cell
        stream(self.home, "dispatch", a, b)
        self.assertFalse(accepted_orders(self.home, "one")[0])

    def test_native_quantity_and_numerical_id_mapping(self):
        for intent, sent, expected in [
            ({"action": "cancel", "type": "pawn", "count": 2}, {"count": 2}, 1),
            ({"action": "cancel", "type": "pawn", "count": 2}, {"count": 1}, 0),
            ({"action": "attack", "target": 31, "unit": 51}, {"target": "31", "unit": "51"}, 1),
            ({"action": "attack", "target": 31, "unit": 51}, {"target": "35", "unit": "51"}, 0),
        ]:
            a, b, c, d = receipt()
            a["request"]["params"] = intent
            c["params"] = {**intent, **sent, "commandId": "c", "sessionId": "one", "observedFrame": 10}
            b["receipt"]["settled"][0].update(action=intent["action"])
            stream(self.home, "dispatch", a, b)
            stream(self.home, "native", c, d)
            self.assertEqual(expected, len(accepted_orders(self.home, "one")[0]))

    def test_capture_translation_needs_interaction_binding(self):
        a, b, c, d = receipt()
        a["request"]["params"] = {"action": "capture", "unit": "a", "target": "building"}
        c["params"].pop("cell")
        c["params"].update(action="attack", target="building")
        b["receipt"]["settled"][0].update(action="attack")
        stream(self.home, "native", c, d)
        for proof, expected in [
            ([], 0),
            ([dict(a["request"]["params"], requestedOrder=1)], 1),
            ([dict(a["request"]["params"], unit="z", requestedOrder=1)], 0),
        ]:
            b["receipt"]["requestedInteractions"] = proof
            stream(self.home, "dispatch", a, b)
            self.assertEqual(expected, len(accepted_orders(self.home, "one")[0]))

    def test_ui_click_needs_actual_selection_then_bound_dispatch_and_settlement(self):
        a, b, *_ = receipt()
        proof = {
            "via": "player-ui",
            "action": "move",
            "request": "u",
            "requested": ["a"],
            "selected": ["a"],
            "selectionMatched": True,
            "selectionFrame": 10,
            "session": "one",
        }
        click = dict(proof, clickFrame=11, frame=11, click=[50, 100], cell=[2, 5])
        b["receipt"] = dict(click, status="submitted")
        stream(self.home, "dispatch", a, b)
        for addition, expected in [
            ({}, 1),
            ({"session": "other"}, 0),
            ({"selected": ["x"]}, 0),
            ({"cell": [3, 5]}, 0),
            ({"at": 101}, 0),
            ({"selectionFrame": 9}, 0),
            ({"clickFrame": 15}, 0),
        ]:
            stream(
                self.home,
                "player-ui",
                dict(proof, phase="selection", at=100.03),
                {**click, "at": 100.10, "phase": "dispatch", **addition},
                dict(b["receipt"], phase="settled", at=100.2),
            )
            self.assertEqual(expected, len(accepted_orders(self.home, "one")[0]))

    def test_viewer_timeline_distinguishes_delivered_recalled_and_explicit(self):
        self.attempt(finish=True)
        root, book, _ = self.attempt("two", 200)
        prior = next(iter(book.old.by_ref))

        def choice(step, plan):
            return {"step": step, "at": 200.23, "frame": 11, "decision": {"plan": plan}}

        stream(root, "commits", choice(3, prior), choice(4, "继续"))
        stream(root, "choices", choice(4, "等车"))
        stream(
            root,
            "steering",
            {"status": "failed", "step": 1, "previousAttempts": {"x": 1}},
            {"status": "accepted", "step": 3, "at": 200.12, "previousAttempts": {"x": 2}},
        )
        stream(root, "queries", {"step": 4, "at": 200.44, "tool": "recall", "request": {"topic": "campaign"}})
        stream(
            root,
            "播报回执",
            {
                "session": "two",
                "step": 4,
                "started": 200.7,
                "status": "played",
                "audio": True,
                "text": "慢点",
            },
            {
                "session": "one",
                "step": 3,
                "started": 200.3,
                "status": "played",
                "audio": True,
                "text": "另一局",
            },
        )
        record = evidence(root, book.old, from_match(root))
        self.assertEqual([3], [r["step"] for r in record["timeline"]])
        self.assertEqual([4], [r["step"] for r in record["requested"]])
        self.assertEqual(["慢点"], [r["text"] for r in record["played"]])
        self.assertEqual([[prior], []], [r["explicitReferences"] for r in record["plans"]])
        self.assertEqual(13, record["plans"][0]["receipts"][0]["evidence"]["atTarget"])
        self.assertEqual([prior], reflection_context(book.old, root)["citedInMyPlans"][0]["fromPrevious"])

    def test_no_truncated_alias_or_duplicate_rewrite(self):
        root, book, _ = self.attempt(finish=True)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE game_campaign_attempts_v1 SET payload='{}'")
        with self.assertRaises(ValueError):
            book.finish(root)
        self.assertFalse(profile(self.db, self.home / "other").load(book.board, "two", 200))

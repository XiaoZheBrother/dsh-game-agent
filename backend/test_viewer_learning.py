import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from game_experience import GameExperience
from ra2_viewer import collect, review_by_owner
from viewer_learning import ViewerLearning, _digest, read_lessons


def put(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")


class ViewerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.runtime = self.home / "feiyu-runtime"
        self.duty = self.home / "bili-duty"
        self.play = self.home / "test-match"
        for p in (self.runtime, self.duty, self.play):
            p.mkdir()
        self.config = self.runtime / "viewer-games.json"
        put(self.config, {"enabled": True, "aliases": {"迷宫": ["maze"]}})
        put(self.duty / "feiyu-policy.json", {"accountUid": 123})
        self.work = "BV1abcdefgh9"
        put(self.duty / "guard-catalog.json", {"ownerUid": 123, "videos": [{"bvid": self.work}]})
        self.filename = self.runtime / "character.sqlite3"
        self.store = GameExperience(self.filename)
        with closing(sqlite3.connect(self.filename)) as db:
            db.executescript("""CREATE TABLE experiences(id TEXT PRIMARY KEY,kind TEXT,source TEXT,body TEXT,coverage TEXT);
                             CREATE TABLE viewer_game_inbox(id TEXT PRIMARY KEY,account TEXT,payload TEXT,state TEXT);""")
        self.origin = self.add("迷宫", "321", "颜色相同才通行")

    def add(self, game, cid, claim, account="123", channel="bilibili", work=None):
        work = work or self.work
        key = f"{channel}:{work}:{cid}"
        source = "viewer-comment:" + key
        href = (
            f"https://www.bilibili.com/video/{work}/#reply{cid}"
            if channel == "bilibili"
            else f"https://www.douyin.com/video/{work}?comment_id={cid}"
        )
        info = {"work": work, "channel": channel, "comment": cid, "url": href}
        body = dict(**info, text=claim)
        card = {
            "claim": claim,
            "tags": [game],
            "trusted": False,
            "origin": dict(**info, type="viewer-comment", source=source, ownerDigest=_digest(account)),
        }
        with closing(sqlite3.connect(self.filename)) as db, db:
            db.execute(
                "INSERT INTO experiences VALUES(?,'viewer-comment',?,?,'partial')",
                (source, href, json.dumps(body)),
            )
            db.execute(
                "INSERT INTO viewer_game_inbox VALUES(?,?,?,'candidate')",
                (key, account, json.dumps(dict(**body, account=account))),
            )
        self.store.record(game, "viewer-" + _digest([game, key, claim])[:32], source, "candidate", card)
        return source

    def start(self, session="a", game="迷宫", **kw):
        return ViewerLearning(game, session, home=self.home, **kw)

    def test_personal_read_keeps_all_slots_and_does_not_reopen_viewer_metadata(self):
        from unittest.mock import patch

        self.store.record("迷宫", "my-own", "native", "candidate", {"tags": ["迷宫"]})
        self.add("迷宫", "658", "门那边要停一下")
        with patch("viewer_learning.read_lessons", side_effect=AssertionError("already loaded")):
            own = self.store.recall("迷宫", ["迷宫"], limit=1, include_viewers=False)
        self.assertEqual([x["id"] for x in own], ["my-own"])
        self.assertTrue(self.store.recall("迷宫", ["迷宫"], limit=1)[0]["id"].startswith("viewer-"))

    def test_manual_book_does_not_lose_a_tip_due_to_scope_tag_mismatch(self):
        from viewer_actions import ActionBook

        deck = ActionBook(self.start(), automatic=False)
        personal = [{"id": "mine", "card": {"claim": "自己的经验"}}]
        self.assertEqual(self.store.recall("迷宫", ["时间紧"]), [])
        self.assertEqual(deck.read(personal, ["时间紧"]), personal)
        cards = deck.read(personal, ["时间紧"], requested=True)
        self.assertEqual(cards[0], personal[0])
        self.assertEqual(cards[1]["source"], self.origin)
        self.assertEqual(cards[1]["card"]["status"], "待验证")
        self.assertFalse(cards[1]["card"]["instruction"])
        self.assertEqual(deck.read(personal, ["时间紧"]), personal)
        # Even a manual read of the original card cannot double-inject the comment.
        self.assertEqual(len(deck.read(cards, [], requested=True)), 2)
        auto = ActionBook(self.start(), automatic=True)
        self.assertEqual(len(auto.read(personal, [])), 2)
        self.assertEqual(auto.read(personal, []), personal)
        self.assertEqual(len(auto.read(personal, [], requested=True)), 2)

    def test_legacy_adoption_cannot_be_inferred_after_the_fact(self):
        from viewer_actions import ActionBook

        book = self.start()
        deck = ActionBook(book, automatic=False)
        ref = book.items["V1"]["id"]
        use = {"id": ref, "expect": "门打开"}
        card = deck.read([], ["迷宫"], requested=True)
        outcome = {
            "id": "try-1/6",
            "action": "touch",
            "selectedTarget": 3,
            "dispatch": "sent",
            "executed": True,
            "actualEffect": {"open": False},
        }
        for session, attempt, changed in [
            ("other", "try-1", {}),
            ("a", "try-2", {}),
            ("a", "try-1", {"selectedTarget": 7}),
            ("a", "try-1", {"dispatch": "not_sent"}),
            ("a", "try-1", {"actualEffect": None}),
        ]:
            check = ActionBook(book, automatic=False)
            check.read([], [], requested=True)
            check.adopt(6, "try-1", "touch", 3, use, card)
            check.confirm(session, attempt, 6, {**outcome, **changed})
            self.assertFalse(book.trials)
        deck.confirm("a", "try-1", 6, outcome)
        deck.adopt(6, "try-1", "touch", 3, use, card)
        deck.confirm("a", "try-1", 6, outcome)
        self.assertFalse(book.trials)

    def test_legacy_grade_requires_a_delivered_source_an_explicit_expectation_and_actual_result(
        self,
    ):
        from viewer_actions import ActionBook

        book = self.start()
        for known, copied, expected in [
            (False, False, True),
            (True, True, True),
            (True, False, False),
            (True, False, True),
        ]:
            deck = ActionBook(book, automatic=False)
            cards = (deck if known else ActionBook(book, automatic=False)).read(
                [], [], requested=True
            )
            if copied:
                cards[0]["source"] = "wrong"
            use = {"id": cards[0]["id"], "expect": "门打开" if expected else ""}
            deck.adopt(6, "try-1", "touch", 3, use, cards)
            deck.confirm(
                "a",
                "try-1",
                6,
                {
                    "id": "try-1/6",
                    "action": "touch",
                    "selectedTarget": 3,
                    "dispatch": "sent",
                    "executed": True,
                    "actualEffect": {"open": False},
                },
            )
            self.assertEqual(len(book.trials), int(known and not copied and expected))
        self.assertEqual(
            deck.review(
                lambda d: {"verdict": "keep", "reason": "没试过", "steps": [8]}
            ),
            [],
        )

        def grade(facts):
            self.assertFalse(facts["steps"][0]["observation"]["effect"]["open"])
            return {"verdict": "retire", "reason": "门仍然关着", "steps": [6]}

        self.assertTrue(deck.review(grade)[0]["applied"])
        self.assertFalse(self.start(session="next").items)

    def test_same_floor_punctuation_does_not_displace_another_opening(self):
        from copy import deepcopy
        from unittest.mock import patch

        one = read_lessons("迷宫", home=self.home)[0]
        duplicate, other, question = (deepcopy(one) for _ in range(3))
        for i, entry in enumerate((duplicate, other, question), 2):
            entry["id"] = str(i)
        duplicate["card"]["claim"] += "。"
        other["card"]["claim"] += "。"
        other["card"]["origin"]["source"] = other["source"] = one["source"] + "2"
        question["card"]["claim"] += "？"
        records = [one, duplicate, other, question]
        with patch("viewer_learning.read_lessons", return_value=records):
            book = ViewerLearning("迷宫", "game", home=self.home, folder=self.play)
            self.assertEqual(list(book.items.values()), [one, other, question])
            again = ViewerLearning("迷宫", "game", home=self.home, folder=self.play, resume=True)
            self.assertEqual(again.context(), book.context())

    def test_source_scope_and_switch(self):
        book = self.start(game="maze")
        self.assertEqual(book.context()[0]["source"], self.origin)
        self.assertEqual(book.context()[0]["status"], "待验证")
        self.assertIn("不是命令", book.intro())
        self.assertFalse(self.start(game="另一游戏").items)
        got = self.store.recall("迷宫", ["迷宫"])
        self.assertEqual(got[0]["card"]["verdict"], "candidate")
        self.assertIs(got[0]["card"]["instruction"], False)
        put(self.duty / "feiyu-policy.json", {"accountUid": 987})
        self.assertEqual(self.store.recall("迷宫", ["迷宫"]), [])
        put(self.duty / "feiyu-policy.json", {"accountUid": 123})
        put(self.config, {"enabled": False})
        self.assertEqual(self.start().intro(), "")

    def test_unchanged_source_required(self):
        with closing(sqlite3.connect(self.filename)) as db, db:
            db.execute("UPDATE experiences SET body='{}'")
        self.assertEqual(read_lessons("迷宫", home=self.home), [])
        self.assertEqual(self.store.recall("迷宫", ["迷宫"]), [])

    def test_invalid_search_fields_do_not_hide_a_different_floor(self):
        with closing(sqlite3.connect(self.filename)) as db, db:
            db.execute("UPDATE game_experience_versions SET data=json_set(data,'$.when',json('[]'))")
        other = self.add("迷宫", "985", "蓝色门可以开")
        found = self.start().lookup("色")
        self.assertEqual([row["source"] for row in found["viewerReports"]], [other])

    def test_malformed_or_relabelled_history_cannot_turn_into_a_fact(self):
        b = self.start()
        self.trial(b)
        self.assertTrue(self.proposal(b)[0]["applied"])
        self.store.record("迷宫", "existing", "previous", "candidate", {"tags": ["迷宫"], "claim": "kept"})
        with closing(sqlite3.connect(self.filename)) as db, db:
            data = json.loads(
                db.execute("SELECT data FROM game_experience_versions WHERE verdict='keep'").fetchone()[0]
            )
            for bad in (
                json.dumps({**data, "evidence": True}),
                json.dumps({**data, "claim": "another claim"}),
                json.dumps({**data, "evidence": {"previous": "something", "actions": []}}),
                "invalid",
            ):
                db.execute("UPDATE game_experience_versions SET data=? WHERE verdict='keep'", (bad,))
                db.commit()
                self.assertEqual(self.start("b").context(), [])
                self.assertEqual([r["id"] for r in self.store.recall("迷宫", ["迷宫"])], ["existing"])

    def test_channel_and_verified_work(self):
        dy = self.home / "douyin-channel"
        dy.mkdir()
        work = "7711200011112222333"
        path = dy / "comment-guard.sqlite3"
        self.add("拼图", "7711200011112222999", "可以旋转", "bound", "douyin", work)
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""CREATE TABLE config(id integer, account text);
              INSERT INTO config VALUES(1, 'bound');
              CREATE TABLE work_scans(account text,work text);""")
            self.assertEqual(self.start(game="拼图").intro(), "")
            db.execute("INSERT INTO work_scans VALUES('bound',?)", (work,))
            db.commit()
            self.assertEqual(len(self.start(game="拼图").context()), 1)
            db.execute("UPDATE config SET account='other'")
            db.commit()
            self.assertFalse(self.start(game="拼图").items)

    def test_resume_is_not_a_new_game(self):
        first = self.start(folder=self.play)
        self.add("迷宫", "322", "换色后可重新通过")
        self.assertEqual(first.context(), self.start(folder=self.play, resume=True).context())
        self.assertEqual(len(self.start("b").context()), 2)
        self.assertEqual(self.start("b", folder=self.play, resume=True).context(), [])

    def test_on_demand_search_is_scoped_and_does_not_expand_the_intro_or_renumber_a_resume(self):
        from ra2_campaign import CampaignTools

        self.add("别的游戏", "400", "颜色相同就停下")
        for i in range(6):
            self.add("迷宫", str(500 + i), f"AB门需要图案{i}")
        book = self.start(folder=self.play)
        intro = book.intro()
        self.assertEqual(len(book.context()), 5)
        self.assertNotIn("颜色相同", intro)
        local = [{"source": "my-own"}]
        tools = CampaignTools(
            SimpleNamespace(actions=[]), SimpleNamespace(recall=lambda _: local), False, self.play
        )
        tools.viewer_book = book
        sample = SimpleNamespace(world={})
        first = tools.query("recall", {}, sample)
        self.assertEqual(first["ownExperience"], local)
        self.assertEqual(first["viewerReports"], book.context())
        self.assertEqual(first["viewerPage"]["nextPage"], 2)
        old = tools.query("recall", {"query": "颜色"}, sample)
        self.assertEqual([r["source"] for r in old["viewerReports"]], [self.origin])
        self.assertEqual(old["viewerReports"][0]["key"], "V7")
        page = tools.query("recall", {"page": 2}, sample)
        self.assertEqual(len(page["viewerReports"]), 2)
        self.assertEqual(page["viewerReports"][-1], old["viewerReports"][0])
        self.assertEqual(len(book.lookup("ａＢ", 2)["viewerReports"]), 1)
        for bad in ({"page": 0}, {"page": True}, {"query": ["颜色"]}, {"query": "无匹配"}):
            self.assertEqual(tools.query("recall", bad, sample)["viewerReports"], [])
        self.assertEqual(book.intro(), intro)
        self.add("迷宫", "800", "颜色改变后再走")
        continued = self.start(folder=self.play, resume=True)
        self.assertEqual(continued.lookup("颜色"), book.lookup("颜色"))
        self.assertEqual(len(self.start("b").lookup("颜色")["viewerReports"]), 2)

    def test_manual_experience_search_surfaces_older_cards_only_on_demand(self):
        from viewer_actions import ActionBook

        for i in range(5):
            self.add("迷宫", str(600 + i), f"找到出口{i}")
        b = self.start()
        deck = ActionBook(b, automatic=False)
        self.assertFalse(deck.read([], [], query="颜色"))
        self.assertEqual(len(deck.read([], [], requested=True)), 5)
        self.assertEqual(deck.last_page["nextPage"], 2)
        own = [{"id": "mine"}]
        self.assertEqual(deck.read(own, [], requested=True, query="未找到"), own)
        found = deck.read(own, [], requested=True, query="颜色")
        self.assertEqual(found, deck.read(own, [], requested=True, page=2))
        self.assertEqual(found[1]["source"], self.origin)
        self.assertEqual(found[1]["card"]["key"], "V6")
        self.assertEqual(deck.read(own, []), own)
        self.trial(b, expectation={"viewerLesson": "V6", "expect": "门打开"})
        self.assertFalse(b.trials)
        deck.adopt(6, "try-1", "touch", 3, {"id": found[1]["id"], "expect": "门打开"}, found)
        deck.confirm(
            "a",
            "try-1",
            6,
            {
                "id": "try-1/6",
                "action": "touch",
                "selectedTarget": 3,
                "dispatch": "sent",
                "executed": True,
                "actualEffect": {"open": False},
            },
        )
        self.assertEqual(list(b.trials), ["try-1/6"])
        self.assertIn("颜色相同才通行", b.prompt())
        self.assertNotIn("找到出口", b.prompt())
        self.assertTrue(
            deck.review(lambda _: {"verdict": "retire", "reason": "没有打开", "steps": [6]})[0][
                "applied"
            ]
        )
        self.assertFalse(self.start("b").lookup("颜色")["viewerReports"])

    def test_standalone_snapshot_when_all_initial_entries_are_retired(self):
        from unittest.mock import patch

        for i in range(5):
            self.add("迷宫", str(610 + i), f"临时入口{i}")
        with patch.dict("sys.modules", {"game_realtime": None}):
            original = self.start(folder=self.play)
        self.assertEqual(len(original.context()), 5)
        for i in range(5):
            fresh = self.start(session=f"other-{i}")
            self.trial(fresh)
            self.assertTrue(self.proposal(fresh, verdict="retire")[0]["applied"])
        resumed = self.start(folder=self.play, resume=True)
        self.assertEqual(resumed.context(), [])
        self.assertEqual(resumed.lookup()["viewerReports"][0]["key"], "V6")
        self.assertNotIn("颜色相同", resumed.intro())
        put(self.duty / "feiyu-policy.json", {"accountUid": 456})
        self.assertEqual(resumed.lookup()["viewerReports"], [])

    def trial(self, book, **extra):
        receipt = {"session": book.session, "action": "3.1", "id": "receipt-1", "confirmed": True}
        args = {
            "session": book.session,
            "action_id": "3.1",
            "expectation": {"viewerLesson": "V1", "expect": "门会打开"},
            "receipt": receipt,
            "observation": {"door": "open"},
        }
        book.observe(**{**args, **extra})

    def proposal(self, book, **extra):
        return book.finish(
            {
                "lessonReviews": [
                    {
                        "verdict": "keep",
                        "actions": ["3.1"],
                        "key": "V1",
                        "reason": "门的状态已经改变",
                        **extra,
                    }
                ]
            }
        )

    def test_no_adoption_failed_action_foreign_receipt_or_wrong_step(self):
        b = self.start()
        self.trial(b, expectation=None)
        self.trial(b, session="b")
        self.trial(b, observation={})
        for status in ("submitted", "failed", "not-sent"):
            self.trial(
                b, receipt={"confirmed": True, "status": status, "id": "bad", "session": "a", "action": "3.1"}
            )
        self.assertFalse(b.trials)
        self.assertEqual(b.prompt(), "")
        self.assertEqual(self.proposal(b), [])
        self.trial(b)
        self.assertEqual(self.proposal(b, actions=["3.2"]), [])
        self.assertEqual(self.proposal(b, key="V2"), [])
        self.assertEqual(self.proposal(b, verdict="revise"), [])
        put(self.duty / "feiyu-policy.json", {"accountUid": 456})
        self.assertEqual(self.proposal(b), [])

    def test_actual_evidence_revision_staleness_and_retirement(self):
        b = self.start(game="maze")
        self.assertNotIn("lastTrial", b.context()[0])
        stale = self.start("b")
        self.trial(b)
        self.trial(stale)
        self.assertTrue(self.proposal(b)[0]["applied"])
        self.assertEqual(self.proposal(b), [])
        self.assertEqual(self.proposal(stale), [])
        second = self.start("b")
        self.assertEqual(second.items["V1"]["card"]["evidence"]["actions"][0]["receipt"]["id"], "receipt-1")
        self.trial(second)
        self.assertTrue(
            self.proposal(
                second,
                verdict="revise",
                claim="两个格都同色才可通过",
                when="过门",
                expect="门打开",
                tags=["迷宫"],
            )[0]["applied"]
        )
        third = self.start("c")
        self.assertIn("重新验证", third.context()[0]["status"])
        self.assertEqual(
            third.context()[0]["lastTrial"],
            {"status": "上次执行已核实", "session": "b", "actions": ["3.1"], "review": "门的状态已经改变"},
        )
        self.assertEqual(third.lookup()["viewerReports"], third.context())
        self.assertEqual(third.context()[0]["source"], self.origin)
        self.trial(third)
        self.assertTrue(self.proposal(third, verdict="retire")[0]["applied"])
        self.assertEqual(self.start("d").context(), [])
        self.assertEqual(self.store.recall("迷宫", ["迷宫"]), [])
        with closing(sqlite3.connect(self.filename)) as db:
            self.assertEqual(
                db.execute("SELECT verdict FROM game_experience_versions ORDER BY rowid").fetchall(),
                [("candidate",), ("keep",), ("revise",), ("retire",)],
            )
            self.assertEqual(db.execute("SELECT count(*) FROM experiences").fetchone()[0], 1)

    def test_campaign_native_command_and_actual_result_must_agree(self):
        self.add("红警2", "55", "要找空地才能放建筑")
        cell = {"x": 7, "y": 4}
        request = {
            "method": "place-building",
            "params": {"type": "A", "cells": [cell]},
            "expectation": {"viewerLesson": "V1", "expect": "建筑放好"},
        }
        sent = {
            "action": "place",
            "commandId": "c",
            "type": "A",
            "sessionId": "match",
            "observedFrame": 10,
            "cell": cell,
        }
        native = [
            {"at": 1, "phase": "send", "request": "r", "params": sent},
            {
                "at": 2,
                "phase": "settled",
                "request": "r",
                "commandId": "c",
                "result": {"commandId": "c", "state": "submitted"},
            },
        ]
        receipt = {
            "status": "confirmed",
            "settled": [{"id": "c", "action": "place", "state": "submitted"}],
            "events": [
                {"event": "placement-submitted", "type": "A", "cell": cell, "commandId": "c"},
                {
                    "event": "building-confirmed",
                    "building": {"id": "B", "cell": cell, "type": "A", "relation": "self"},
                },
            ],
        }
        events = [
            {"key": "2.1", "status": "queued", "origin": 9, "request": request},
            {"key": "2.1", "status": "closed", "receipt": receipt},
        ]

        def run(owner=None):
            for name, data in (("dispatch", events), ("native", native)):
                (self.play / (name + ".jsonl")).write_text(
                    "".join(json.dumps(v) + "\n" for v in data), "utf8"
                )
            book = self.start("match", "红警2")
            collect(book, self.play, lambda *_: None, owner_of=owner)
            return book

        self.assertEqual(run().trials["2.1"]["observation"]["building"], "B")
        sent["sessionId"] = "another"
        self.assertFalse(run().trials)
        sent["sessionId"] = "match"
        native.append(native[0])
        self.assertFalse(run().trials)
        native.pop()
        receipt["events"].pop()
        self.assertFalse(run().trials)
        receipt["events"].append({"event": "placement-not-confirmed"})
        self.assertFalse(run().trials)
        receipt["events"][-1] = {
            "event": "building-confirmed",
            "building": {
                "id": "B",
                "type": "A",
                "cell": cell,
                "relation": "self",
            },
        }
        for i in range(5):
            self.add("红警2", str(700 + i), f"提示{i}")
        request["expectation"]["viewerLesson"] = "V6"
        self.assertFalse(run().trials)
        found = self.start("match", "红警2").lookup("空地")

        def delivered(role, step, payload):
            item = {"tool": "recall", "answer": payload, "request": {"query": "空地"}}
            line = {"role": role, "input": {"role": role, "step": step, "toolsReturned": [item]}}
            put(self.play / "inputs.jsonl", line)

        def decided(role, step, name="choices"):
            put(self.play / (name + ".jsonl"), {"role": role, "step": step, "decision": {"steps": []}})

        owner = {1: "base", 2: "base", 3: "base"}.get
        delivered("front", 1, found)
        decided("front", 1)
        self.assertFalse(run(owner).trials)
        delivered("base", 3, found)
        decided("base", 3)
        self.assertFalse(run(owner).trials)
        delivered("base", 1, {"viewerReports": [{"key": "V6"}]})
        decided("base", 1)
        self.assertFalse(run(owner).trials)
        delivered("base", 2, found)
        # The last input log can survive a cut connection before the actor ever reads it.
        self.assertFalse(run(owner).trials)
        decided("front", 2)
        self.assertFalse(run(owner).trials)
        decided("base", 2, "commits")
        self.assertEqual(run(owner).trials["2.1"]["key"], "V6")
        decided("base", 1)
        delivered("base", 1, found)
        self.assertEqual(run(owner).trials["2.1"]["key"], "V6")

    def test_only_acting_role_sees_and_reviews_its_trial_in_the_original_session(self):
        b = self.start()
        self.trial(b)
        b.observe(
            session="a",
            action_id="7.1",
            expectation={"viewerLesson": "V1", "expect": "开门"},
            receipt={"session": "a", "action": "7.1", "id": "receipt-2", "confirmed": True},
            observation={"door": "open"},
        )
        parties = {}
        for name in ("front", "base", "speaker"):
            member = Mock()
            member.role.controls = name != "speaker"
            member.actor.thread = "original-" + name
            # Intentionally refer to a different decision maker's action.
            member._ask.return_value = json.dumps(
                {
                    "lessonReviews": [
                        {
                            "key": "V1",
                            "actions": ["7.1" if name == "front" else "3.1"],
                            "verdict": "retire",
                            "reason": "不符合预期",
                        }
                    ]
                }
            )
            parties[name] = member
        board = Mock()
        board.owner_of.side_effect = lambda n: {3: "front", 7: "base"}[n]
        trace = Mock()
        review_by_owner(b, SimpleNamespace(loops=parties, board=board), SimpleNamespace(session="a"), trace)
        parties["speaker"]._ask.assert_not_called()
        self.assertNotIn("7.1", parties["front"]._ask.call_args.args[0])
        self.assertNotIn("3.1", parties["base"]._ask.call_args.args[0])
        self.assertEqual(trace.call_count, 2)
        self.assertEqual(self.start("next").items["V1"]["verdict"], "candidate")
        self.assertEqual(trace.call_args.args[0], "viewer-reviews")

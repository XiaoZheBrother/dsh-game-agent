"""Match an adopted recommendation with what actually reached the goal, even after a resume."""

import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from game_realtime import Sample
from game_session_log import SessionLog
from ra2_viewer import collect
from viewer_learning import ViewerLearning


class ArrivalAudit(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dest = dict(x=12, y=15)
        self.native, self.dispatch, self.events = [], [], []
        self.inputs = []
        self.command("2.1", ["a"], 10)
        self.arrive(["a"], 0)
        self.early = self.sample(15, a=(18, 15))
        self.at = self.sample(80, a=(12, 15))

    def command(self, key, actors, tick, action="move", state="submitted"):
        params = dict(action=action, cell=self.dest)
        if len(actors) == 1:
            method = "act"
            params["unit"] = actors[0]
        else:
            method = "order-group"
            params["units"] = actors
        req = dict(method=method, params=params)
        if key == "2.1":
            req["expectation"] = dict(viewerLesson="V1", expect="抵达指定位置")
        uid = "order-" + key
        sent = dict(**params, observedFrame=tick, sessionId="run", commandId=uid)
        self.native.extend([
            dict(phase="send", request=key, at=tick, params=sent),
            dict(phase="settled", request=key, at=tick+.1, commandId=uid, result=dict(commandId=uid, state=state)),
        ])
        ack = dict(status=state, commandId=uid, checkedFrame=tick, settled=[dict(id=uid, action=action, state=state)])
        self.dispatch.extend([
            dict(status="queued", at=tick-.1, key=key, request=req, origin=tick-2),
            dict(status="closed", at=tick+.2, key=key, receipt=ack),
        ])

    def arrive(self, ids, radius):
        self.events = [dict(kind="arrived", key="2.1", destination=self.dest, ids=ids, radius=radius, tick=80, at=80.)]

    @staticmethod
    def sample(tick, **coords):
        owned = {
            k: dict(id=k, cell=dict(x=x, y=y), relation="self", owner=0)
            for k, (x, y) in coords.items()
        }
        return dict(sessionId="run", frame=tick, owned=owned, player=0)

    def write(self, *samples, suffix=""):
        with gzip.open(self.root / f"observations{suffix}.jsonl.gz", "wt", encoding="utf8") as f:
            for sample in samples:
                f.write(json.dumps(dict(at=float(sample["frame"]), frame=sample["frame"], delta=[sample]))+"\n")

    def collect(self):
        book = ViewerLearning("game", "run", home=self.root)
        book.items = {"V1": {"source": "original"}}
        for key in ("dispatch", "native", "events", "inputs"):
            (self.root / f"{key}.jsonl").write_text(
                "".join(json.dumps(row)+"\n" for row in getattr(self, key)), encoding="utf8"
            )
        log = []
        collect(book, self.root, lambda stream, row: log.append((stream, row)))
        self.assertEqual(log[-1][1]["canReview"], bool(book.trials))
        return book.trials.get("2.1", {}).get("observation")

    def test_expired_short_observation_does_not_hide_later_verified_arrival(self):
        self.inputs = [{"input": {
            "outcomes": [{"id": "2.1", "laterObservation": {"frame": [8, 15], "moved": ["a"]}}],
            "now": {"frame": 15, "mine": [["a", "U", 18, 15]]},
        }}]
        self.write(self.sample(1, a=(19, 15)))
        self.write(self.early, self.at, suffix=".resume-456")
        observation = self.collect()
        self.assertEqual(observation["frame"], 80)
        self.assertEqual(observation["positions"], {"a": {"x": 12, "y": 15}})
        self.assertEqual(observation["radius"], 0)
        self.assertEqual(self.collect(), observation)

    def test_group_uses_exact_live_arrival_contract_and_all_units_at_once(self):
        self.native.clear()
        self.dispatch.clear()
        self.command("2.1", ["a", "b", "c", "d"], 10)
        self.arrive(["c", "d", "b", "a"], 2)
        early = self.sample(15, a=(22, 15), b=(23, 15), c=(20, 15), d=(21, 15))
        late = self.sample(80, a=(12, 15), b=(14, 14), c=(12, 13), d=(11, 16))
        self.write(early, late)
        result = self.collect()
        self.assertEqual(result["radius"], 2)
        self.assertEqual(result["maxDistance"], 2)
        self.assertEqual(len(result["positions"]), 4)
        late["owned"]["c"]["cell"]["y"] = 12
        self.write(early, late)
        self.assertIsNone(self.collect())
        self.events[0]["radius"] = 3
        self.assertIsNone(self.collect())
        self.dispatch[0]["request"]["arrivalRadius"] = 3
        self.assertEqual(self.collect()["radius"], 3)
        late["owned"].pop("b")
        self.write(early, late)
        self.assertIsNone(self.collect())

    def test_do_not_trust_unmatched_event_or_cross_match_target(self):
        self.write(self.early, self.at)
        event = self.events[0]
        for change in (dict(tick=79), dict(ids=["other"]), dict(key="4.1"), dict(radius=1),
                       dict(destination={"x": 13, "y": 15}), dict(at=5.), dict(session="else")):
            with self.subTest(change=change):
                self.events = [{**event, **change}]
                self.assertIsNone(self.collect())
        self.events = [event, event]
        self.assertIsNone(self.collect())
        self.events = [event]
        for bad in (dict(sessionId="else"), dict(frame=79), dict(owned={}), dict(terminal=True)):
            self.write(self.early, {**self.at, **bad})
            self.assertIsNone(self.collect())
        self.at["owned"]["a"].update(owner=1, relation="enemy")
        self.write(self.early, self.at)
        self.assertIsNone(self.collect())

    def test_arrival_can_emit_after_sampling_and_before_next_order_in_the_same_tick(self):
        self.write(self.early, self.at)
        self.events[0]["at"] += 0.001
        self.assertIsNotNone(self.collect())
        self.command("3.1", ["a"], 80)
        self.native[2]["at"] += 0.013
        self.assertIsNotNone(self.collect())
        # A command sent before the event is already in force even if its receipt arrives later.
        self.native[2]["at"] = 80.0
        self.assertIsNone(self.collect())

    def test_legacy_outcome_cannot_bypass_replacement_or_an_archived_nonarrival(self):
        self.events.clear()
        self.inputs = [{"input": {
            "outcomes": [{"id": "2.1", "laterObservation": {"frame": [8, 80], "moved": ["a"]}}],
            "now": {"frame": 80, "mine": [["a", "U", 12, 15]]},
        }}]
        self.assertIsNotNone(self.collect())
        self.command("3.1", ["a"], 40)
        self.assertIsNone(self.collect())
        self.write(self.early, self.at)
        self.events = [dict(kind="arrived", key="3.1", ids=["a"], destination=self.dest, radius=0, tick=80, at=80.)]
        self.assertIsNone(self.collect())
        self.events.clear()
        self.native = self.native[:2]
        self.dispatch = self.dispatch[:2]
        self.assertIsNone(self.collect())

    def test_partial_replacement_cannot_be_used_as_proof_or_ignored(self):
        self.write(self.early, self.at)
        self.command("3.1", ["a", "b"], 40)
        self.dispatch[-1]["receipt"]["status"] = "partial"
        self.assertIsNone(self.collect())

    def test_no_credit_after_loss_or_replacement_not_even_for_same_destination(self):
        self.write(self.early, self.sample(34), self.at)
        self.assertIsNone(self.collect())
        self.write(self.early, self.at)
        self.command("3.1", ["b"], 16)
        self.command("3.2", ["a"], 18, state="rejected")
        self.command("3.3", ["a"], 83)
        self.assertIsNotNone(self.collect())
        self.command("3.4", ["a", "b"], 32)
        self.assertIsNone(self.collect())

    def test_native_receipt_and_real_movement_required(self):
        self.write(self.early)
        self.assertIsNone(self.collect())
        self.write(self.sample(15, a=(12, 15)), self.at)
        self.assertIsNone(self.collect())
        self.write(self.early, self.at)
        self.native[0]["params"]["sessionId"] = "different"
        self.assertIsNone(self.collect())
        self.native[0]["params"]["sessionId"] = "run"
        self.native[1]["result"]["state"] = "rejected"
        self.assertIsNone(self.collect())
        self.native[1]["result"]["state"] = "submitted"
        self.command("3.1", ["a"], 90)
        self.dispatch[-1]["receipt"] = self.dispatch[1]["receipt"]
        self.assertIsNone(self.collect())

    def test_live_final_sample_available_before_actor_review_and_log_still_writable(self):
        out = SessionLog(self.root, lambda world: world)
        try:
            for row in [self.early, self.at]:
                out.later(out.sample, Sample("run", row["frame"], row, at=float(row["frame"])))
            out.seal_samples()
            self.assertEqual(self.collect()["frame"], 80)
            out("reviews", {"ok": True})
        finally:
            out.close()
        self.assertTrue(json.loads((self.root / "reviews.jsonl").read_text())["ok"])

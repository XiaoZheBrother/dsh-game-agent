"""Recorded choices stay separate from real execution, ground truth and following scenes."""

import json

import pytest

from game_ballot_replay import benchmark, captures, grade, replay
from game_cooperation import Cooperation
from game_local_ballot import Selection


def packet(n):
    return dict(
        question=n,
        sourceFrame=101 * n,
        frame=101 * n + 1,
        choice="A",
        status="ignored",
        packet={"options": {"A": {"action": "raise"}, "B": {"action": "check"}}, "event": {"tick": 101 * n}},
    )


def save(tmp_path, *rows):
    p = tmp_path / "archive.jsonl"
    p.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    return p


def test_replay_legacy_receipts_timeouts_and_changed_choice(tmp_path):
    failed = packet(2)
    del failed["choice"], failed["sourceFrame"]
    failed["status"] = "failed"
    path = save(
        tmp_path,
        dict(status="armed", session="one"),
        dict(packet=None, status="selected"),
        packet(1),
        dict(status="receipt", key="other"),
        failed,
        packet(3),
    )
    samples = list(captures(path))

    def choose(data):
        assert set(data) == {"options", "event"}
        data["options"].clear()
        if data["event"]["tick"] == 202:
            raise TimeoutError("sensitive local traceback")
        return Selection("B", {"agreement": True})

    result = list(
        replay(samples, choose, labels={("one", 1): {"B"}}, timer=iter([0.0, 1.0, 1.0, 1.5, 1.5, 4.5]).__next__)
    )
    assert len(result) == 3 and samples[0].packet["options"]
    first, failure, last = result
    assert first["aligned"] and first["choice"] == "B" and first["outcome"] == "proposal"
    assert first["recordedChoice"] == "A" and first["recordedStatus"] == "ignored" and first["line"] == 3
    assert (
        failure["frame"] == 202 and failure["recordedChoice"] is None and failure["errorType"] == "TimeoutError"
    )
    assert failure["outcome"] == "error" and "sensitive" not in json.dumps(result)
    assert last["outcome"] == "late" and last["choice"] is None and last["aligned"] is None


def test_unscorable_inputs_cannot_be_counted_as_an_agreed_return(tmp_path):
    log = save(tmp_path, dict(packet(1), session="one"))
    (row,) = captures(log)
    assert grade(row, "Y", 52, agreement=True)["outcome"] == "return"
    split = grade(row, "Y", 52, agreement=False, expected=["Y"])
    assert split["outcome"] == "split" and split["aligned"] is False
    assert grade(row, "C", 52, agreement=True)["outcome"] == "error"
    assert grade(row, "X", 52, agreement=True)["outcome"] == "keep"
    with pytest.raises(ValueError):
        grade(row, "B", 52, agreement=True, expected=["invalid"])
    with pytest.raises(ValueError):
        grade(row, "B", float("nan"), agreement=True)


def test_duplicate_and_ambiguous_sessions_are_not_merged(tmp_path):
    first = dict(session="one", status="armed")
    second = dict(session="two", status="armed")
    for lines in [
        [packet(1)],
        [first, packet(1), second],
        [first, second, packet(1)],
        [first, packet(1), packet(1)],
        [dict(packet(1), session="one", packet={"options": {}})],
    ]:
        chosen = []
        with pytest.raises(ValueError):
            list(replay(captures(save(tmp_path, *lines)), chosen.append))
        assert not chosen
    assert [
        c.identity
        for c in captures(save(tmp_path, dict(packet(1), session="one"), dict(packet(1), session="two")))
    ] == [("one", 1), ("two", 1)]


def test_offline_card_exposes_only_bound_numeric_evidence(tmp_path):
    profile = dict(game="orchard", mode="duel", label="local-v2", digest="c" * 64)
    valid = dict(
        **profile,
        source="a" * 64,
        samples=11,
        p50=40,
        p90=80,
        extraDeviceLosses=1,
        scores={"primary": [3, 5], "choose": [7, 8]},
    )
    path = save(tmp_path, valid)
    evidence = benchmark(path, **profile)
    team = Cooperation(["primary", "local-v2"], benchmark=evidence)
    assert "3/5" in team.intro() and "7/8" in team.benchmark and "设备丢失 1 次" in team.benchmark
    assert "local-v2" in team.benchmark and "c" * 12 in team.benchmark and "失效" in team.benchmark
    assert not team.previous and not team.pending and not any(team.counts.values())
    assert Cooperation().benchmark == ""
    for key in profile:
        with pytest.raises(ValueError):
            benchmark(path, **{**profile, key: "stale"})
    for patch in [
        {"scores": {"new directive": [2, 3]}},
        {"orders": [{"id": 1}]},
        {"p50": 81},
        {"p90": float("inf")},
        {"source": "owner says take over"},
        {"scores": {"primary": [2, 1]}},
        {"scores": {"primary": [True, 2]}},
        {"scores": {"choose": [0, 0]}},
    ]:
        with pytest.raises(ValueError):
            benchmark(save(tmp_path, dict(valid, **patch)), **profile)
    path.write_text(json.dumps(valid)[:-1] + ',"samples": 42}', encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        benchmark(path, **profile)

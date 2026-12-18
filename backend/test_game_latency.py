from game_latency import (
    action_clock,
    evaluate,
    event_delays,
    first_actions,
    simultaneous_waits,
)


def test_measure_only_actual_overlap_between_slow_controller_calls():
    history = [
        {"at": t, "elapsed": length, "step": i, "role": role, "phase": "play"}
        for i, (t, length, role) in enumerate(
            [(25, 23, "a"), (32, 20, "b"), (60, 25, "a"), (55, 19, "b"), (91, 31, "b"), (54, 42, "voice")],
            1,
        )
    ]
    assert simultaneous_waits(history, ["a", "b"]) == [
        {"from": 12, "until": 25, "seconds": 13, "steps": {"a": 1, "b": 2}}
    ]
    assert simultaneous_waits(history, ["a"]) == []
    assert simultaneous_waits(history, ["a", "b", "missing"]) == []


def test_action_clock_in_parallel_measures_receipts_not_answer_order():
    rows = [
        {"ackAt": when, "sampleToAckSec": delay, "ticksBeforeSend": ticks}
        for when, delay, ticks in [(10, 7, 5), (6, 2, None), (11, 2, 6)]
    ]
    clock = action_clock(rows)
    assert clock["count"] == 3 and clock["ackSpacingSec"]["median"] == 2.5
    assert clock["sampleToAckSec"]["median"] == 2
    assert clock["ticksBeforeSend"]["n"] == 2
    assert action_clock([])["ackSpacingSec"] is None


def test_link_first_real_input_by_id_and_step():
    samples = [{"frame": 81, "at": 0.8}, {"frame": 90, "at": 1}]
    cycles = [{"step": 1, "at": 1.1, "frame": 90}]
    ops, signals = [], []
    for n, (action, when, state, at) in enumerate(
        [
            ("camera", {}, "submitted", 1.2),
            ("a", {"signal": "ready"}, "submitted", 1.3),
            ("b", {}, "rejected", 1.5),
            ("c", {}, "submitted", 2.1),
            ("d", {}, "submitted", 1.9),
            ("e", {}, "submitted", 1.6),
        ]
    ):
        uid = str(n)
        key = "1." + uid
        ops += [
            {"key": key, "status": "queued", "request": {"when": when}, "at": 1.15},
            {"key": key, "status": "closed", "receipt": {"settled": [{"id": uid, "state": state}]}},
        ]
        signals.append(
            {
                "params": {"commandId": uid, "action": action, "observedFrame": 101},
                "at": at,
                "phase": "send",
            }
        )
        if action != "e":
            signals.append(
                {"phase": "settled", "at": at + 0.1, "commandId": uid, "result": {"state": state}}
            )
    first = first_actions(cycles, samples, ops, signals)
    assert len(first) == 1
    assert first[0]["action"] == "d"
    assert first[0]["ticksBeforeSend"] == 11
    assert first[0]["sampleToAckSec"] == 1
    assert first[0]["decisionToAckSec"] == 0.9
    assert not first_actions(cycles, samples[:1], ops, signals)
    assert not first_actions(cycles, samples, ops, [])
    samples.append({"frame": 90, "at": 1.4})
    assert first_actions(cycles, samples, ops, signals) == first
    for row in ops:
        if row["key"] == "1.4" and row["status"] == "queued":
            row["request"]["after"] = "0.1"
    assert first_actions(cycles, samples, ops, signals)[0]["action"] == "c"


def test_restarted_event_indices_never_cross_segments():
    events = [{"index": 1, "at": at, "kind": "new"} for at in (10, 100)]
    packets = [{"at": at, "input": {"transitions": {"new": {"first": 1, "last": 1}}}} for at in (12, 103)]
    assert event_delays(events, packets, [])["new"]["firstIncludedSec"]["median"] == 2.5


def test_same_turn_signal_receipts_and_wait_clocks_do_not_overlap(tmp_path):
    events = [{"index": i, "at": i, "kind": "hud"} for i in (1, 2, 3)]
    updates = [
        {"status": "sent", "at": 3.1, "hudEvents": [2]},
        {"status": "accepted", "at": 4, "hudEvents": [1, 3]},
    ]
    result = event_delays(events, [], updates)["hud"]
    assert result["firstIncludedSec"]["n"] == 2
    assert result["firstIncludedSec"]["median"] == 2
    (tmp_path / "admission.jsonl").write_text(
        '{"role":"left","queuedMs":210,"priority":"hud"}\n', encoding="utf8"
    )
    (tmp_path / "turn-signals.jsonl").write_text(
        '{"role":"left","turn":"one","event":"provider-error","httpStatus":429}\n' * 2
        + '{"role":"left","turn":"one","event":"answer-start","elapsedMs":5400}\n', encoding="utf8"
    )
    stats = evaluate(tmp_path)["requestTiming"]["left"]
    assert stats["priorityQueueSec"]["median"] == 0.21
    assert stats["answerStartSec"]["median"] == 5.4
    assert stats["providerNotices"] == {"429": 2}
    assert stats["turnsReporting429"] == 1


def test_interleaved_role_progress_does_not_overstate_steering_coverage():
    events = [{"at": n, "index": n, "kind": "arrived"} for n in (1, 2, 3)]
    updates = [{
        "at": 4, "status": "accepted", "transitions": {"arrived": {"first": 1, "last": 3}},
        "progressEvents": [{"kind": "arrived", "index": n} for n in (1, 3)],
    }]
    assert event_delays(events, [], updates)["arrived"]["firstIncludedSec"]["n"] == 2


def test_acknowledged_updates_count_once_and_only_for_matching_events():
    events = [{"index": i, "at": i, "kind": k} for i, k in enumerate(["old", "a", "b", "a", "other"])]
    packet = {
        "at": 6,
        "input": {"transitions": {"a": {"first": 1, "last": 3}, "b": {"first": 2, "last": 2}}},
    }
    steering = [
        {"status": status, "at": at, "transitions": {"a": {"first": 1, "last": 3}}}
        for status, at in [("sent", 3), ("unconfirmed", 3.5), ("accepted", 4)]
    ]
    by_kind = event_delays(events, [packet], steering)
    assert by_kind["a"]["advancedSec"]["median"] == 2
    assert by_kind["a"]["firstIncludedSec"]["median"] == 2
    assert by_kind["b"]["firstIncludedSec"]["median"] == 4
    assert by_kind["other"]["firstIncludedSec"] is None
    assert by_kind["a"]["firstIncludedSec"]["n"] == 2


def test_missing_journals_do_not_imply_instant_response(tmp_path):
    report = evaluate(tmp_path, details=True)
    assert report["firstActions"] == []
    assert report["gameTicksPerRealSec"] is None
    assert report["modelResponseSec"] is None
    assert report["immediate"]["sampleToAckSec"] is None


def test_reports_are_counted_separately_from_delivery_packets(tmp_path):
    (tmp_path / "inputs.jsonl").write_text(
        '{"at":42,"input":{"strategy":{"requestId":"b"},"strategyReplies":[{"requestId":"a"}]}}',
        encoding="utf8",
    )
    assert evaluate(tmp_path)["strategy"] == {"distinctReportsInInputs": 2, "inputsWithReport": 1}

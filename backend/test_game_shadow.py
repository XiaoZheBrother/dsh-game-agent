"""Real observations, model suggestions, controller inputs and native orders stay distinct."""

import json
import threading
from time import monotonic
from types import SimpleNamespace as NS

import game_response_review
import game_shadow
import game_cooperation
from game_local_advice import Advisory
from game_local_ballot import Selection
from ra2_attention import Priorities
from test_game_delegation import news
from test_realtime_delivery import eventually


def test_read_only_proposals_have_parameters_and_never_a_native_order():
    obs = Priorities()
    obs.actions = {"move"}
    a = news(1, clock=monotonic())
    obs.observe(a, [])
    b = news(2, hp=65, clock=monotonic())
    for k in ("owned", "entities"):
        b.world[k][0]["cell"]["x"] = 2
    item = obs.observe(b, [dict(kind="damage", ids=["u"], index=4)])[1][0]
    brief = obs.brief(b, "A", item)
    packet = dict(candidates={"A": item}, brief=brief)
    logs = []
    choice = Selection(
        "A1",
        {"proposal": dict(action="move", suggest="untrusted text", signal="damage")},
    )
    side = Advisory(lambda _: choice, obs, lambda name, row: logs.append(row))
    side.ended = threading.Event().is_set
    side.invalidate(b)
    side.offer(b, packet, "u")
    worker = threading.Thread(target=side.model, daemon=True)
    worker.start()
    try:
        eventually(lambda: bool(logs))
        r = logs[-1]
        shadow = r["shadow"]
        assert r["status"] == "suggestion" and shadow["state"] == "candidate"
        assert shadow["intent"] == {
            "action": "move",
            "subject": "u",
            "cell": {"x": 1, "y": 2},
        }
        assert shadow["readOnly"] and "method" not in shadow
        assert game_shadow.simulation(r, None, obs)["state"] == "unverified"
        hidden = news(4, hidden=True)
        assert (
            game_shadow.simulation(dict(r, at=hidden.at), hidden, obs)["state"]
            == "changed"
        )
        assert (
            game_shadow.simulation(r, news(3, session="another"), obs)["state"]
            == "unverified"
        )
    finally:
        side.close()
        worker.join(1)


def test_no_controls_or_future_data_in_generic_trace():
    row = dict(
        frame=7,
        sampleAt=1.0,
        at=2.0,
        session="play",
        subject="node",
        packet=dict(candidates=dict(A=dict(id="node")), brief={"for": "A"}),
        proposal=dict(action="hold"),
    )
    obs = NS(
        simulate=lambda packet, proposal, s: dict(
            state="keep", intent={"action": "hold"}
        )
    )
    view = NS(at=2.1, tick=8, session="play")
    assert game_shadow.simulation(row, view, obs)["state"] == "unverified"
    view.at = 1.5
    assert game_shadow.simulation(row, view, obs)["state"] == "keep"
    assert game_shadow.simulation(row, view, NS())["state"] == "unverified"


def test_window_history_contains_only_bounded_nested_counters():
    s = dict(
        profile=["model", "local"],
        qwen={},
        fixed={},
        paceMs={},
        windows=game_shadow.windows([]),
    )
    assert game_cooperation.clean_summary(s) == s
    for bad in (
        {"id": "x"},
        {"earlierCandidate": 1},
        {"earlierInput": True},
        {"leftWithoutOrder": -3},
    ):
        assert (
            game_cooperation.clean_summary(dict(s, windows={**s["windows"], **bad}))
            is None
        )


def test_shadow_is_never_an_order_or_a_claim_of_survival(tmp_path):
    def put(name, *rows):
        (tmp_path / (name + ".jsonl")).write_text(
            "".join(json.dumps(r) + "\n" for r in rows), "utf8"
        )

    put(
        "events",
        dict(at=10, tick=9, index=3, kind="hit", ids=["u", "v", "w"]),
        dict(at=12, tick=11, index=4, kind="gone", ids=["u", "v", "w"]),
    )
    a = dict(
        at=10.2,
        frame=9,
        session="m",
        sampleAt=10,
        status="suggestion",
        subject="u",
        proposal={"signal": "hit", "action": "step"},
        suggestion="step",
        shadow=dict(
            state="candidate", readOnly=True, intent=dict(subject="u", action="step")
        ),
    )
    put(
        "local-advice",
        dict(a, id=7, proposal={"signal": "other"}),
        dict(a, id=3),
        dict(a, id=10, subject="v", at=12.1),
        dict(a, id=8, subject="w", session="other"),
    )
    opinion = dict(id=3, subject="u", sourceFrame=9)
    put(
        "inputs",
        dict(
            at=10.25,
            role="observer",
            input={"localAttention": {"opinionOnly": opinion}},
        ),
        dict(
            at=10.26,
            role="actor",
            input={"localAttention": {"opinionOnly": dict(opinion, sourceFrame=30)}},
        ),
    )
    put(
        "steering",
        dict(
            status="rejected",
            step=7,
            at=10.4,
            frame=10,
            localOpinions=[3],
            role="actor",
        ),
        dict(
            status="accepted",
            step=7,
            at=10.5,
            frame=10,
            localOpinions=[3],
            role="actor",
        ),
    )
    report = game_response_review.collect(
        tmp_path,
        "m",
        incidents={"hit"},
        left="gone",
        subjects=lambda req: [],
        recipient="actor",
    )
    u, v, w = report["cases"]
    assert u["qwen"]["id"] == 3 and u["qwen"]["inputMs"] == 500
    assert u["qwen"]["beforeExitMs"] == 1800 and "order" not in u
    assert v["qwen"]["beforeExitMs"] == -100
    assert "qwen" not in w
    assert report["windows"] == dict(
        incidents=3,
        leftWithoutOrder=3,
        earlierOpinion=1,
        earlierInput=1,
        earlierCandidate=1,
    )
    assert u in game_response_review.examples(report)


def write(root, name, *rows):
    (root / (name + ".jsonl")).write_text(
        "".join(json.dumps(r) + "\n" for r in rows), "utf8"
    )


def collect(path):
    return game_response_review.collect(
        path,
        "m",
        incidents={"hit"},
        left="gone",
        recipient="actor",
        subjects=lambda r: r["params"].get("units", []),
    )


def test_second_opinion_or_trigger_in_one_incident_and_rejoined_id(tmp_path):
    e = dict(kind="hit", ids=["u"], at=1, index=1, tick=1)
    again = dict(e, at=3, tick=3, index=3)
    write(
        tmp_path,
        "events",
        e,
        again,
        dict(e, kind="gone", at=5, index=4, tick=4),
        dict(e, at=7, index=5, tick=9),
    )
    p = dict(
        frame=1,
        session="m",
        status="suggestion",
        subject="u",
        proposal={"signal": "hit", "action": "continue"},
    )
    write(
        tmp_path,
        "local-advice",
        dict(p, id=1, at=1.2),
        dict(
            p,
            id=2,
            frame=3,
            at=3.4,
            proposal={"signal": "hit", "action": "guard"},
            shadow={"state": "candidate", "readOnly": True},
        ),
    )
    write(
        tmp_path,
        "steering",
        dict(
            status="accepted", step=1, at=3.6, frame=3, role="actor", localOpinions=[2]
        ),
    )
    facts = collect(tmp_path)
    assert len(facts["cases"]) == 2
    assert facts["windows"]["earlierCandidate"] == facts["windows"]["earlierInput"] == 1
    assert (
        facts["cases"][0]["qwen"]["id"] == 1
        and facts["cases"][0]["firstInput"]["id"] == 2
    )
    grant = dict(via="qwen-mission", id="task", grantStep=2, question=1, trigger=3)
    write(tmp_path, "local-control", dict(grant, status="offered", event=again))
    write(
        tmp_path,
        "dispatch",
        dict(
            status="queued",
            key="3.1",
            at=3.25,
            origin=3,
            request=dict(
                method="issue",
                params=dict(units=["u"], action="guard"),
                delegated=grant,
            ),
        ),
        dict(
            status="closed",
            key="3.1",
            at=5.1,
            receipt=dict(status="submitted", settled=[dict(id="A", state="submitted")]),
        ),
    )
    write(
        tmp_path,
        "native",
        dict(
            at=3.7, phase="send", params=dict(sessionId="m", commandId="A", units=["u"])
        ),
    )
    facts = collect(tmp_path)
    assert facts["windows"]["leftWithoutOrder"] == 0
    order = facts["cases"][0]["order"]
    assert (
        order["ms"] == 2700
        and order["sourceEvent"] == 3
        and order["timeKind"] == "send"
    )


def test_partial_batch_uses_settled_native_members_only(tmp_path):
    write(
        tmp_path,
        "events",
        dict(kind="hit", ids=["u", "v"], at=1, index=1, tick=1),
        dict(kind="gone", ids=["u", "v"], at=3, index=2, tick=3),
    )
    items = [dict(action="guard", units=[i]) for i in "uv"]
    write(
        tmp_path,
        "dispatch",
        dict(
            status="queued",
            key="4.1",
            at=1.2,
            origin=1,
            request=dict(method="batch", params=dict(orders=items)),
        ),
        dict(
            status="closed",
            key="4.1",
            at=4,
            receipt=dict(
                status="partial",
                settled=[
                    dict(id="A", state="rejected"),
                    dict(id="B", state="submitted"),
                ],
            ),
        ),
    )
    write(
        tmp_path,
        "native",
        *(
            dict(
                at=2 + n * 0.1,
                phase="send",
                params=dict(sessionId="m", commandId=i, **items[n]),
            )
            for n, i in enumerate("AB")
        ),
    )
    facts = collect(tmp_path)
    u, v = facts["cases"]
    assert (
        "order" not in u
        and v["order"]["ms"] == 1100
        and v["order"]["receipt"] == "submitted"
    )
    assert facts["windows"]["leftWithoutOrder"] == 1

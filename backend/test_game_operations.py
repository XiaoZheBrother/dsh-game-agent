from copy import deepcopy

from game_operations import Operations
from ra2_operations import public_line
from test_game_delegation import lab as lab  # noqa: PLC0414 - pytest fixture
from test_game_delegation import news


def sample(t, prod=None, cash=300, n=1, x=0, hp=90):
    s = news(t + 1, hp=hp, clock=10 + t)
    b = s.world
    b.update(cash=cash, sidebar=[{"type": "T", "tab": 3}, {"type": "P", "tab": 0}], production=[])
    if prod is not None:
        b["production"] = [{"type": "T", "progress": prod, "total": 50}]
    if n == 0:
        b["owned"] = []
    if n == 2:
        b["owned"].append(dict(deepcopy(b["owned"][0]), id="new", health=90, cell={"x": x, "y": 2}))
    return s


def test_only_real_capacity_transitions_emit_and_packet_matches_observation():
    desk = Operations(public_line)
    s = sample(0)
    assert not desk.observe(s)
    assert not desk.observe(sample(1, 0))
    t = sample(2, 30)
    desk.observe(t)
    assert desk.read(t)["lanes"]["3"]["active"] == ["T"]
    assert not desk.observe(sample(3, 49))
    s4 = sample(4, n=2)
    events = desk.observe(s4)
    assert events == [{"kind": "capacity-open", "ids": ["3"]}]
    assert not desk.observe(sample(5, n=2))
    assert desk.read(s)["lanes"]["3"]["idleSec"] == 0
    assert desk.read(t)["cashDelta"] == 0 and desk.read(t)["joined"] == {}
    assert desk.read(s4)["joined"] == {"T": 1}
    assert desk.read(s4)["buildSec"]["T"] == 3
    assert not hasattr(desk, "execute")


def test_non_rts_observations_track_idle_departures_and_no_history_leak():
    def project(world):
        return {
            "cash": world["cash"],
            "lanes": {"paint": ["ink"]},
            "active": {},
            "members": {s["id"]: ("ink", s["health"], None) for s in world["owned"]},
        }

    desk = Operations(project)
    desk.observe(sample(0))
    a = sample(5, cash=600, n=0)
    assert desk.observe(a) == [{"kind": "capacity-loss", "ids": ["ink"]}]
    data = desk.read(a)
    assert data["departed"] == {"ink": 1} and data["cashDelta"] == 300
    assert "buildSec" not in data and "travelSec" not in data
    assert data["lanes"]["paint"]["idleSec"] == 5
    assert desk.read(news(6, session="other", clock=15)) is None
    assert desk.read(sample(3)) is None
    later = sample(70, cash=600, n=0)
    desk.observe(later)
    assert desk.read(later)["departed"] == {}
    assert desk.read(later)["cashDelta"] == 0


def test_cost_and_duration_are_measured_and_hold_is_not_idle():
    desk = Operations(public_line)
    a = sample(0, 30)
    a.world["production"][0]["onHold"] = True
    desk.observe(a)
    assert "idleSec" not in desk.read(a)["lanes"]["3"]
    desk.observe(sample(2, n=2))
    assert "buildSec" not in desk.read(sample(2, n=2))
    desk.observe(sample(3, 0))
    desk.observe(sample(4, 20))
    desk.observe(sample(6, 46))
    desk.observe(sample(7, n=2, x=21))
    desk.observe(sample(8, n=2, x=19))
    desk.observe(sample(9, n=2, x=17, hp=40))
    a = sample(10, n=2, x=15, hp=40)
    desk.observe(a)
    assert desk.read(a)["buildSec"] == {"T": 4}
    assert desk.read(a)["travelSec"]["T"] == 10
    assert desk.read(a)["pressure"]["ageSec"] == 1
    assert desk.read(a)["lanes"]["3"]["idleSec"] == 3


def test_shared_operational_view_does_not_issue_commands(lab):
    t = lab
    for s in [sample(1, 0), sample(2, 45), sample(3, n=2)]:
        t.rt.publish(s)
    e = next(e for e in t.rt.events if e["kind"] == "capacity-open")
    for role in ("front", "base"):
        loop = t.crew.loops[role]
        pkt = loop.prepare_packet(
            {"now": {}, "outcomes": [], "outstanding": [], "waitingForObservation": []}, s
        )
        assert pkt["operations"]["joined"] == {"T": 1}
        assert loop.watch._event(e, s, {}, set()) is (role == "base")
    assert not t.writes

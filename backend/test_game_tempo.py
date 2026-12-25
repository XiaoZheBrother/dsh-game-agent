"""The same world events must not cost more decision cycles at a slower game speed."""
from types import SimpleNamespace as NS

import pytest

import game_tempo
from game_updates import update
from test_game_contingency import table as table


@pytest.mark.parametrize("rate", [12, 15, 20])
def test_wait_for_progress_uses_ticks_but_danger_is_immediate(table, rate):
    t = table
    t.rt.reference_hz = 20
    t.primary.watch.last_progress = 1/20
    t.clock[0] += 6
    t.update(61)
    t.primary.watch.sleep({"durationMs":0, "reviewMs":5000},len(t.rt.events),[])
    assert not t.primary.watch.wake.get("checkProgress")
    t.clock[0] += 40/rate
    s = t.update(101)
    assert game_tempo.stationary(t.rt, s, NS(unchanged_tick=1)) == 5
    t.primary.watch.sleep({"reviewMs":5000}, len(t.rt.events), [])
    assert t.primary.watch.wake["reason"] == "review"
    pos = len(t.rt.events)
    t.update(102)
    t.rt.emit("damage", ids=["blue"], tick=102)
    t.primary.watch.sleep({"stopOn":["damage"], "reviewMs":5000}, pos, [])
    assert t.primary.watch.wake["reason"] == "damage"


def test_explicit_wait_uses_wall_time_even_in_pause(table,monkeypatch):
    table.rt.reference_hz = 20
    table.primary.watch.last_progress = .05
    def advance(seconds):
        assert 0 < seconds <= 1
        table.clock[0] += seconds
        assert table.clock[0]<105
    monkeypatch.setattr(table.rt.cv, "wait",advance)
    table.primary.watch.sleep({"durationMs": 2200}, len(table.rt.events), [])
    assert table.clock[0] == pytest.approx(102.2)
    assert table.primary.watch.wake["reason"] == "requested"


def test_grouped_review_cannot_outwait_the_wall_clock_lease(table):
    t=table
    t.rt.reference_hz=20
    w=t.a.watch
    w.group_seconds=30
    w.lifetime=90
    w.arm(t.rt.latest,len(t.rt.events),dict(requestId="x",advice=dict(reviewOn=[dict(event="joined")])))
    t.rt.emit("joined",ids=["blue"],tick=2)
    t.clock[0]+=1
    s=t.update(2)
    assert w.due(s) == (True,None)
    t.clock[0]+=45
    s=t.update(230)
    assert w.due(s)[1]["requestId"] == "x"


def test_same_step_anchor_suffices_despite_lost_intermediate_reports():
    roster = [[str(i), "npc", i, 100] for i in range(50)]
    base = dict(step=9, role="x", now=dict(frame=100, actors=roster, cash=15, sidebar=[1,2]),
                localControl=dict(active=[{"id":"a"}], recent=["b"], info="shared"*30), replyFormat="long" * 100)
    altered = {**base, "now": dict(frame=102, actors=roster[1:]+[["new", "npc", 3, 30]], cash=15),
               "localControl": dict(active=[],info="shared"*30), "transitions":{"damage":1}}
    delta = update(base, altered, ("actors",))
    assert delta["now"]["actorsDelta"] == dict(put=[["new","npc",3,30]],out=["0"])
    assert "now.sidebar" in delta["relative"]["clear"]
    assert delta["localControl"]["active"] == [] and "localControl.recent" in delta["relative"]["clear"]
    assert delta["transitions"] == altered["transitions"]
    latest = {**altered, "now":dict(frame=103, actors=roster, cash=30)}
    latest.pop("localControl")
    d = update(base, latest, ("actors",))
    assert d["now"] == dict(frame=103,cash=30) and "localControl" in d["relative"]["clear"]
    assert base["now"]["actors"] == roster
    for foreign in (dict(latest,step=10),dict(latest,role="y"),dict(latest,now=dict(frame=80))):
        assert update(base,foreign) is foreign
    ambiguous = dict(latest,now=dict(frame=104,actors=roster+[roster[-1]]))
    assert update(base,ambiguous,("actors",))["now"]["actors"] == ambiguous["now"]["actors"]


def test_edit_maps_game_only_and_keeps_narration_intact():
    clip = game_tempo.Playback(5, 45, 50, 15, 20)
    assert clip.at(50) == 40 and clip.at(5) == 5 and clip.at(25) == 20
    assert list(clip.voices([(25,3),(28,1),(48,2)])) == [(20,23),(23,24),(38,40)]
    assert clip.sections() == [(0.,5,1.),(5,45,4/3),(45,50,1.)]
    with pytest.raises(ValueError):
        game_tempo.Playback(10,11,10,20,15)

import json
from copy import deepcopy
from types import SimpleNamespace as NS

import pytest
from game_advisor import parse_advice, _coalesce
from game_loop import Loop
from game_realtime import Sample
from game_survey import SearchJournal, Survey
from game_world import SpatialHistory
from ra2_campaign_memory import CampaignMemory
from test_game_contingency import table as _table
from test_game_delegation import lab as _lab, news, contact
from test_realtime_delivery import eventually

table, lab = _table, _lab


def test_ordinary_vote_waits_for_observation_changed_facts_and_urgent_votes_pass(lab):
    a = lab.actor
    s = news(2, extra=[contact()])
    lab.rt.publish(s)
    a.begin_cycle(s)
    vote = dict(signal="contact", urgent=False, action="inspect", id=1, subject="e")
    raw = {}
    lab.crew.board.sidecar = NS(current=lambda _: raw, close=lambda: None)
    packet = dict(now=dict(frame=2, inViewOthers=[["e", "Z", 7, "unknown", 4, 8]]))
    assert not a.tools.delivered_contacts(s, dict(inViewOthers=[["e","Z",7,"enemy",4,8]]))
    assert not a.tools.delivered_contacts(s, dict(inViewOthers=[["e","Z",7,"unknown",4,7]]))
    a.prepare_supplement(deepcopy(packet), s)
    raw["opinionOnly"] = vote
    assert a.new_advice(s) is None and a.new_advice(s) is None
    assert len([r for k,r in lab.messages if k == "attention-merged"]) == 1
    raw["otherOpinions"] = [dict(vote, id=2, urgent=True)]
    assert a.new_advice(s)["localAttention"]["opinionOnly"]["id"] == 2
    assert a.prepare_supplement(deepcopy(packet), s)["localAttention"]["opinionOnly"] == vote
    raw["opinionOnly"] = dict(vote, id=3)
    raw.pop("otherOpinions")
    lab.rt.publish(news(3, extra=[dict(contact(), cell=dict(x=4, y=7))]))
    assert a.new_advice(s)
    assert not lab.writes


def scenario():
    timeline = SpatialHistory()
    journal = SearchJournal(None, timeline.coverage)
    campaign = CampaignMemory(None, "game", [])
    campaign.survey = Survey({}, timeline.coverage, "game")
    def look(n, x, visit=False, key="a", owner="enemy"):
        def piece(uid, kind, name, side, x):
            return dict(id=uid, kind=kind, type=name, relation=side, cell={"x":x,"y":0})
        mine = [piece("u","vehicle","cart","self",x)] if x is not None else []
        objects = [piece(key,"building","wall",owner,8)]
        if visit:
            objects.append(piece("z","building","port","neutral",20))
        timeline.add("game",n,mine,mine+objects)
        return Sample("game",n,dict(owned=mine,entities=mine+objects),clock=n)
    def issue(step, key="a", status="submitted"):
        journal.consume(dict(status="queued",key=step,request=dict(method="act",
                            params=dict(unit="u",target=key,action="tap"))))
        journal.consume(dict(status="closed",key=step,receipt=dict(status=status)))
    return campaign, look, issue


def test_explicit_neutral_goal_survives_camera_stage_and_temporary_change_of_focus():
    c, look, issue = scenario()
    s = look(1,1,True)
    def report(s, role="front"):
        return c.course(role, s)
    spec = {"type":"port","byTypes":["cart"]}
    c.adopt(s,dict(objective=spec,trackTypes=["wall"],milestone="A"),report(s))
    s = look(2,5)
    assert "port" not in report(s)["offscreen"]
    first = report(s)["sites"][0]
    assert first["relationAtLastSight"]=="neutral" and first["inView"] is False
    assert first["lastSeen"]==1 and first["distance"]==[["cart",15,15,2]]
    assert "z" not in str(first) and "sites" not in report(s,"base")
    issue("4.1")
    issue("4.2")
    issue("5.1",status="rejected")
    assert "reconsider" not in report(s)
    c.adopt(s,dict(trackTypes=[],milestone="B"),report(s))
    s = look(3,4,key="b")
    issue("6.1",key="b")
    r = report(s)
    assert r["stage"]["milestone"]=="B"
    assert r["reconsider"]["orders"]==["4.1","6.1"]
    assert r["sites"][0]["distance"]==[["cart",16,15,2]]
    issue("7.1",key="b")
    assert report(s)["reconsider"]==r["reconsider"]
    c.adopt(s,dict(objective={"type":"port","cell":[11,12]}),report(s))
    assert "reconsider" not in report(s) and not report(s)["objectiveObserved"] and "sites" not in report(s)
    c.adopt(s,dict(objective=spec),report(s))
    s = look(4,7,key="b")
    assert "reconsider" not in report(s)
    s = look(5,None,key="b")
    assert report(s)["sites"][0]["distance"]==[["cart",None,13,4]]
    c.adopt(s,dict(objective=None),report(s))
    assert "sites" not in report(s)
    assert "sites" not in report(look(6,3))
    assert not report(s)


def test_no_unsighted_guide_position_is_an_observation():
    c, look, _ = scenario()
    s = look(1,1)
    c.adopt(s,dict(objective={"type":"port","cell":[100,2]}),c.course("strategy",s))
    r = c.course("front",look(2,2,True))
    assert not r["objectiveObserved"] and "sites" not in r
    assert parse_advice('{"goal":"watch","objective":null}', course=True)["objective"] is None
    for invalid in ['{"type":"x","action":"move"}', '{"type":"x","cell":[1,true]}', '{"type":"x","byTypes":[""]}']:
        with pytest.raises(ValueError):
            parse_advice('{"goal":"watch","objective":'+invalid+'}', course=True)


def test_recycled_ids_do_not_relocate_or_attribute_a_receipt_to_an_old_site():
    c, look, _ = scenario()
    s = look(1,1,True)
    c.adopt(s,dict(objective={"type":"port"}),c.course("front",s))
    book = c.survey.coverage.search
    book.consume(dict(status="queued",key="1.1",request=dict(method="act",
                      params=dict(action="visit",target="z",unit="u"))))
    s = look(2,1,key="z")
    book.consume(dict(status="closed",key="1.1",receipt=dict(status="submitted")))
    old = c.course("front",s)["sites"][0]
    assert not old["inView"] and old["lastSeen"]==1 and not old["attempts"]


def test_restart_restores_only_accepted_observation_goals_at_acceptance(tmp_path):
    c, look, _ = scenario()
    s = look(1,0,True)
    m = c.course("front", s)
    row = dict(kind="strategy", status="available", session="game", frame=1, at=3, mission=m,
               advice=dict(milestone="stage", goal="follow", objective=dict(type="port",byTypes=["cart"]),
                           reviewOn=[{"event":"x"}], tasks=[{"id":"not-a-goal"}]))
    rows = [dict(row, status="stale", at=1),dict(row, kind="guide", at=2),row,
            dict(row, at=4, session="other", advice=dict(goal="foreign", objective=None)),
            dict(row, at=4, advice=dict(goal="bad", objective={"type":"wall","action":"tampered"}))]
    (tmp_path/"strategy.jsonl").write_text("\n".join(map(json.dumps,rows)), encoding="utf8")
    run = c.replay_plans(tmp_path, c.survey.coverage.search.replay([]))
    run(2, before_frame=2)
    assert "sites" not in c.course("front",look(2,19)) and not c.goals.goal
    run(3, before_frame=3)
    before = c.course("front",look(3,8))
    run(4, before_frame=4)
    state = c.course("front",look(4,6))
    assert state["sites"][0]["distance"] == [["cart",14,12,3]]
    assert state["stage"]["goal"] == "follow" and "reviewOn" not in state and "tasks" not in state
    loop, packet = NS(mission_before=before), dict(mission=state)
    Loop.mission_delta(loop,packet)
    assert "objective" not in packet["mission"]
    packet = dict(mission=dict(frame=5))
    Loop.mission_delta(loop,packet)
    assert packet["mission"]["sites"]==[] and packet["mission"]["objective"] is None


def test_site_change_coalesces_with_other_signals_and_only_requests_review(table):
    t = table
    r = dict(frame=1, sequence=1, orders=["1.1","2.1"])
    signal = dict(requestId="strategy-one",when={"event":"damage"})
    assert _coalesce({"reconsider":r},signal)==_coalesce(signal,{"reconsider":r})==dict(signal,reconsider=r)
    t.a.campaign_memory = NS(attach=lambda *a: None)
    t.a.strategy_due = lambda: False
    for i in range(1,6):
        s = t.update(i+1)
        t.a.observe(s,i,dict(now=dict(frame=s.tick),mission=dict(reconsider=r)))
        eventually(lambda: t.a.current(t.rt.latest))
    assert len(t.calls)==1 and t.calls[0]["reviewFor"]=={"reconsider":r}
    assert not t.a.pending and not t.rt.by_id

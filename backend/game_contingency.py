"""Read-only, actor-chosen strategy review. No command or grant parser here."""

import game_conditions
import game_tempo
import game_supply


class StrategyWatch:
    """Latch the first matching observation, even while a model is busy.

    Publish, arm, peek and take all share the observation lock. The latch is
    separate from the adapter event journal: it can never trigger a write.
    """

    def __init__(self, rt, roles, tools, lifetime, local, *, group_seconds=0):
        self.rt, self.lifetime = rt, lifetime
        self.supply = getattr(getattr(rt, "operations", None), "supply", None)
        self.pending_focus = {}
        self.owners = {name for name, role in roles.members.items() if role.controls}
        self.events = set(getattr(tools, "supported_events", ()) or getattr(tools, "wake", ()))
        self.events -= {"handoff", "local-return", "advice"}
        self.rules, self.signal = [], None
        self.group_seconds = min(group_seconds, lifetime/2)
        self.deferred = None
        self.cursor = 0
        self.deadline = float("-inf")
        self.brief = (
            "\n在 kind=strategy 时，同时考虑接下来有没有值得提前应对的变化。"
            "你可以选择不变、修改或放弃先前想法。无需按时间重复下令。"
            "除了基础文本，还可以有两个数组。contingencies:[{owner,if,consider}]，分别是负责分工、可能局面、应对想法，均为文本。"
            "负责分工可选 " + ",".join(sorted(self.owners)) + "。这是交给操作者判断的提议，不能授权。"
            "已确定的条件动作由操作者自己提交 steps 里的 react，命中无需再次推理。"
            + (f"需现场选择时可提议让副官判断，是否授权和范围仅由 {roles.primary} 决定。" if local else "")
            + "outstanding 和 localControl 如有才是当前登记情况。"
            "另可选 reviewOn:[{event,subject?}]，任选事件 " + ",".join(sorted(self.events))
            + "，可用 subject 指定单个 ID 或用 subjects 数组指定任一 ID。任一条件新命中就重看一次，代替建议有效期内的例行复查。"
            "reviewFor 是触发重看的历史信号，以最新现场为准。省略或空数组沿用一般观察。"
            + ('\n也可在 reviewOn 放 {"test":{"path":["字段","ID","属性"],"lte":数值}}，用公开事实从不成立到成立的变化。'
               '路径按可见信息填写。比较选 eq/ne/lt/lte/gt/gte，也可用 {"count":"集合名","where":测试,"gte":数量} 或 {"all":[测试,...]}、{"any":[测试,...]}。'
               + getattr(tools, "fact_help", "") if callable(getattr(rt.driver, "facts", None)) else "")
        )

        if self.supply:
            self.brief += game_supply.FOLLOW
            self.events.update((game_supply.EVENT, game_supply.MET))
        if self.group_seconds:
            self.brief += (
                "\n全局复查关注任务推进和未解问题。没有指定对象的常规 receipt、arrived、joined、left-view"
                "在全局复查间隔内合并；失败、受击、新接触、对象订阅和事实条件照常即时。"
                "若确实需要单条即看，在对应的 reviewOn 事件项加 immediate:true。"
            )

    def validate(self, rows, rules):
        if not isinstance(rows, list) or not isinstance(rules, list):
            raise ValueError("contingencies and reviewOn must be arrays")
        for row in rows:
            if (not isinstance(row, dict) or set(row) != {"owner", "if", "consider"}
                    or not all(isinstance(v, str) and v.strip() for v in row.values())
                    or row["owner"] not in self.owners):
                raise ValueError("expected controller name, situation and suggestion")
        for rule in rules:
            if self.group_seconds and isinstance(rule, dict) and rule.get("immediate") is True and "event" in rule:
                rule = {k:v for k,v in rule.items() if k != "immediate"}
            if (not isinstance(rule, dict) or set(rule) not in ({"event"}, {"event", "subject"}, {"event", "subjects"}, {"test"})
                    or ("event" in rule and (not isinstance(rule["event"], str) or rule["event"] not in self.events))):
                raise ValueError("expected a public event with optional subject or one test")
            game_conditions.validate_rule(rule, self.rt.driver)

    def arm(self, sample, cursor, report):
        rules = report["advice"].get("reviewOn", [])
        self.source = report["requestId"]
        self.cursor = cursor
        self.deadline = sample.clock + self.lifetime
        self.release_at = game_tempo.routine(self.rt, sample) + self.group_seconds
        self.release_wall = sample.clock + self.lifetime / 2
        self.deferred = None
        self.signal = None
        self.rules = rules
        self.levels = {}
        if rules:
            self.observe(sample, baseline=True)
            if self.rt.latest is not sample or len(self.rt.events) != cursor:
                self.observe(self.rt.latest)

    def observe(self, sample, *, baseline=False):
        try:
            self._observe(sample, baseline)
        except (KeyError, ValueError, TypeError, AttributeError, IndexError, OverflowError, RuntimeError) as exc:
            # A failed optional observation must not take down the sampler.
            self.rules, self.signal = [], None
            self.rt.log("strategy-watch", dict(requestId=self.source, frame=sample.tick,
                                                status="unavailable", error=type(exc).__name__))

    def _observe(self, sample, baseline):
        if not self.rules or self.signal or self.rt.end.is_set():
            return
        if self.rt.clock() >= self.deadline or sample.world.get("terminal"):
            self.rules = []
            return
        changes = () if baseline else self.rt.events[self.cursor:]
        facts = None
        for i, rule in enumerate(self.rules):
            source = {}
            if "event" in rule:
                matches = (e for e in changes if game_conditions.event_matches(e, rule))
                event = next(matches, None)
                if not event:
                    continue
                if (self.group_seconds and set(rule) == {"event"}
                        and rule["event"] in ("receipt", "arrived", "joined", "left-view")):
                    if rule["event"] == "receipt":
                        failed = next((e for e in changes if e["kind"] == "receipt"
                                       and e.get("status") not in ("submitted","confirmed","observed")), None)
                    else:
                        failed = None
                    if not failed:
                        if not self.deferred:
                            self.deferred = (sample.clock, {
                                "requestId": self.source, "when": rule, "grouped": True,
                                "frame": event.get("tick") or sample.tick, "event": event["index"],
                            })
                        continue
                    event = failed
                source = {"event": event["index"]}
            else:
                if facts is None:
                    facts = self.rt.driver.facts(sample)
                level = game_conditions.level(rule["test"], facts)
                if level is None:
                    continue
                previous, self.levels[i] = self.levels.get(i), level
                if not level or previous is not False:
                    continue
            frame = event.get("tick") if source else None
            self.observed_at = sample.clock
            self.signal = dict(requestId=self.source, when=rule,
                               frame=frame if type(frame) is int else sample.tick, **source)
            break
        if not baseline:
            self.cursor = len(self.rt.events)
            if not self.signal and self.deferred and (game_tempo.routine(self.rt, sample) >= self.release_at
                                                      or self.rt.clock() >= self.release_wall):
                self.observed_at, self.signal = self.deferred

    def on_focus(self, sample, event):
        """A changed concern survives unrelated reports and does not consume reviewOn."""
        key = (event["kind"], tuple(event["ids"]))
        detail = {k: event[k] for k in ("question", "until", "sinceFrame", "status") if k in event}
        self.pending_focus[key] = dict(when={"event": event["kind"]}, ids=event["ids"],
                                       frame=sample.tick, event=event["index"], clock=sample.clock, **detail)
        if len(self.pending_focus) > 24:
            self.pending_focus.pop(next(iter(self.pending_focus)))

    def due(self, sample, *, take=False, through=None):
        with self.rt.cv:
            if not self.rt.end.is_set() and self.pending_focus:
                seen = [k for k, item in self.pending_focus.items()
                        if item["frame"] <= sample.tick and item["clock"] <= sample.clock
                        and (through is None or item["event"] <= through)]
                if seen:
                    group = [self.pending_focus[k] for k in seen]
                    simultaneous = (self.rules and self.signal and self.observed_at <= sample.clock
                                    and self.rt.clock() < self.deadline and self.signal["frame"] <= sample.tick
                                    and (through is None or self.signal.get("event", 0) <= through))
                    alert = self.signal if simultaneous else group[-1]
                    if take:
                        for key in seen:
                            del self.pending_focus[key]
                        if simultaneous:
                            self.signal, self.rules = None, []
                    return True, dict(alert, concerns=group)
            if not self.rules or self.rt.end.is_set() or self.rt.clock() >= self.deadline:
                return False, None
            if (not self.signal or self.observed_at > sample.clock or self.signal["frame"] > sample.tick
                    or (through is not None and self.signal.get("event", 0) > through)):
                return True, None
            signal = self.signal
            if take:
                self.signal, self.rules = None, []
            return True, signal

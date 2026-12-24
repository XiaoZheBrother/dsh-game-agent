"""Read-only supply observations and actor-owned questions across plan changes.

This module never sees a game action. Adapters identify observed supply links,
not a policy. A balance increase is not evidence of its cause.
"""

from collections import deque
from copy import deepcopy
from math import isfinite

import game_conditions

EVENT = "supply-review"
MET = "focus-met"
BRIEF = (
    " operations.supply 是可见的生产与补给证据。capacity 只表示有生产选项或在制项，"
    "mode 为可见途径 possible、有限 finite、外部 external 或 unknown，不能推断地图规则。"
    "links 为适配器报告的供给环节和数量，passive 是可见的其他来源数量。"
    "riseCount 只累计实际观测到的余额上升次数，sinceRiseSec 为距上次秒数。缺测不跨段计数。"
    "windowFlow 为当前连续观测窗口内余额涨跌的次数与金额，"
    "收支会抵消，来源未知。"
    "open 是持续缺环或待核对事项，不因下令、一次入账或改口头计划而消失。"
    "supply-review 只在持续缺环或环节变化时通知，环节齐备仍要结合实际效果。"
    "follow 是全局侧自己保留的未决问题。focus-met、supply-review 和 advice 仅可唤醒复查，不能作为指令触发器或取消条件。"
)
FOLLOW = (
    "\n可选 follow:[{id,question,until}]，在 strategy 报告中保留自己的跨阶段问题。"
    "until 使用公开事实比较式，针对 operations 中字段或其中的 cash、counts（当前在册数量）。"
    "问题持续至实测条件满足或你改变目标。省略保持，传数组整体替换，[] 主动结束。"
    "focus-met 只说明条件成立。若决定不再关注某个自动提示，可用 dismiss:[{id,reason}]，"
    "只影响本次 open 编号，不会改变原始数据和其他授权。"
)


def _text(value, size):
    return isinstance(value, str) and value.strip() and len(value) <= size


def validate(report):
    """Validate the whole proposal before adopting any part of it."""
    for field, fields in (("follow", {"id", "question", "until"}), ("dismiss", {"id", "reason"})):
        rows = report.get(field, [])
        if not isinstance(rows, list) or len(rows) > 8:
            raise ValueError("expected a short list of observations")
        seen = set()
        for item in rows:
            if (
                not isinstance(item, dict)
                or item.keys() != fields
                or not _text(item["id"], 64)
                or item["id"] in seen
                or not _text(item.get("question", item.get("reason")), 180)
            ):
                raise ValueError("invalid or duplicate observation ticket")
            seen.add(item["id"])
            if field == "follow":
                game_conditions.validate_test(item["until"])


class SupplyWatch:
    """Session-owned by Operations. Notification is edge triggered, facts persist."""

    def __init__(self, window):
        self.window = window
        self.pending = {}
        self.follow = {}
        self.closed = {}
        self.last = None
        self.last_rise = None
        self.rises = 0
        self.latest_change = {}
        self.serial = 0
        self.history = deque()
        self.flow = dict(ups=0, up=0, downs=0, down=0)

    def gap(self):
        self._balance_gap()
        for row in self.pending.values():
            row["span"] = None

    def _balance_gap(self):
        self.last = self.last_rise = None
        self.history.clear()
        for k in self.flow:
            self.flow[k] = 0

    def adopt(self, report, shown, frame):
        validate(report)
        if "follow" in report:

            def entry(item):
                old = self.follow.get(item["id"])
                if old and old["condition"] == item:
                    return old
                return {"condition": deepcopy(item), "fromFrame": frame}

            self.follow = {
                item["id"]: entry(item) for item in report["follow"] if self.closed.get(item["id"], -1) < frame
            }
            self.closed = {k: v for k, v in self.closed.items() if v >= frame}
        for item in report.get("dismiss", []):
            for row in self.pending.values():
                if row["id"] == item["id"] and row["id"] in shown and row["frame"] <= frame and row.get("open"):
                    row["dismissed"] = item["reason"]

    def _links(self, sample, info, result):
        clock = sample.clock
        signals = []
        # Report both halves explicitly. Never infer a missing link from missing data.
        links = info.get("links") or {}
        if not isinstance(links, dict) or info.get("mode") != "possible" or not result["capacity"]:
            links = {}
        for key, link in links.items():
            if (
                not isinstance(link, dict)
                or not link
                or not all(type(n) is int and n >= 0 for n in link.values())
            ):
                if key in self.pending:
                    self.pending[key]["span"] = None
                continue
            missing = sorted(k for k, n in link.items() if not n)
            row = self.pending.get(key)
            if row and (not any(link.values()) or missing != row["missing"]):
                del self.pending[key]
                if row.get("open"):
                    self.latest_change = dict(
                        id=row["id"], frame=sample.tick, link=key, status="changed" if missing else "complete"
                    )
                    if not row.get("dismissed"):
                        signals.append(dict(kind=EVENT, ids=[row["id"]], status=self.latest_change["status"]))
                row = None
            if not missing or not any(link.values()):
                continue
            if row is None:
                self.serial += 1
                row = self.pending[key] = dict(
                    id=f"{sample.tick}-{self.serial}", link=key, frame=sample.tick, span=clock, missing=missing
                )
            if row["span"] is None:
                row["span"] = clock
            if clock - row["span"] >= self.window and not row.get("open"):
                row["open"] = True
                signals.append(dict(kind=EVENT, ids=[row["id"]], status="unresolved"))
        for key in self.pending.keys() - links.keys():
            self.pending[key]["span"] = None
        for row in self.pending.values():
            if not row.get("open") or row.get("dismissed"):
                continue
            item = {k: row[k] for k in ("id", "frame", "link", "missing")}
            if row["span"] is None:
                item["unknown"] = True
            else:
                item["observedSec"] = round(clock - row["span"], 1)
            result.setdefault("open", []).append(item)
        if self.latest_change:
            result["lastChange"] = dict(self.latest_change)
        return signals

    def observe(self, sample, data, summary, counts):
        clock, cash = sample.clock, data["cash"]
        if self.last and (clock < self.last[0] or clock - self.last[0] > self.window):
            self.gap()
        comparable = self.last is not None and self.last[1] is not None
        if type(cash) in (float, int) and isfinite(cash):
            if comparable and cash != self.last[1]:
                change = cash - self.last[1]
                key = "up" if change > 0 else "down"
                if change > 0:
                    self.rises += 1
                    self.last_rise = clock
                self.flow[key + "s"] += 1
                self.flow[key] += abs(change)
                self.history.append((self.last[0], key, abs(change)))
        else:
            cash = None
            self._balance_gap()
        while self.history and clock - self.history[0][0] > self.window:
            _, key, amount = self.history.popleft()
            self.flow[key + "s"] -= 1
            self.flow[key] -= amount
        self.last = (clock, cash)
        events = []
        if data.get("supply") is not None:
            info = data["supply"]
            supply = dict(info, capacity=bool(data["lanes"] or data["active"]))
            if cash is not None:
                supply["riseCount"] = self.rises
                if comparable:
                    supply["windowFlow"] = self.flow.copy()
            else:
                supply["balanceUnknown"] = True
            if self.last_rise is not None:
                supply["sinceRiseSec"] = round(clock - self.last_rise, 1)
            events.extend(self._links(sample, info, supply))
            summary["supply"] = supply
        else:
            for row in self.pending.values():
                row["span"] = None
        if self.follow:
            facts = dict(summary, cash=cash)
            if data.get("rosterKnown", True):
                facts["counts"] = game_conditions.KnownCounts(counts)
            for key, row in list(self.follow.items()):
                cond = row["condition"]
                level = game_conditions.level(cond["until"], facts)
                if level and sample.tick > row["fromFrame"]:
                    events.append(
                        dict(
                            kind=MET,
                            ids=[key],
                            sinceFrame=row["fromFrame"],
                            question=cond["question"],
                            until=deepcopy(cond["until"]),
                        )
                    )
                    self.closed[key] = sample.tick
                    del self.follow[key]
                else:
                    summary.setdefault("follow", []).append(
                        dict(cond, fromFrame=row["fromFrame"], observed=level)
                    )
        return events

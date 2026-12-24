"""Evidence windows over one completed match. No game rules, no decision channel."""

from collections import Counter, defaultdict
from copy import deepcopy
from threading import RLock

from game_campaign_evidence import hp_loss
from game_mission_course import distance


class Tactics:
    """Capture the situation, selected formation, receipt and what followed.

    A window stops before any participant's next instruction, a recording
    gap or the observation horizon. Missing roster members are not kills.
    """

    def __init__(self, horizon=20):
        self.horizon = horizon
        self.by_order, self.open, self.waiting = {}, {}, defaultdict(list)
        self.active, self.visible = {}, set()
        self.prior, self.enemies, self.frame = {}, {}, None
        self.last_seen = {}

    def _end(self, step, reason):
        case, team, _, _ = self.open.pop(step)
        for uid in team:
            self.active.pop(uid, None)
        case["end"] = reason

    def observe(self, at, frame, friends, enemies, *, gap=False, retired=()):
        # friends: id -> (type, cell, health); enemies: id -> (type, cell, identity)
        if gap:
            for step in list(self.open):
                self._end(step, "gap")
            self.waiting.clear()
            self.visible.clear()
            self.last_seen.clear()
        seen = set(enemies)
        for uid in retired:
            self.last_seen.pop(uid, None)
            self.waiting.pop(uid, None)
        for uid, sight in enemies.items():
            if uid in self.last_seen and sight[2] != self.last_seen[uid][1][2]:
                self.waiting.pop(uid, None)
            self.last_seen[uid] = (frame, sight)
        for uid in seen - self.visible:
            for identity, item in self.waiting.pop(uid, ()):
                if identity == enemies[uid][2]:
                    item["seenAgain"] = [frame, *enemies[uid][1]]
        for step, (case, members, target, start) in list(self.open.items()):
            if at - start > self.horizon:
                self._end(step, "window")
                continue
            after = case.setdefault("after", {"drop": 0, "newInView": 0})
            after["through"] = frame
            after["seconds"] = round(at - start, 2)
            after["newInView"] += len(seen - self.visible)
            remaining = [
                uid
                for uid in members
                if uid in friends and uid in self.prior and friends[uid][0] == self.prior[uid][0]
            ]
            for uid in remaining:
                after["drop"] += hp_loss(friends[uid][2], self.prior[uid][2])
            if "to" in case and len(remaining) == len(members):
                extent = max(distance(friends[i][1], case["to"]) for i in members)
                after["bestMaxGap"] = min(after.get("bestMaxGap", extent), extent)
            if target in self.visible and target not in seen:
                after.setdefault("outOfView", frame)
            if len(remaining) != len(members):
                after["left"] = len(members) - len(remaining)
                self._end(step, "roster")
        self.prior, self.enemies, self.frame = friends, enemies, frame
        self.visible = seen

    def origin(self, ids, target):
        return {
            "team": {u: self.prior[u] for u in ids if u in self.prior},
            "seen": self.enemies.get(target),
            "frame": self.frame,
        }

    def submit(
        self,
        key,
        frame,
        at,
        action,
        ids,
        target,
        to,
        *,
        rule=None,
        status="submitted",
        origin=None,
        interrupted=None,
    ):
        for uid in ids:
            if status == "submitted" and uid in self.active:
                self._end(self.active[uid], "nextOrder")
        if key in self.by_order or not ids:
            return
        before = origin or self.origin(ids, target)
        team, sighting = before["team"], before["seen"]
        if len(team) != len(ids) or before["frame"] is None:
            return
        if before["frame"] > frame:
            return
        # A new contact can arrive as an in-flight supplement, before dispatch.
        # Report what was last seen, never backdate it to the start of the turn.
        seen_at = before["frame"]
        if not sighting and target in self.last_seen and self.last_seen[target][0] <= frame:
            seen_at, sighting = self.last_seen[target]
        if not rule and not sighting and not to:
            return
        case = {
            "step": key,
            "frame": frame,
            "action": action,
            "receipt": status,
            "observed": before["frame"],
            "formation": dict(Counter(v[0] for v in team.values())),
            "fromCell": list(next(iter(team.values()))[1]),
        }
        if rule:
            case["when"] = rule
        if to is not None:
            case["to"] = list(to)
        if sighting:
            case["seen"] = [sighting[0], *sighting[1]]
            case["seenAt"] = seen_at
            if target in self.last_seen and self.last_seen[target][1][2] == sighting[2]:
                self.waiting[target].append((sighting[2], case))
        if interrupted:
            case["interruptedBy"] = interrupted
        self.by_order[key] = case
        if status == "submitted":
            self.open[key] = (case, tuple(ids), target, at)
            for uid in ids:
                self.active[uid] = key

    def finish(self, accepted):
        for k in list(self.open):
            self._end(k, "end")
        return [row for k, row in self.by_order.items() if row["receipt"] != "submitted" or k in accepted]


def signals(case):
    return set(case["formation"]) | ({case["seen"][0]} if "seen" in case else set())


def grade(case):
    after = case.get("after", {})
    if case["receipt"] != "submitted":
        return "unissued"
    if after.get("left") or after.get("drop"):
        return "pressure"
    if after.get("bestMaxGap") == 0 or after.get("newInView"):
        return "observed"
    return "other"


class Comparisons:
    """Offer a small, diverse set of cases, never the old targets or executable orders."""

    def __init__(self, attempts, data):
        self.attempts = attempts
        self.data = data
        self.lock = RLock()
        self.offered = defaultdict(set)
        self.latest = {}
        self.catalogue = []
        for ref, cases in data.items():
            for case in cases:
                self.catalogue.append((ref, case, signals(case), grade(case)))

    def overview(self):
        rows = []
        for ref, cases in self.data.items():
            entry = self.attempts[ref]
            rules = Counter()
            for row in cases:
                if row["receipt"] == "submitted" and (rule := row.get("when")):
                    rules[(rule["mode"], rule["event"], row["action"], sum(row["formation"].values()))] += 1
            rows.append(
                {
                    "attempt": ref,
                    "result": entry["outcome"],
                    "seconds": round(entry["ended"] - entry["started"]),
                    "evidence": dict(Counter(grade(c) for c in cases)),
                    "triggered": [[*k, v] for k, v in rules.most_common(8)],
                }
            )
        return rows

    def highlights(self):
        """An evidence pair from prior attempts. No labels for what the player ought to do."""

        def sample(score):
            rows = [(score(case), source, case) for source, case, _, _ in self.catalogue]
            chosen = max(rows, key=lambda p: p[0], default=None)
            if chosen and chosen[0] > 0:
                return dict(attempt=chosen[1], **deepcopy(chosen[2]))

        return [
            row
            for row in (
                sample(lambda c: c["seenAgain"][0] - c["frame"] if "seenAgain" in c else 0),
                sample(
                    lambda c: (
                        c.get("after", {}).get("newInView", 0)
                        if c["receipt"] == "submitted" and "to" in c and "seenAgain" not in c
                        else 0
                    )
                ),
            )
            if row
        ]

    def select(self, *, center=None, kinds=(), ref=None, step=None, limit=6, exclude=()):
        ranked = []
        for source, case, tags, category in self.catalogue:
            if (source, case["step"]) in exclude or ref and ref != source or step and case["step"] != step:
                continue
            match = len(tags.intersection(kinds))
            if kinds and not match:
                continue
            points = [case["fromCell"]]
            if "to" in case:
                points.append(case["to"])
            if "seen" in case:
                points.append(case["seen"][1:])
            if "seen" in case and case["seen"][0] in kinds:
                points = [case["seen"][1:]]
            d = min(distance(center, p) for p in points) if center else 0
            has_trigger = int("when" in case or "interruptedBy" in case)
            rank = (
                -int(bool(case.get("seen") and case["seen"][0] in kinds)),
                d,
                -match,
                -int("interruptedBy" in case),
                -has_trigger,
                -int("seenAgain" in case),
                -case["frame"],
            )
            ranked.append((rank, source, case, category))
        ranked.sort(key=lambda row: row[0])
        results, used, groups, outcomes = [], set(), set(), set()
        for stage in range(4):
            for _, source, case, category in ranked:
                key = (source, case["step"])
                if key in used or stage == 0 and self.attempts[source]["outcome"] in outcomes:
                    continue
                if stage < 2 and category in groups or stage < 3 and (source, category) in groups:
                    continue
                used.add(key)
                groups.update([category, (source, category)])
                result = self.attempts[source]["outcome"]
                outcomes.add(result)
                results.append(dict(attempt=source, result=result, **deepcopy(case)))
                if len(results) >= limit:
                    return results
        return results

    def offer(self, role, tick, kinds, center):
        if not kinds or role not in ("strategy", "front") or not self.catalogue:
            return []
        with self.lock:
            state = self.latest.get(role)
            # Changes of coordinates or leaving and immediately reentering view
            # are not fresh tactical contexts by themselves.
            token = tuple(sorted(kinds))
            if state and (tick <= state[0] or token in self.offered[role]):
                return []
            self.latest[role] = (tick, token)
            self.offered[role].add(token)
            return self.select(kinds=token, center=center, limit=2)

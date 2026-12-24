"""RA2 adapter for historical formations, triggered plans and interrupted orders."""

import re
from collections import defaultdict, deque

from game_campaign_evidence import xy
from game_session_log import read_stream
from game_tactical_memory import Tactics


def local(row, session):
    return all(row.get(k, session) == session for k in ("session", "sessionId"))


def conditions(when):
    """Keep a public threshold, not the original bound object, intent or a predicate."""
    result = {"event": str(when.get("event", "test"))[:32]}
    if when.get("subjects"):
        result["watched"] = len(when["subjects"])
    if isinstance(test := when.get("test"), dict):
        path = test.get("path")
        if isinstance(path, list) and path and isinstance(path[-1], str) and path[-1].isalpha():
            for name in ("lt", "lte", "gt", "gte", "eq"):
                if type(test.get(name)) in (int, float):
                    result["check"] = [path[-1], name, test[name]]
                    break
    return result


def triggered(root, sid, accepted):
    """Bind a grant to its actual matching receipt, not to an offered option."""
    grants, matches = {}, {}
    for row in read_stream(root, "local-control"):
        if not local(row, sid) or row.get("via") not in ("qwen-mission", "direct-task"):
            continue
        stamp = (row.get("id"), row.get("grantStep"), row["via"])
        if row.get("status") == "armed" and row.get("session") == sid:
            grants[stamp] = row
        if row.get("status") != "receipt" or stamp not in grants:
            continue
        key, receipt = row.get("key"), row.get("receipt")
        grant = grants[stamp]
        if (
            key not in accepted
            or not receipt
            or receipt != accepted[key]
            or not local(receipt, sid)
            or grant["frame"] > row["frame"]
            or type(grant["grantStep"]) is not int
        ):
            continue
        spec = grant["scope"]
        matches[key] = dict(conditions(spec["when"]), mode=row["via"], grantStep=grant["grantStep"])
    return matches


class Recorder:
    def __init__(self, root, session, commands, *, start, ended, last):
        self.ledger = Tactics()
        self.origins = defaultdict(list)
        self.frames = {}
        self.pending = deque()
        dispatch, receipts = {}, {}
        events = defaultdict(list)
        for e in read_stream(root, "events"):
            if local(e, session) and e.get("kind") == "receipt" and "key" in e:
                events[e["key"]].append(e)
        for row in read_stream(root, "dispatch"):
            if not local(row, session):
                continue
            key = row["key"]
            if row["status"] == "queued":
                dispatch[key] = row
            elif row["status"] == "closed":
                receipts[key] = row
        rules = triggered(root, session, {k: r["receipt"] for k, r in receipts.items()})
        accepted = {}
        all_rows = []
        for at, key, action, frame, ids, target, to, ui, *_ in commands:
            if not ids or not start["at"] <= at <= ended or not start["frame"] <= frame <= last:
                continue
            accepted[key] = (frame, set(ids))
            all_rows.append((frame, at, key, action, ids, target, to, "submitted", None))
        for key, origin in dispatch.items():
            if key not in receipts or len(events[key]) != 1:
                continue
            event = events[key][0]
            receipt = receipts[key]["receipt"]
            s = receipt.get("status")
            req = origin.get("request") or {}
            p = req.get("params")
            if (
                s not in ("rejected", "not-sent")
                or event.get("status") != s
                or not local(req, session)
                or not local(receipt, session)
                or not isinstance(p, dict)
                or not local(p, session)
                or req.get("method") not in ("order-group", "act")
                or type(event.get("tick")) is not int
                or type(origin.get("origin")) is not int
                or type(event.get("at")) not in (int, float)
                or not start["at"] <= origin["at"] <= receipts[key]["at"] <= event["at"] <= ended
                or not start["frame"] <= origin["origin"] <= event["tick"] <= last
            ):
                continue
            ids = p.get("units") or [p.get("unit")]
            if not isinstance(ids, list) or not ids or not all(type(u) in (str, int) for u in ids):
                continue
            ids = [str(u) for u in ids]
            prior = re.fullmatch(r"reaction already submitted: (\d+\.\d+)", str(receipt.get("reason", "")))
            before = prior[1] if prior else None
            if (
                before not in accepted
                or not set(ids).intersection(accepted[before][1])
                or accepted[before][0] > event["tick"]
            ):
                before = None
            target = str(p["target"]) if p.get("target") is not None else None
            all_rows.append(
                (
                    event["tick"],
                    receipts[key]["at"],
                    key,
                    str(p.get("action", "")),
                    ids,
                    target,
                    xy(p),
                    s,
                    before,
                )
            )
        for frame, at, key, action, ids, target, to, status, before in sorted(
            all_rows, key=lambda r: r[:2]
        ):
            origin = dispatch.get(key.partition("/")[0], {}).get("origin")
            if type(origin) is int and origin <= frame:
                self.origins[origin].append((key, ids, target))
            self.pending.append(
                {
                    "key": key,
                    "frame": frame,
                    "at": at,
                    "action": action,
                    "ids": ids,
                    "target": target,
                    "to": to,
                    "rule": rules.get(key),
                    "status": status,
                    "interrupted": before,
                }
            )

    def sample(self, meta, world, gap):
        tick, at = meta["frame"], meta["at"]
        if gap:
            self.frames.clear()
        while self.pending and self.pending[0]["frame"] < tick and self.pending[0]["at"] < at:
            spec = self.pending.popleft()
            snapshot = self.frames.pop(spec["key"], None)
            if not gap and (snapshot or spec["status"] == "submitted"):
                self.ledger.submit(**spec, origin=snapshot)
        player = world["player"]
        friends = {
            str(k): (v["type"], pos, v.get("health"))
            for k, v in world["owned"].items()
            if v.get("owner") == player and v.get("type") and (pos := xy(v))
        }
        enemies = {
            str(k): (v["type"], pos, (v.get("owner"), v.get("kind"), v["type"]))
            for k, v in world["entities"].items()
            if str(k) not in friends and v.get("relation") == "enemy" and v.get("type") and (pos := xy(v))
        }
        retired = (
            self.ledger.last_seen.keys() & (world["owned"].keys() | world["entities"].keys())
        ) - enemies.keys()
        self.ledger.observe(at, tick, friends, enemies, gap=gap, retired=retired)
        for key, ids, target in self.origins.pop(tick, ()):
            self.frames[key] = self.ledger.origin(ids, target)

    def finish(self, item):
        # The original command still supersedes older work, but we cannot
        # attribute later movement or damage to a team that lost its identity.
        return self.ledger.finish({o["step"] for o in item["orders"] if not o.get("untracked")})

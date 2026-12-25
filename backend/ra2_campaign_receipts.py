"""Evidence boundary for campaign replay. A plan or a click without binding is not an order."""

import itertools
from collections import Counter, defaultdict, deque

from game_campaign_evidence import xy
from game_session_log import read_stream
from ra2_viewer import _accepted
from ra2_interactions import CLICKS


def _subjects(params):
    names = params.get("units")
    if names is None:
        names = [params["unit"]] if params.get("unit") is not None else []
    if not isinstance(names, list) or any(type(v) not in (str, int) for v in names):
        return None
    ids = list(map(str, names))
    if len(ids) != len(set(ids)) or any(not s for s in ids):
        return None
    return sorted(ids)


def _ui(proof, sid, given, closed, ids, action, dest, target):
    if not ids or [q.get("phase") for q in proof] != ["selection", "dispatch", "settled"]:
        return False
    if (
        proof[0]["at"] < given["at"] - 0.01
        or proof[-1]["at"] > closed["at"] + 0.01
        or not all(a["at"] <= b["at"] for a, b in itertools.pairwise(proof))
    ):
        return False
    r = closed["receipt"]
    if not r.get("request") or r["status"] != "submitted" or proof[-1].get("status") != "submitted":
        return False
    start, end = r.get("selectionFrame"), r.get("clickFrame")
    if type(start) is not int or type(end) is not int or not given["origin"] <= start <= end:
        return False
    if any(row.get("session") != sid or not _local_to_session(row, sid) for row in proof):
        return False
    for ev in (*proof, r):
        if (
            ev.get("via") != "player-ui"
            or ev.get("selectionFrame") != start
            or ev.get("action") != action
            or ev.get("selectionMatched") is not True
            or any(
                not isinstance(ev.get(k), list) or sorted(map(str, ev[k])) != ids
                for k in ["requested", "selected"]
            )
        ):
            return False
    for ev in (proof[1], proof[2], r):
        if (
            ev.get("clickFrame") != end
            or ev.get("frame") != end
            or not ev.get("click")
            or ev["click"] != r.get("click")
            or ev.get("target") != target
            or xy(ev) != dest
        ):
            return False
    return True


def _native(params, action, ids, dest, target, queued, receipt):
    if not params:
        return False
    op = {"garrison": "attack", "repair-bridge": "attack", "evacuate": "deploy", "set-primary": "attack"}.get(
        action, action
    )
    if action == "evacuate":
        target = None
    if action in CLICKS or (action == "capture" and params.get("action") == "attack"):
        proof = receipt.get("requestedInteractions")
        if (not isinstance(proof, list) or len(proof) != 1 or not isinstance(proof[0], dict)
                or type(proof[0].get("requestedOrder")) is not int or proof[0]["requestedOrder"] != 1):
            return False
        if proof[0].get("action") != action or _subjects(proof[0]) != ids or proof[0].get("target") != target:
            return False
        if action in CLICKS:
            destination = "cell" if action == "harvest" else "target"
            if (not ids or len(ids) != 1 or xy(proof[0]) != dest or receipt.get("verified") is not False
                    or set(proof[0]) != {"action", "unit", destination, "requestedOrder"}
                    or set(queued) != {"action", "unit", destination}
                    or queued["action"] != action or _subjects(queued) != ids or xy(queued) != dest
                    or (destination == "target" and str(queued["target"]) != target)
                    or ("target" in params) != (destination == "target")
                    or ("cell" in params) != (destination == "cell")
                    or (destination == "target" and (not target or target in ids or dest is not None))
                    or (destination == "cell" and (dest is None or target is not None))):
                return False
        op = CLICKS.get(action, "attack")
    if params.get("action") != op or xy(params) != dest or params.get("target") != target:
        return False
    if _subjects(params) != ids:
        return False
    if action == "produce":
        if params.get("count", 1) != 1:
            return False
    elif queued.get("count") != params.get("count"):
        return False
    return all(queued.get(k) == params.get(k) for k in ("type", "queue"))


def _attempt_ids(r):
    if r.get("via") == "player-ui":
        return [r.get("request")]
    return [v.get("id") for v in r.get("settled") or []] or [r.get("commandId")]


def _local_to_session(row, session):
    return row.get("sessionId", session) == session and row.get("session", session) == session


def _binding_rows(root, session):
    # Reuse the same native send/settle validator as viewer lessons, then additionally
    # check the wall clock bounds and any explicit nested session before attribution.
    verified = dict(_accepted(root, session))
    evidence = defaultdict(list)
    for row in read_stream(root, "native"):
        if row.get("phase") not in ("send", "settled"):
            continue
        key = row.get("commandId") or (row.get("params") or {}).get("commandId")
        if key in verified:
            evidence[key].append(row)
    return {
        k: (verified[k], v[0]["at"], v[1]["at"])
        for k, v in evidence.items()
        if len(v) == 2
        and v[0]["phase"] == "send"
        and v[1]["phase"] == "settled"
        and all(_local_to_session(row, session) for row in (*v, v[1]["result"], verified[k]))
    }


def _proven_ops(method, params, receipt, members, accepted, session):
    """Resolve expanded production, batches and placements against each native send."""
    from ra2_viewer import _placement
    from terra_game_events import production_batch

    top_id = receipt.get("commandId")
    completed = receipt.get("completed")
    if top_id is not None and top_id not in members:
        return []
    if completed is not None and (
        not isinstance(completed, list)
        or not completed
        or len(completed) != len(members)
        or any(
            not _local_to_session(part, session)
            or part.get("commandId") != k
            or part.get("index") != i
            or part.get("action") != accepted[k][0]["action"]
            or part.get("state") not in ("submitted", "confirmed")
            for i, (part, k) in enumerate(zip(completed, members, strict=True))
        )
    ):
        return []
    if method == "place-building":
        # An attempted placement can have several camera moves and rejected cells.
        # Only include the one matching a visible self-owned building confirmation.
        if params.get("afterOrders"):
            return []
        sites = params.get("cells", [params.get("cell")])
        if not isinstance(sites, list) or not sites or ("cell" in params and "cells" in params):
            return []
        normalized = []
        for place in sites:
            pos = xy({"cell": place})
            if not pos:
                return []
            normalized.append({"x": pos[0], "y": pos[1]})
        proposal = dict(params, cells=normalized)
        matches = [k for k in members if _placement(accepted[k][0], receipt, proposal)]
        if len(matches) != 1:
            return []
        sid = matches[0]
        placed = accepted[sid][0]
        return [("place", {"type": placed["type"], "action": "place", "cell": placed["cell"]}, [sid])]
    if not top_id and completed is None:
        return []
    if method == "batch":
        original = params.get("orders")
        if (
            not isinstance(original, list)
            or not 1 <= len(original) <= 32
            or completed is None
            or not all(isinstance(x, dict) and _local_to_session(x, session) for x in original)
        ):
            return []
        action, expanded = production_batch("batch", params)
        if action != "batch" or len(expanded["orders"]) != len(members):
            return []
        return [(p.get("action"), p, [k]) for p, k in zip(expanded["orders"], members, strict=True)]
    op = params.get("action") if method in ("act", "order-group") else method
    # A cancel count is expressed in one native call. Only produce expands.
    count = params.get("count", 1) if op == "produce" else 1
    if not op or type(count) is not int or not 1 <= count <= 32 or len(members) != count:
        return []
    return [(op, params, members)]


def _native_orders(session, given, row, accepted, members):
    r = row["receipt"]
    req = given["request"]
    method = req.get("method")
    if any(k not in accepted for k in members):
        return []
    if any(not (given["at"] - 0.01 <= accepted[k][1] <= accepted[k][2] <= row["at"] + 0.01) for k in members):
        return []
    if any(
        x.get("state") not in ("submitted", "confirmed") or x.get("action") != accepted[x["id"]][0]["action"]
        for x in r.get("settled") or []
    ):
        return []
    groups = _proven_ops(method, req.get("params") or {}, r, members, accepted, session)
    result = []
    for ix, (action, params, keys) in enumerate(groups):
        ids = _subjects(params)
        dest = xy(params)
        target = params.get("target")
        if method in ("evacuate", "set-primary"):
            target = params.get("building") or params.get("unit")
            ids = [str(target)] if target else None
        if target is not None:
            target = str(target)
        if not action or ids is None or ("cell" in params and not dest):
            return []
        sends = [accepted[k][0] for k in keys]
        if not all(_native(sent, action, ids, dest, target, params, r) for sent in sends):
            return []
        frames = [v.get("observedFrame") for v in sends]
        if any(type(value) is not int or value < given["origin"] for value in frames):
            return []
        tick = max(frames + [f for f in (r.get("frame"), r.get("checkedFrame")) if type(f) is int])
        key = given["key"] + (f"/{ix + 1}" if len(groups) > 1 else "")
        result.append(
            (
                row["at"],
                key,
                action,
                tick,
                ids,
                target,
                dest,
                False,
                sends[0]["action"],
                params.get("type"),
                params.get("count") if action == "cancel" else None,
                len(keys),
            )
        )
    return result


def accepted_orders(root, session):
    journal = read_stream(root, "dispatch")
    proof = defaultdict(list)
    for row in read_stream(root, "player-ui"):
        proof[row.get("request")].append(row)
    accepted = _binding_rows(root, session)
    # Claim each external order only once. A duplicated claim disqualifies both.
    used = Counter(
        ident for row in journal if row.get("status") == "closed" for ident in _attempt_ids(row["receipt"])
    )
    planned, seen = {}, set()
    good, bad = [], []
    for row in journal:
        key = row["key"]
        if row["status"] == "queued":
            if key in seen:
                raise ValueError("Duplicate campaign command")
            seen.add(key)
            planned[key] = row
            continue
        if row["status"] != "closed":
            continue
        if key not in planned:
            raise ValueError("Unbound receipt")
        given = planned.pop(key)
        spec = given["request"]
        method = spec.get("method")
        if method not in (
            "act",
            "order-group",
            "batch",
            "place-building",
            "garrison",
            "repair-bridge",
            "evacuate",
            "set-primary",
        ):
            continue
        params = spec.get("params") or {}
        r = row["receipt"]
        if r.get("status") not in ("submitted", "confirmed"):
            bad.append(r.get("status", "no-result"))
            continue
        members = _attempt_ids(r)
        if (
            given["at"] > row["at"]
            or not members
            or any(not k or used[k] != 1 for k in members)
            or not all(
                _local_to_session(x, session)
                for x in (given, row, spec, params, r, *list(r.get("settled") or []))
            )
        ):
            bad.append("unattributed")
            continue
        if r.get("via") != "player-ui":
            group = _native_orders(session, given, row, accepted, members)
            if not group:
                bad.append("unmatched-native")
            good.extend(group)
            continue
        action = params.get("action") if method in ("act", "order-group") else method
        ids = _subjects(params)
        dest = xy(params)
        raw = params.get("target")
        target = str(raw) if raw is not None else None
        if (
            not action
            or not ids
            or method in ("batch", "place-building")
            or ("cell" in params and not dest)
            or params.get("count", 1) != 1
            or not _ui(proof.get(members[0], []), session, given, row, ids, action, dest, target)
        ):
            bad.append("unmatched-selection")
            continue
        good.append((row["at"], key, action, r["clickFrame"], ids, target, dest, True, action, None, None, 1))
    if planned:
        bad.extend(["incomplete"] * len(planned))
    return deque(sorted(good, key=lambda op: op[0])), bad

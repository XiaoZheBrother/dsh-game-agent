"""Bind reviewed campaign lessons to actual session/action IDs; observation never sends a command."""

from copy import copy
from math import inf

from game_campaign_evidence import xy
from game_loop import parse_choice
from game_progress import Trip, observed_arrivals
from game_session_log import past_actions, read_samples, read_stream
from ra2_travel import distance_to, travel


def review_by_owner(book, crew, last, trace):
    """Only the adopting role can propose changes, after every controller has stopped."""
    if not book.trials or not crew or book.session != last.session:
        return
    for name, member in crew.loops.items():
        if not member.role.controls:
            continue
        own = copy(book)
        own.trials = {
            key: trial
            for key, trial in book.trials.items()
            if key.partition(".")[0].isdecimal() and crew.board.owner_of(int(key.partition(".")[0])) == name
        }
        if not own.trials:
            continue
        try:
            member.actor.resume_for_review()
            member.step = crew.board.allocate(name, last, "reflection")
            response = member._ask(
                "本局已结束，只读核对你自己试过的线索。只交 JSON，不再操作，不对外发言，不确定可交空对象。"
                + own.prompt(),
                effort="low",
                phase="reflection",
            )
            proposed = parse_choice(response)
            results = own.finish(proposed)
            trace(
                "viewer-reviews",
                {
                    "session": book.session,
                    "role": name,
                    "thread": member.actor.thread,
                    "actions": list(own.trials),
                    "results": results,
                },
            )
        except Exception as exc:  # noqa: BLE001 - a missing review must leave the candidate pending
            trace("errors", {"phase": "viewer-review", "role": name, "error": type(exc).__name__})


def _accepted(root, session):
    sent, settled, repeated = {}, {}, set()
    for row in read_stream(root, "native"):
        if row.get("phase") == "send":
            params = row.get("params") or {}
            ident = params.get("commandId")
            if ident in sent:
                repeated.add(ident)
            sent[ident] = row
        elif row.get("phase") == "settled":
            ident = row.get("commandId")
            if ident in settled:
                repeated.add(ident)
            settled[ident] = row
    for ident, row in sent.items():
        ack = settled.get(ident, {})
        result = ack.get("result") or {}
        params = row["params"]
        if (
            ident
            and ident not in repeated
            and params.get("sessionId") == session
            and row.get("request")
            and row["request"] == ack.get("request")
            and result.get("commandId") == ident
            and result.get("state") in ("confirmed", "submitted")
            and row.get("at", 0) <= ack.get("at", -1)
        ):
            yield ident, params


def _placement(params, result, queued):
    if (
        params.get("action") != "place"
        or result.get("status") != "confirmed"
        or params.get("type") != queued.get("type")
        or params.get("cell") not in queued.get("cells", [])
    ):
        return None
    events = result.get("events") or []
    if not any(
        e.get("event") == "placement-submitted"
        and e.get("commandId") == params["commandId"]
        and e.get("cell") == params["cell"]
        and e.get("type") == params["type"]
        for e in events
    ):
        return None
    for event in events:
        building = event.get("building") or {}
        if (
            event.get("event") == "building-confirmed"
            and building.get("relation") == "self"
            and building.get("id")
            and building.get("type") == params["type"]
            and building.get("cell") == params["cell"]
        ):
            return {
                "observed": "building-confirmed",
                "building": building["id"],
                "type": building["type"],
                "cell": building["cell"],
            }


def _owned_cells(world, ids):
    owned = world.get("owned") or {}
    points = {}
    for uid in ids:
        unit = owned.get(uid) or {}
        pos = xy(unit)
        if (
            str(unit.get("id")) != uid
            or not pos
            or unit.get("relation", "self") != "self"
            or unit.get("owner", world.get("player")) != world.get("player")
            or unit.get("health", 1) <= 0
        ):
            return None
        points[uid] = pos
    return points


def _travel_proofs(root, session, actions, outcomes, accepted):
    """Use the same receipt binding, replacement rule and radii as campaign playback."""
    requested = {
        a["id"]: a for a in actions
        if a["request"].get("method") in ("order-group", "act") and travel(a["request"])[1]
    }
    if not requested:
        return {}
    events = read_stream(root, "events")
    tracked = {
        e["key"] for e in events
        if e.get("kind") in ("arrived", "progress-changed") and e.get("key") in requested
    }
    path = root / "observations.jsonl.gz"
    archived = path.is_file()
    if archived and not tracked:
        return {}
    # The campaign receipt verifier itself shares _accepted and _placement with this adapter.
    from ra2_campaign_receipts import accepted_orders

    orders, _ = accepted_orders(root, session)
    # Timings here are dispatch close times. Include overlaps from the first actual send,
    # even if a group order is only partially executed or is still settling at arrival.
    sends = {}
    for row in read_stream(root, "native"):
        if row.get("phase") != "send":
            continue
        ident = row["params"].get("commandId")
        if ident in accepted and accepted[ident].get("action") != "camera":
            sends[ident] = row["at"]
    next_order, trips = {}, {}
    for at, key, action, frame, ids, *_ in reversed(orders):
        if action == "camera":
            continue
        if key in requested:
            _, move = travel(requested[key]["request"])
            if type(move.tolerance) is int and move.tolerance >= 0 and set(move.members) == set(ids):
                superseding = [next_order.get(uid, (inf, inf)) for uid in ids]
                for ident, sent in sends.items():
                    params = accepted[ident]
                    subjects = params.get("units") or [params.get("unit")]
                    if sent > at and set(map(str, subjects)).intersection(ids):
                        superseding.append((sent, params["observedFrame"]))
                trips[key] = Trip(move, frame, at, min(t for t, _ in superseding), min(f for _, f in superseding))
        for uid in ids:
            next_order[uid] = at, frame
    if not archived:
        # Legacy input-only recordings have no world stream. Accept only exact, direct
        # evidence before a replacement, never a contradictory or uncorroborated marker.
        found = {}
        for key, trip in trips.items():
            if key in tracked:
                continue
            item = requested[key]
            ident = item["result"]["settled"][0]["id"]
            if ident in accepted:
                proof = _arrival(accepted[ident], outcomes.get(key, []), item, trip.replaced_frame)
                if proof:
                    found[key] = proof
        return found
    samples = read_samples(path, on_truncated=lambda _: None)
    try:
        return observed_arrivals(
            trips, events, samples, session=session, locate=_owned_cells, distance_to=distance_to
        )
    finally:
        samples.close()


def _arrival(params, values, item, replaced_frame):
    """Only a named actor reaching its explicit destination counts. Losing sight proves nothing."""
    requested = item["request"].get("params") or {}
    dest = params.get("cell") or {}
    if (
        params.get("action") != "move"
        or requested.get("action") != "move"
        or not dest
        or requested.get("cell") != dest
    ):
        return None
    actors = {str(v) for v in (params.get("units") or [params.get("unit")]) if v}
    expected = {str(v) for v in (requested.get("units") or [requested.get("unit")]) if v}
    if not actors or actors != expected:
        return None
    for outcome, now in values:
        after = outcome.get("laterObservation") or {}
        frame = after.get("frame") or []
        if (
            outcome.get("id") != item["id"]
            or not frame
            or frame != [item["origin"], now.get("frame")]
            or now["frame"] <= params["observedFrame"]
            or now["frame"] >= replaced_frame
            or not actors.issubset(map(str, after.get("moved", [])))
        ):
            continue
        present = {
            str(unit[0])
            for unit in now.get("mine", [])
            if len(unit) >= 4 and unit[2:4] == [dest.get("x"), dest.get("y")]
        }
        if actors.issubset(present):
            return {"observed": "at-destination", "ids": sorted(actors), "cell": dest, "frame": now["frame"]}


def _deliveries(root, inputs, owner_of):
    """Use tool results already in an acting conversation, not a lookup request or a later response."""
    # inputs is written before network submission. A lost turn cannot prove the actor saw it.
    accepted = {
        (row.get("role", ""), row["step"])
        for stream in ("commits", "choices")
        for row in read_stream(root, stream)
        if type(row.get("step")) is int and isinstance(row.get("decision"), dict)
    }
    seen = {}
    for line in inputs:
        packet = line.get("input") or {}
        step = packet.get("step")
        if type(step) is not int or step < 1:
            continue
        role = owner_of(step) if owner_of else ""
        if (
            (role, step) not in accepted
            or (owner_of and not role)
            or line.get("role", "") != role
            or packet.get("role", "") != role
        ):
            continue
        for tool in packet.get("toolsReturned") or []:
            if not isinstance(tool, dict) or tool.get("tool") != "recall":
                continue
            answer = tool.get("answer")
            if not isinstance(answer, dict):
                continue
            for row in answer.get("viewerReports") or []:
                if not isinstance(row, dict) or not isinstance(row.get("key"), str):
                    continue
                ref = (role, row["key"])
                if ref not in seen or step < seen[ref][0]:
                    seen[ref] = (step, row)
    return seen


def collect(book, root, trace, *, owner_of=None):
    """Opt-in only. Native command echoes, camera changes and global victory do not verify claims."""
    if not book.items:
        return
    actions = [
        a
        for a in past_actions(root)
        if isinstance(a["request"].get("expectation"), dict)
        and isinstance(a["request"]["expectation"].get("viewerLesson"), str)
        and a["request"]["expectation"]["viewerLesson"] in book.items
    ]
    if not actions:
        return
    accepted = dict(_accepted(root, book.session))
    outcomes = {}
    inputs = read_stream(root, "inputs")
    seen = _deliveries(root, inputs, owner_of)
    for line in inputs:
        packet = line.get("input", {})
        for value in packet.get("outcomes") or []:
            outcomes.setdefault(value["id"], []).append((value, packet.get("now") or {}))
    arrivals = _travel_proofs(root, book.session, actions, outcomes, accepted)
    for item in actions:
        result = item.get("result") or {}
        request = item["request"]
        intention = request["expectation"]
        step = item["id"]
        turn = int(step.partition(".")[0])
        role = owner_of(turn) if owner_of else ""
        shown = seen.get((role, intention["viewerLesson"]))
        for record in result.get("settled") or []:
            ident = record.get("id")
            params = accepted.get(ident)
            if (
                not params
                or record.get("state") not in ("confirmed", "submitted")
                or result.get("status") not in ("confirmed", "submitted")
                or params.get("action") != record.get("action")
                or not isinstance(params.get("observedFrame"), int)
                or params["observedFrame"] < item["origin"]
            ):
                continue
            observation = None
            if request["method"] == "place-building":
                observation = _placement(params, result, request.get("params", {}))
            elif request["method"] in ("order-group", "act"):
                observation = arrivals.get(step)
            if observation:
                book.observe(
                    session=book.session,
                    action_id=step,
                    expectation=intention,
                    delivered=shown[1] if shown and shown[0] <= turn else None,
                    receipt={
                        "session": book.session,
                        "action": step,
                        "id": ident,
                        "confirmed": True,
                        "method": request["method"],
                        "frame": params["observedFrame"],
                    },
                    observation=observation,
                )
                break
        trace(
            "viewer-trials",
            {
                "id": step,
                "key": intention["viewerLesson"],
                "status": result.get("status"),
                "evidence": book.trials.get(step),
                "canReview": step in book.trials,
            },
        )

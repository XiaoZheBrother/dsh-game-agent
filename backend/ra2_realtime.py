"""RA2 player-level driver. The observer never moves the camera or dispatches."""

import base64
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
from http.client import HTTPConnection, HTTPException
from pathlib import Path

import game_conditions
import ra2_attention
import ra2_delegation
import ra2_interactions
import ra2_mission
import ra2_selection
import ra2_travel
from game_adapter import Ra2Adapter
from game_context import receipt_summary, rows
from game_control import still_visible
from game_dispatch import Plan
from game_placement import Placement
from game_realtime import Sample, compact
from game_world import SpatialHistory, xy
from ra2_building import building_interaction
from terra_game_events import FACTORIES, factory_candidates, production_batch


class Reader:
    def __init__(self, port, channel):
        self.http = HTTPConnection("127.0.0.1", port, timeout=4)
        self.route = "/channels/" + channel + "/request"

    def read(self, method, **params):
        if method not in {"capabilities", "observe", "ui.status", "ui.screenshot", "commandStatus"}:
            raise ValueError("Read-only connection")
        # The local relay expires quiet keep-alive sockets while the model thinks.
        # Only re-open a read connection. Never retry a command with an unknown outcome.
        rid = str(uuid.uuid4())
        for attempt in range(2):
            try:
                self.http.request(
                    "POST",
                    self.route,
                    compact({"id": rid, "method": method, "params": params}).encode(),
                    {"Content-Type": "application/json"},
                )
                reply = self.http.getresponse()
                payload = reply.read()
                break
            except (OSError, HTTPException) as e:
                self.http.close()
                if attempt:
                    raise ConnectionError(str(e)) from e
        try:
            data = json.loads(payload)
        except ValueError as e:
            self.http.close()
            raise ConnectionError("invalid read response") from e
        if not isinstance(data, dict) or "result" not in data and "error" not in data:
            raise ConnectionError("missing read response")
        if reply.status != 200 or "error" in data or data.get("id") != rid:
            raise ConnectionError(str(data.get("error", f"invalid routing {reply.status}"))[:180])
        return data["result"]

    def image(self, page):
        reply = self.read("ui.screenshot", expectedPageId=page)
        if reply.get("pageId") != page:
            raise ConnectionError("page changed during image capture")
        url = reply["image"]["dataUrl"]
        if not re.match("^data:image/(jpeg|png);base64,", url) or len(url) > 1048576:
            raise ValueError("unexpected screenshot payload")
        return base64.b64decode(url.split(",", 1)[1], validate=True)


class Writer:
    def __init__(self, root, skill, channel, port):
        bridge = Path(__file__).resolve().parents[1] / "adapters/ra2/control-worker.mjs"
        self.stopped = threading.Event()
        self.guard = threading.Lock()
        self.active_cancel = None
        self.ui_owner = None
        self.permit = (root / f".writer-{uuid.uuid4().hex}").resolve()
        cmd = [
            shutil.which("node"),
            "--import",
            "tsx",
            str(bridge),
            str(skill / "scripts"),
            channel,
            str(port),
            str((root / "native.jsonl").resolve()),
            str(self.permit),
        ]
        self.pipe = subprocess.Popen(
            cmd,
            cwd=skill,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf8",
            bufsize=1,
        )
        self.lines = queue.Queue()
        threading.Thread(target=self._drain, daemon=True).start()
        try:
            self.permit.touch(exist_ok=False)
            if not self.get(20).get("ready"):
                raise RuntimeError("control helper did not start")
            route = root / ".player-ui"
            if os.environ.get("DSH_RA2_PLAYER_UI") == "1" and route.is_file():
                if json.loads(route.read_text("utf8"))["channel"] != channel:
                    raise RuntimeError("different recorder channel")
                owner = root / ".player-writer"
                with owner.open("x", encoding="utf8") as out:
                    self.ui_owner = owner
                    out.write(compact({"writer":self.permit.name, "pid":os.getpid(), "helper":self.pipe.pid}))
        except Exception:
            self.close()
            raise

    def _drain(self):
        try:
            for line in self.pipe.stdout:
                self.lines.put(line)
        finally:
            self.lines.put(None)

    def get(self, timeout):
        line = self.lines.get(timeout=timeout)
        if not line:
            raise ConnectionError("lost local control helper")
        return json.loads(line)

    def call(self, session, method, params, deadline_ms=None, *, still_current=None, review=None):
        if self.stopped.is_set():
            return {"status": "not-sent", "reason": "session finished"}
        rid = str(uuid.uuid4())
        with self.guard:
            self.active_cancel = Path(str(self.permit) + "." + rid + ".cancel")
        try:
            # Check after registering the cancellation file to close the gap
            # between the last Python preflight and the first native write.
            if still_current is not None and not still_current():
                return {"status": "not-sent", "reason": "request withdrawn"}
            self.pipe.stdin.write(
                compact(
                    {
                        "id": rid,
                        "session": session,
                        "method": method,
                        "params": params,
                        "deadline": deadline_ms,
                        "reviewOrder": method == "order-group" and review is not None,
                    }
                )
                + "\n"
            )
            self.pipe.stdin.flush()
            reply = self.get(120)
            if reply.get("id") != rid:
                raise ConnectionError("command reply ID mismatch")
            while method in ("player-order", "order-group") and "reviewFrame" in reply:
                ok = review is not None and not self.stopped.is_set() and review(reply["reviewFrame"])
                if still_current is not None and not still_current():
                    ok = False
                self.pipe.stdin.write(compact({"id":rid, "approved":bool(ok)}) + "\n")
                self.pipe.stdin.flush()
                reply = self.get(25)
                if reply.get("id") != rid:
                    raise ConnectionError("UI confirmation ID mismatch")
            return reply["result"]
        except BaseException:
            self.stop_writing()
            raise
        finally:
            with self.guard:
                cancel = self.active_cancel
                self.active_cancel = None
                cancel.unlink(missing_ok=True)

    def withdraw_current(self):
        # Commands already submitted keep their receipts. This unique marker
        # can never cancel the next job, even while the current one settles.
        with self.guard:
            if self.active_cancel is not None:
                try:
                    self.active_cancel.touch(exist_ok=True)
                except OSError:
                    self.stop_writing()
                    raise

    def stop_writing(self):
        # The helper also checks this private per-process permit between batch items,
        # including while Python is waiting for the preceding operation's receipt.
        self.stopped.set()
        try:
            self.permit.unlink(missing_ok=True)
        except OSError:
            if self.pipe.poll() is None:
                self.pipe.kill()

    def close(self):
        self.stop_writing()
        try:
            self.pipe.stdin.close()
            self.pipe.wait(4)
        except (subprocess.TimeoutExpired, OSError):
            self.pipe.kill()
            self.pipe.wait(4)
        finally:
            self.pipe.stdout.close()
            owner = getattr(self, "ui_owner", None)
            if owner and owner.is_file() and json.loads(owner.read_text("utf8"))["writer"] == self.permit.name:
                owner.unlink()


def indexes(view):
    return tuple({str(o["id"]): o for o in rows(view.get(key))} for key in ("owned", "entities"))


def active_products(view):
    return {p["type"] for p in view.get("production", []) if p["total"] > 0 and p["progress"] == p["total"]}


def nearby_facilities(previous, current, tick):
    """Report the first observed cell and distances, including ambiguous origins.

    Reinforcements, captures and production all change the roster. A nearby
    factory alone cannot establish either production or a successful switch.
    """
    origins = {uid: obj for uid, obj in current.items() if obj.get("type") in FACTORIES and obj.get("cell")}
    for uid in sorted(current.keys() - previous.keys()):
        obj = current[uid]
        if not obj.get("cell") or obj.get("kind") not in ("vehicle", "infantry", "ship"):
            continue
        distances = {
            key: max(abs(a - b) for a, b in zip(xy(obj), xy(source)))
            for key, source in origins.items()
            if FACTORIES[source["type"]] == obj["kind"]
        }
        if distances:
            yield {
                "unit": uid,
                "type": obj["type"],
                "cell": obj["cell"],
                "frame": tick,
                "candidateDistances": distances,
            }


def is_projectile(row):
    return row.get("kind") == "aircraft" and row.get("type") in ("DMISL", "V3ROCKET", "CMISL")


def own_projectiles(event, owned, player):
    """A roster delta is expendable only when every row is identifiable own ordnance."""
    ids = event.get("ids")
    if not ids or player is None or event.get("kind") not in ("roster-left", "joined"):
        return False
    for uid in ids:
        row = owned.get(str(uid))
        if not row or row.get("owner") != player or not is_projectile(row):
            return False
    return True


def changes(a, b):
    x, pre = indexes(a)
    y, now = indexes(b)
    for name, ids in [
        ("damage", [i for i in x.keys() & y.keys() if y[i].get("health", 0) < x[i].get("health", 0)]),
        ("roster-left", x.keys() - y.keys()),
        ("joined", y.keys() - x.keys()),
        ("contact", [i for i in now.keys() - pre.keys() if now[i]["owner"] != b["player"]]),
        ("left-view", [i for i in pre.keys() - now.keys() if pre[i]["owner"] != b["player"]]),
        ("production-ready", active_products(b) - active_products(a)),
    ]:
        if ids:
            yield {"kind": name, "ids": sorted(ids)}
    if b.get("supportPowers") != a.get("supportPowers"):
        yield {"kind": "support-change"}
    nearby = list(nearby_facilities(x, y, b["frame"]))
    if nearby:
        yield {"kind": "first-location", "ids": [row["unit"] for row in nearby], "units": nearby}


def geometry(ids, view, include_visible=False):
    owned, visible = indexes(view)
    known = visible | owned if include_visible else owned
    pts = [known[str(i)]["cell"] for i in ids if str(i) in known]
    if not pts:
        return None
    mid = {k: sum(x[k] for x in pts) / len(pts) for k in ("x", "y")}
    return min(pts, key=lambda x: sum((x[k] - mid[k]) ** 2 for k in mid))


def denoise(view):
    """Keep local coordinates, health, all field values. No clip at 160 units."""
    return {
        k: (
            [{key: v for key, v in row.items() if key not in ("position", "screen")} for row in rows(v)]
            if k in ("entities", "owned", "sidebar")
            else v
        )
        for k, v in view.items()
    }


def snapshot(view):
    """Stable keyed view for reversible log patches."""
    state = denoise(view)
    for field in ("entities", "owned"):
        state[field] = {str(o["id"]): o for o in state.get(field, [])}
    return state


def display(view, previous=None):
    """Repeat commandable IDs; send changes to other dimensions of state."""
    owned, visible = indexes(view)
    result = {
        "frame": view["frame"],
        "cash": view["cash"],
        "player": view["player"],
        "viewport": view["viewport"],
        "production": view.get("production", []),
    }
    # Owned includes units outside the view; the last flag signals visibility.
    result["mine"] = [
        [k, o["type"], *xy(o), o.get("health"), o.get("mission"), int(k in visible)]
        for k, o in owned.items()
    ]
    result["inViewOthers"] = [
        [k, o["type"], o["owner"], o.get("relation", "unknown"), *xy(o)]
        for k, o in visible.items()
        if k not in owned
    ]
    for key in ("sidebar", "supportPowers", "targetingPower", "sidebarTab"):
        if previous is None or previous.get(key) != view.get(key):
            result[key] = view.get(key)
    frontiers = view.get("exploration", {}).get("frontiers", [])
    if previous is None or previous.get("exploration") != view.get("exploration"):
        result["frontiers"] = [[c["x"], c["y"]] for c in frontiers]
    return result


def check_subject(method, p):
    """Only classify and send one unambiguous set of actor-selected subjects."""
    if "unit" in p and "units" in p:
        raise ValueError("choose unit or units")
    if method == "repair-bridge" and set(p) != {"unit", "target"}:
        raise ValueError("repair-bridge requires unit and target")
    if method == "evacuate" and set(p) not in ({"building"}, {"unit"}):
        raise ValueError("evacuate requires a single building")
    if method == "garrison" and set(p) not in ({"unit", "target"}, {"units", "target"}):
        raise ValueError("garrison requires members and one target")


def sanitize(method, params, actions):
    """No actor-owned transport IDs or launcher methods, including nested orders."""
    if not isinstance(params, dict):
        raise TypeError("an object of parameters is required")
    reserved = {"sessionId", "observedFrame", "commandId", "expectedSessionId", "replaceSession"}
    if reserved.intersection(params):
        raise ValueError("transport fields are managed by the driver")
    p = dict(params)
    check_subject(method, p)
    if method in ("batch", "place-building"):
        key = "orders" if method == "batch" else "afterOrders"
        if method == "batch" or key in p:
            series = p.get(key)
            if not isinstance(series, list) or not 1 <= len(series) <= 32:
                raise ValueError("native batch expects 1..32 orders")
            if any(isinstance(op, dict) and op.get("action") in ra2_interactions.CLICKS for op in series):
                raise ValueError("use a separate act step for each reviewed interaction")
            p[key] = [sanitize("act", entry, actions) for entry in series]
    if method in ("act", "order-group") and p.get("action") in ("move", "attack-move") and "target" in p:
        raise ValueError("move requires cell, not target. For an object choose an explicit interaction."
                         + ra2_interactions.tools(actions))
    can_map_click = p.get("action") == "capture" and "attack" in actions
    if method == "act" and p.get("action") in ra2_interactions.CLICKS:
        can_map_click = ra2_interactions.CLICKS[p["action"]] in actions
    if method in ("act", "order-group") and (
        p.get("action") in ("exit-battle", None) or (p.get("action") not in actions and not can_map_click)
    ):
        raise ValueError("action not available in this match")
    for k in ("target", "unit", "building"):
        if k in p:
            p[k] = str(p[k])
    if "units" in p:
        if not isinstance(p["units"], list):
            raise ValueError("units must be an array")
        p["units"] = [str(i) for i in p["units"]]
    if "cell" in p:
        c = p["cell"]
        if isinstance(c, list) and len(c) == 2:
            p["cell"] = {"x": c[0], "y": c[1]}
    return p


def validate_targets(view, method, params):
    if method not in ("order-group", "act"):
        return None
    owned, visible = indexes(view)
    action = params.get("action")
    if action == "camera":
        return None
    ids = params.get("units") or ([params["unit"]] if params.get("unit") else [])
    missing = [i for i in ids if i not in owned or i not in visible]
    if missing:
        return {"status": "not-sent", "reason": "members not visible and owned", "missing": missing}
    if params.get("target") and params["target"] not in visible:
        return {"status": "not-sent", "reason": "target no longer visible", "target": params["target"]}


def dispatch_plan(request, origin):
    """Classify writes using this game's public roster and production tabs."""
    method = request["method"]
    p = request.get("params") or {}
    if method not in {"act", "order-group", "batch", "garrison", "repair-bridge", "evacuate"}:
        return Plan()
    check_subject(method, p)
    action = p.get("action", method)
    if action in {"produce", "cancel", "suspend"} or method == "batch":
        src = p.get("orders") if method == "batch" else [p]
        # Preserve opaque batches, error-policy options and combined UI
        # operations. Only simple independent quantities can yield safely.
        if (not isinstance(src, list) or not 1 <= len(src) <= 32 or (method == "batch" and set(p) != {"orders"})
                or any(not isinstance(o, dict) or o.get("action") not in {"produce", "cancel", "suspend"}
                       or set(o) - {"action", "type", "count"} or not isinstance(o.get("type"), str) or not o["type"]
                       for o in src)):
            # Opaque batches stay ordering barriers, but an accepted newer
            # command still supersedes the same members' old armed branches.
            if method == "batch" and isinstance(src, list):
                return Plan(replaces=frozenset("entity:" + uid for op in src if isinstance(op, dict)
                                               for uid in ra2_travel.subjects(op)))
            return Plan()
        tabs = {r["type"]: r.get("tab") for r in rows(origin.world.get("sidebar"))}
        claims = frozenset("queue:" + str(tabs[o["type"]]) for o in src if tabs.get(o["type"]) is not None)
        if any(tabs.get(o["type"]) is None for o in src):
            claims = frozenset()
        if not all(o["action"] == "produce" for o in src) or method == "order-group":
            return Plan(claims)
        mode, expanded = production_batch(method, p)
        if mode != "batch" or len(expanded["orders"]) < 2:
            return Plan(claims)
        return Plan(claims, tuple(dict(request, method="act", params=dict(op)) for op in expanded["orders"]))
    if action in {"place", "camera", "select-power", "target-power"}:
        return Plan()
    units = ra2_travel.subjects(p)
    if method == "evacuate" and p.get("building"):
        units.add(str(p["building"]))
    claims = frozenset("entity:" + uid for uid in units)
    if request.get("locateNew"):
        # A possible pan remains a camera barrier. Preserve the member claims
        # for cancellation, direct-order priority and the single-use ledger.
        return Plan(replaces=claims)
    return Plan(claims, replaces=claims)


class Ra2:
    validate_extensions = staticmethod(ra2_attention.validate_extensions)
    bind_members = staticmethod(ra2_attention.bind_members)
    current_member_source = staticmethod(ra2_attention.current_member_source)
    dispatch_plan = staticmethod(dispatch_plan)
    travel = staticmethod(ra2_travel.travel)
    positions = staticmethod(ra2_travel.positions)
    distance_to = staticmethod(ra2_travel.distance_to)

    @staticmethod
    def camera_busy(view):
        return bool(view.get("targetingPower"))

    def focus(self, ids, view):
        return geometry(ids, view, getattr(self, "player_ui", False))

    @staticmethod
    def tracked_positions(work, sample, positions):
        if work.receipt.get("via") != "player-ui":
            return positions
        prior = indexes(work.origin.world)[1]
        current = indexes(sample.world)[1]
        found = still_visible(prior, current, work.receipt["selected"])
        return {k: xy(e) for k, e in found.items()}

    @staticmethod
    def arrival_condition(movement, rule):
        if rule.keys() & {"units", "arrived", "radius"}:
            raise ValueError("conflicting previous arrival conditions")
        return dict(rule, units=list(movement.members), arrived=movement.destination,
                    radius=movement.tolerance)

    def __init__(self, root, skill, channel, port, log, expected_session=None, *, adapter=None):
        self.root, self.log = root, log
        self.player_ui = os.environ.get("DSH_RA2_PLAYER_UI") == "1" and (root / ".player-ui").is_file()
        if adapter is not None and (adapter.channel != channel or adapter.skill != skill.resolve()
                                    or adapter.claim.closed):
            raise RuntimeError("Game channel ownership changed")
        self.owns_adapter = adapter is None
        self.adapter = adapter if adapter is not None else Ra2Adapter(skill, channel)
        self.sensor, self.check, self.optics = [Reader(port, channel) for _ in range(3)]
        self.timeline = SpatialHistory()
        try:
            self.writer = Writer(root, skill, channel, port)
        except BaseException:
            if self.owns_adapter:
                self.adapter.claim.close()
            raise
        self.page = self.session = None
        self.expected_session = expected_session
        self.actions = set()
        self.laststatus = 0
        self.latest = None
        self.garrisoned = set()
        self.stopped = False

    def stop_writing(self):
        self.stopped = True
        self.writer.stop_writing()

    def withdraw_current(self):
        self.writer.withdraw_current()

    def _write(self, session, method, params, remaining_ms, *, review=None):
        extra = {"review": review} if review else {}
        if getattr(self, "stopped", False):
            return {"status": "not-sent", "reason": "session finished"}
        if remaining_ms is None:
            return self.writer.call(session, method, params, **extra)
        before_ms = time.time()*1000
        remaining = remaining_ms()
        if remaining is not None and remaining <= 0:
            return {"status": "not-sent", "reason": "expired"}

        def current():
            left = remaining_ms()
            return left is None or left > 0

        return self.writer.call(session, method, params,
                                deadline_ms=None if remaining is None else before_ms+remaining,
                                still_current=current, **extra)

    def close(self):
        try:
            self.writer.close()
        finally:
            for c in (self.sensor, self.check, self.optics):
                c.http.close()
            if self.owns_adapter:
                self.adapter.claim.close()

    def observe(self):
        start = time.monotonic()
        if start - self.laststatus >= 1 or not self.session:
            status = self.sensor.read("ui.status")
            if self.page and status["pageId"] != self.page:
                raise RuntimeError("game page changed")
            self.page = status["pageId"]
            runtime = status.get("runtime") or {}
            outcome = runtime.get("battleResult")
            expected = self.session or self.expected_session
            if (outcome and expected and outcome.get("sessionId") == expected
                    and outcome.get("source") == "native-game-loop"
                    and outcome.get("outcome") in {"victory","defeat"}
                    and not (runtime.get("battlefield") or {}).get("ready")):
                self.session = expected
                frame = max(outcome["frame"], self.latest.tick if self.latest else 0)
                return Sample(expected, frame, {"terminal": outcome})
            if not (runtime.get("battlefield") or {}).get("ready"):
                if expected:
                    raise ConnectionError("awaiting native result")
                return None
            self.laststatus = start
        if not self.actions:
            caps = self.sensor.read("capabilities")
            self.actions = set(caps["actions"]) - {"exit-battle"}
        raw = self.sensor.read("observe")
        world = denoise(raw)
        if not world.get("sessionId") or world.get("perspective") != "viewport":
            raise ValueError("require full native session and player perspective")
        if self.expected_session and self.expected_session != world["sessionId"]:
            raise RuntimeError("Battle differs from saved conversation")
        self.session = self.session or world["sessionId"]
        now = Sample(world["sessionId"], world["frame"], world)
        timing = {"at": now.at, "frame": now.tick, "read_ms": round(1000 * (now.clock - start), 2)}
        # Do not lose an already sampled one-frame revocation on an archive failure.
        try:
            if hasattr(self.log, "later"):
                self.log.later(self.log, "timing", timing)
            else:
                self.log("timing", timing)
        except OSError as exc:
            raise RuntimeError("Failed to journal a completed observation") from exc
        self.latest = now
        return now

    def diff(self, old, sample):
        if sample.world.get("terminal"):
            return [{"kind": "result", "outcome": sample.world["terminal"]["outcome"]}]
        v = sample.world
        if (getattr(self, "expected_player", v.get("player")) != v.get("player")
                or old and old.world.get("player") != v.get("player")):
            raise RuntimeError("Changed player perspective")
        if old is None:
            self.opening_sample = sample
        self.timeline.add(sample.session, sample.tick, v["owned"], v["entities"])
        # The immutable observation can be compressed after releasing the control lock.
        if hasattr(self.log, "later"):
            self.log.later(self.log.sample, sample)
        else:
            self.log.sample(sample)
        if old is None:
            return [{"kind": "start"}]
        signals = list(changes(old.world, v))
        if getattr(self, "event_driven", False):
            for event in signals:
                if event["kind"] in ("joined", "roster-left"):
                    roster = old.world if event["kind"] == "roster-left" else v
                    owned = {str(o["id"]): o for o in rows(roster["owned"])}
                    if own_projectiles(event, owned, roster.get("player")):
                        event["observationOnly"] = True
                if event["kind"] in ("damage", "roster-left"):
                    before = indexes(old.world)[0]
                    event["kinds"] = sorted({before[i].get("kind", "") for i in event["ids"]})
                    if len(event["kinds"]) > 1:
                        event["memberKinds"] = {i: before[i].get("kind", "") for i in event["ids"]}
        return signals

    @staticmethod
    def preflight_events(previous, current):
        """Second read from the driver. No journal, history mutation or polling side effects."""
        return changes(previous.world, current.world)

    @staticmethod
    def facts(sample):
        """Expose the same columns as display(), indexed by public roster ID only."""
        view = sample.world
        mine, visible = indexes(view)
        return {
            "cash": view.get("cash"),
            "frame": sample.tick,
            # Collection predicates evaluate each row without its dictionary key.
            "mine": {i: dict(id=i, type=u.get("type"), health=u.get("health"), mission=u.get("mission"),
                             visible=i in visible, **(u.get("cell") or {})) for i,u in mine.items()},
            "seen": {i: dict(id=i, type=u.get("type"), owner=u.get("owner"), relation=None if u.get("relation") in ("unknown", "") else u.get("relation"),
                             **(u.get("cell") or {})) for i,u in visible.items() if i not in mine},
        }

    @staticmethod
    def validate_condition(rule):
        game_conditions.validate_rule(rule)
        allowed = {"event", "subject", "subjects", "test", "afterMs", "product", "visible", "arrived", "radius", "units"}
        if rule.keys() - allowed:
            raise ValueError(f"unsupported conditions {sorted(rule.keys() - allowed)}")
        if "product" in rule and (not isinstance(rule["product"], str) or not rule["product"].strip()):
            raise ValueError("expected a product name")
        for key in ("visible", "units"):
            if key in rule:
                ids = rule[key]
                if not isinstance(ids, list) or not ids or not all(
                    (isinstance(uid, str) and uid.strip()) or type(uid) is int for uid in ids
                ):
                    raise ValueError("expected non-empty IDs for " + key)
        if "arrived" in rule:
            point = rule["arrived"]
            if not isinstance(point, dict) or ra2_travel.cell(point) != point or not rule.get("units"):
                raise ValueError("arrival requires a position and members")
            radius = rule.get("radius", 0)
            if type(radius) not in (int, float) or not 0 <= radius < float("inf"):
                raise ValueError("invalid arrival radius")
        elif rule.keys() & {"radius", "units"}:
            raise ValueError("arrival modifiers require a destination")

    def ready(self, rule, latest):
        self.validate_condition(rule)
        if "test" in rule and not game_conditions.matches(rule["test"], self.facts(latest)):
            return False
        v = latest.world
        if rule.get("product") and rule["product"] not in active_products(v):
            return False
        own, visible = indexes(v)
        if rule.get("visible") and not set(map(str, rule["visible"])).issubset(visible):
            return False
        if "arrived" in rule:
            dest = rule["arrived"]
            known = visible | own if getattr(self, "player_ui", False) else own
            ids = list(map(str, rule["units"]))
            if not ids or not all(
                i in known
                and max(abs(known[i]["cell"][k] - dest[k]) for k in ("x", "y"))
                <= float(rule.get("radius", 0))
                for i in ids
            ):
                return False
        return True

    def execute(self, request, origin, latest):
        return self.execute_until(request, origin, latest, None)

    def observation_guard(self, request, origin):
        """Bind a typed, context-sensitive interaction for its entire queue/write lifetime."""
        params = request.get("params")
        if (request.get("method") != "act" or not isinstance(params, dict)
                or not isinstance(params.get("action"), str) or params["action"] not in ra2_interactions.CLICKS):
            return None

        def guard(sample):
            if sample.session != origin.session or sample.world.get("terminal"):
                return "interaction session ended"
            try:
                order = sanitize("act", params, self.actions)
                ra2_interactions.context_click(order, origin.world, sample.world, self.actions)
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                return str(exc)[:160] or "interaction changed"

        return guard

    def execute_until(self, request, origin, latest, remaining_ms):
        def same_player(view):
            # A native viewport can never be replaced by spectator data,
            # even on a late writer read in the same game session.
            return (view.get("player") == origin.world.get("player")
                    and view.get("perspective") == origin.world.get("perspective")
                    and view.get("perspective") in (None, "viewport"))

        def preflight(view):
            # All legitimate reads, even for camera settling on an unrelated
            # direct command, may be the only evidence of a membership change.
            check = getattr(remaining_ms, "check_sample", None)
            if check:
                return check(Sample(origin.session, view["frame"], view))
            if "delegated" in request:
                return "missing delegation review"

        focus = None
        focusing = False
        interactions = []
        contextual = None
        try:
            method = request["method"]
            if method not in {
                "batch",
                "order-group",
                "act",
                "look",
                "place-building",
                "check-placement",
                "check-control",
                "garrison",
                "repair-bridge",
                "evacuate",
                "set-primary",
                "camera-follow",
            }:
                raise ValueError("no such operation")
            p = sanitize(method, request.get("params", {}), self.actions)
            v = self.check.read("observe")
            if v.get("sessionId") != origin.session or latest.session != origin.session:
                return {"status": "not-sent", "reason": "foreign session"}
            if not same_player(v):
                return {"status": "not-sent", "reason": "changed player perspective"}
            if v.get("frame", -1) < latest.tick:
                return {
                    "status": "not-sent",
                    "reason": "stale preflight observation",
                    "checkedFrame": v.get("frame"),
                }
            if reason := preflight(v):
                return {"status": "not-sent", "reason": reason, "checkedFrame": v["frame"]}
            if request.get("when") and not self.ready(
                request["when"], Sample(origin.session, v["frame"], v)
            ):
                return {"status": "not-sent", "reason": "condition no longer holds"}
            own, visible = indexes(v)
            locate_new = request.get("locateNew") is True
            if locate_new and not (getattr(remaining_ms, "delegated", False) and request.get("delegated")):
                raise ValueError("incoming member focus needs an active delegated ballot")
            ra2_delegation.preflight(request, v, locating=locate_new)
            ra2_attention.check_members(request, v)
            if method == "act" and p.get("action") in ra2_interactions.CLICKS:
                if "delegated" in request or "membersFrom" in request:
                    raise ValueError("interactions require the actor's own explicit unit selection")
                contextual = p
                ra2_interactions.context_click(contextual, origin.world, latest.world, self.actions)
                method, p = "order-group", ra2_interactions.context_click(contextual, origin.world, v, self.actions)
                interactions.append(dict(contextual, requestedOrder=1))
            if locate_new and (uid := p["units"][0]) not in visible:
                position = ra2_mission._position(own[uid]["cell"])
                focusing = True
                focus = self._write(origin.session, "look", {"cell": position}, remaining_ms)
                focusing = False
                if focus.get("status") != "confirmed":
                    return {**focus, "status": focus.get("status") if focus.get("status") in
                            ("not-sent", "rejected") else "unknown", "focus": focus,
                            "operation": {"status": "not-sent"},
                            "reason": focus.get("reason", "incoming member focus not confirmed")}
                before_tick = v["frame"]
                v = self.check.read("observe")
                if (v.get("sessionId") != origin.session or not same_player(v)
                        or v.get("frame", -1) < max(before_tick, focus.get("frame", 0))
                        or preflight(v)):
                    raise ValueError("incoming mandate changed during focus")
                # Even a confirmed camera movement is not visibility or a movement receipt.
                ra2_delegation.preflight(request, v)
                own, visible = indexes(v)
                if request.get("when") and not self.ready(request["when"], Sample(origin.session, v["frame"], v)):
                    raise ValueError("condition no longer holds after incoming focus")
            if request.get("locate"):
                self.validate_extensions(request)
                key = p["unit"]
                before = indexes(origin.world)[0].get(key)
                subject = own.get(key)
                if (not before or not subject or subject["kind"] != "building"
                        or str(subject["owner"]) != str(v["player"])
                        or any(before.get(k) != subject.get(k) for k in ("kind", "type", "owner", "cell"))):
                    raise ValueError("cannot identify the original owned facility")
                if key not in visible:
                    focusing = True
                    focus = self._write(origin.session, "look", {"cell": subject["cell"]}, remaining_ms)
                    focusing = False
                    if focus["status"] != "confirmed":
                        return {**focus, "focus": focus, "operation": {"status": "not-sent"},
                                "reason": focus.get("reason", "focus not confirmed")}
                    v = self.check.read("observe")
                    own, visible = indexes(v)
                    if (v.get("sessionId") != origin.session or not same_player(v)
                            or v.get("frame", -1) < max(latest.tick, focus.get("frame", 0))
                            or preflight(v)
                            or key not in own or key not in visible
                            or any(own[key].get(k) != before[k] for k in ("kind", "type", "owner", "cell"))
                            or not still_visible({key: before}, visible, [key])):
                        raise ValueError("facility not verified after focus")
                    if request.get("when") and not self.ready(request["when"], Sample(origin.session, v["frame"], v)):
                        raise ValueError("condition no longer holds after focus")
            if getattr(self, "player_ui", False) and method in ("act", "order-group", "batch"):
                old_owned, old_visible = indexes(origin.world)
                then, now = old_visible | old_owned, visible | own
                for order in (p["orders"] if method == "batch" else [p]):
                    keys = ra2_travel.subjects(order)
                    if "target" in order:
                        keys.add(order["target"])
                    known = keys & then.keys()
                    if known and len(still_visible(then, now, known)) != len(known):
                        raise ValueError("subject or target changed since the decision")
            if method in ("act", "order-group", "batch"):
                orders = p["orders"] if method == "batch" else [p]
                for i, order in enumerate(orders):
                    if order.get("action") == "capture":
                        click = building_interaction(order, origin.world, v, self.actions)
                        interactions.append(dict(click, action="capture", requestedOrder=i + 1))
                        if method == "batch":
                            orders[i] = click
                        else:
                            method, p = "act", click
            if method == "check-placement":
                findings = Placement(None).check(v, p["type"], p["cells"])
                return {"status": "observed", "checks": findings["events"], "note": findings["status"]}
            if method == "look" and "x" in p and "y" in p:
                p = {"cell": {"x": p["x"], "y": p["y"]}, "settle": p.get("settle", False)}
            if method == "camera-follow":
                ids = p.get("units", [])
                point = self.focus(ids, v)
                if not point:
                    raise ValueError("no selected unit position available")
                method, p = "look", {"cell": point}
            if method == "look" and not p.pop("settle", False):
                # Standalone pan needs a real native receipt, not five seconds of
                # motionless viewport. Targeted operations still preflight afresh.
                # Internal camera preconditions (placement, set-primary) use look.
                method = "pan"
            if method == "set-primary":
                k = p.get("building") or p.get("unit")
                f = factory_candidates(v).get(k)
                if not f:
                    raise ValueError("facility is not in the owned list")
                if k not in visible:
                    focusing = True
                    focus = self._write(origin.session, "look", {"cell": f["cell"]}, remaining_ms)
                    focusing = False
                    if focus["status"] != "confirmed":
                        return focus
                    v = self.check.read("observe")
                    if (
                        v.get("sessionId") != origin.session
                        or not same_player(v)
                        or v.get("frame", -1) < max(latest.tick, focus.get("frame", 0))
                        or preflight(v)
                        or k not in factory_candidates(v)
                    ):
                        raise ValueError("facility changed")
                    if request.get("when") and not self.ready(
                        request["when"], Sample(origin.session, v["frame"], v)
                    ):
                        return {
                            "status": "partial",
                            "focus": focus,
                            "operation": {"status": "not-sent", "reason": "condition no longer holds"},
                            "checkedFrame": v["frame"],
                        }
                method, p = "act", {"action": "attack", "unit": k, "target": k}
            if method == "evacuate":
                k = p.get("building") or p.get("unit")
                if k not in self.garrisoned or visible.get(k, {}).get("kind") != "building":
                    raise ValueError("no matching garrison receipt")
                method, p = "act", {"action": "deploy", "unit": k}
            if method == "garrison":
                ids = p.get("units") or [p.get("unit")]
                if visible.get(p.get("target"), {}).get("kind") != "building" or any(
                    own.get(k, {}).get("kind") != "infantry" for k in ids
                ):
                    raise ValueError("visible building and owned infantry required")
                ra2_attention.recheck_entry(origin.world, v, ids, p["target"])
                roster = ra2_attention.checked_roster(v, ids, p["target"])
                method, p = "order-group", {"action": "attack", "units": ids, "target": p["target"]}
            if method == "repair-bridge":
                if own.get(p["unit"], {}).get("type") not in ("ENGINEER", "SENGINEER", "YENGINEER") or (
                    visible.get(p["target"], {}).get("type") != "CABHUT"
                ):
                    raise ValueError("engineer and visible bridge hut required")
                method, p = "act", {"action": "attack", "unit": p["unit"], "target": p["target"]}
            if method in ("act", "batch"):
                method, p = production_batch(method, p)
                if not method:
                    raise ValueError(p["error"])
            if method == "place-building" and "cell" in p and "cells" not in p:
                p["cells"] = [p.pop("cell")]
            if method == "place-building":
                p["cells"] = [
                    {"x": c[0], "y": c[1]} if isinstance(c, list) and len(c) == 2 else c for c in p["cells"]
                ]
            blocked = validate_targets(v, method, p)
            if method == "check-control" or (
                blocked and blocked.get("missing") and "delegated" not in request and getattr(self, "player_ui", False)
                and method == request["method"] and not interactions
                and any(i not in own for i in blocked["missing"])
            ):
                if not getattr(self, "player_ui", False):
                    raise ValueError("no dedicated player UI attached")
                if self.page is None or origin.session != self.session:
                    raise ValueError("no bound player page")
                spec = ra2_selection.attempt(method, p, origin.world, v, indexes(origin.world)[1], visible)
                method, p, blocked = "player-order", dict(spec, pageId=self.page), None
            if blocked:
                if focus:
                    return {
                        "status": "partial",
                        "focus": focus,
                        "operation": blocked,
                        "checkedFrame": v["frame"],
                    }
                return dict(**blocked, checkedFrame=v["frame"])
        except (ValueError, IndexError, KeyError, TypeError, AttributeError, ConnectionError) as exc:
            return {
                **({"operation": {"status": "not-sent"}} if focus else {}),
                "status": "unknown" if focusing else ("partial" if focus else "not-sent"),
                "reason": str(exc)[:240],
                "focus": focus,
            }
        def review(frame):
            # Selection and camera settling can span many frames. Do not release
            # a stale conditional order, even if every bar is still lit.
            view = self.check.read("observe")
            if (view.get("sessionId") != origin.session or type(frame) is not int
                    or not same_player(view)
                    or view.get("frame", -1) < frame or preflight(view) or view.get("player") != p["player"]):
                return False
            if request.get("when") and not self.ready(
                request["when"], Sample(origin.session, view["frame"], view)
            ):
                return False
            requested = [s["id"] for s in p["subjects"]]
            if p.get("target"):
                requested.append(p["target"]["id"])
            return len(still_visible(visible, indexes(view)[1], requested)) == len(requested)

        approved_frame = v["frame"]

        def review_scope(view):
            nonlocal approved_frame, roster
            try:
                if (view.get("sessionId") != origin.session or type(view.get("frame")) is not int
                        or not same_player(view)):
                    return False
                current = Sample(origin.session, view["frame"], view)
                if preflight(view) or current.tick < approved_frame:
                    return False
                if request.get("when") and not self.ready(request["when"], current):
                    return False
                if validate_targets(view, method, p):
                    return False
                ra2_delegation.preflight(request, view)
                ra2_attention.check_members(request,view)
                if contextual and ra2_interactions.context_click(contextual, v, view, self.actions) != p:
                    return False
                if request["method"] == "garrison":
                    # The native command is an attack. Revalidate the neutral
                    # building and the actual roster again at the final read.
                    ra2_attention.recheck_entry(v,view,p["units"],p["target"])
                    roster=ra2_attention.checked_roster(view,p["units"],p["target"])
                approved_frame = current.tick
                return True
            except (KeyError, TypeError, ValueError, AttributeError):
                return False

        try:
            if method == "player-order":
                result = self._write(origin.session, method, p, remaining_ms, review=review)
            elif method == "order-group" and (
                contextual or "delegated" in request or "membersFrom" in request or request["method"]=="garrison"
            ):
                # Both fixed and scoped grants may expire on the native client's
                # last observation, between two ticks of our independent sampler.
                result = self._write(origin.session, method, p, remaining_ms, review=review_scope)
            else:
                result = self._write(origin.session, method, p, remaining_ms)
        except (OSError, queue.Empty, KeyError, ValueError, TypeError, RuntimeError) as exc:
            return {"status": "unknown", "focus": focus, "reason": str(exc)[:240]}
        if focus:
            result["focus"] = focus
            if result["status"] in ("not-sent", "rejected"):
                result.update(
                    status="partial", operation={"status": result["status"], "reason": result.get("reason")}
                )
        if request["method"] == "garrison" and result.get("status") == "submitted":
            self.garrisoned.add(p["target"])
        if request["method"] == "set-primary":
            result.update(verified=False, requestedFactory=k)
        if interactions:
            result = dict(result, verified=False, requestedInteractions=interactions)
        checked = approved_frame
        if method == "player-order":
            checked = max(checked, result.get("selectionFrame", 0), result.get("clickFrame", 0))
        receipt = dict(receipt_summary(result), checkedFrame=checked)
        if request["method"] == "garrison" and receipt.get("status") == "submitted":
            receipt["checkedRoster"] = roster
        return receipt

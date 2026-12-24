"""Private, game-neutral cross-attempt memory. No timing loop or action interface."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import unicodedata
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def fingerprint(value):
    return hashlib.sha256(_json(value).encode("utf8")).hexdigest()


def asset_key(files):
    """Fingerprint the operator's selected scenario package without interpreting its contents."""
    if not files:
        return None
    hashes = []
    for path in map(Path, files):
        if not path.is_file() or not path.stat().st_size:
            raise ValueError("Need nonempty local scenario assets")
        digest = hashlib.sha256()
        with path.open("rb") as src:
            for block in iter(lambda: src.read(1024 * 1024), b""):
                digest.update(block)
        hashes.append(digest.hexdigest())
    return fingerprint(["scenario-assets-1", sorted(hashes)])


def board_key(game, level, player, landmarks, spawn, asset=None):
    """The same scenario and initial visible board. Never match on level number alone."""
    key = " ".join(unicodedata.normalize("NFKC", level).split())
    if asset is not None:
        if not key or not game or player is None or not isinstance(asset, str) or not re.fullmatch("[a-f0-9]{64}", asset):
            raise ValueError("Incomplete scenario identity")
        return fingerprint(["campaign-assets-v2", game, key, player, asset])
    anchors = sorted(set(landmarks))
    initial = ["static", anchors] if anchors else ["spawn", sorted(spawn)]
    if not key or not game or player is None or not initial[1]:
        return None
    return fingerprint(["campaign-v1", game, key, player, initial])


_WINS = {"victory", "win"}
_LOSSES = {"defeat", "loss"}
_TABLE = "game_campaign_attempts_v1"
_LINKS = "game_campaign_sources_v2"
_TACTICS = "game_campaign_tactics_v1"


class Archive:
    """Append-only materialized index in the game experience store, separate from tested lessons."""

    def __init__(self, path, profile):
        self.path, self.profile = Path(path).resolve(), fingerprint(str(profile))

    def add_tactics(self, item, cases):
        """Optional immutable companion to an already settled, verified attempt."""
        if not cases:
            return False
        base = fingerprint(item)
        sid = item["session"]
        body = _json({"session": sid, "base": base, "cases": cases})
        digest = fingerprint(body)
        with closing(sqlite3.connect(self.path.as_uri()+"?mode=rw", uri=True, timeout=3)) as db, db:
            row = db.execute(f"SELECT digest FROM {_TABLE} WHERE profile=? AND session=?",
                             (self.profile, sid)).fetchone()
            if row != (base,):
                raise ValueError("Tactical record has no matching completed attempt")
            db.execute(f"""CREATE TABLE IF NOT EXISTS {_TACTICS}(
                profile TEXT NOT NULL, session TEXT NOT NULL, digest TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(profile,session))""")
            put = db.execute(f"INSERT OR IGNORE INTO {_TACTICS} VALUES (?,?,?,?)",
                             (self.profile, sid, digest, body))
            if db.execute(f"SELECT digest,payload FROM {_TACTICS} WHERE profile=? AND session=?",
                          (self.profile, sid)).fetchone() != (digest, body):
                raise ValueError("Tactical records for this attempt differ")
            return bool(put.rowcount)

    def load_tactics(self, items, *, pin=None):
        """Items have already passed load()'s player, scenario and start-time checks."""
        if not items or pin == {}:
            if pin:
                raise ValueError("Unbound tactical records")
            return {}, {}
        data, found = {}, {}
        with closing(sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True, timeout=3)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_TACTICS,)).fetchone():
                for item in items:
                    sid = item["session"]
                    if pin is not None and sid not in pin:
                        continue
                    row = db.execute(f"SELECT digest,payload FROM {_TACTICS} WHERE profile=? AND session=?",
                                     (self.profile, sid)).fetchone()
                    if not row:
                        continue
                    digest, body = row
                    entry = json.loads(body)
                    base = item["sourceDigest"] if "sourceScope" in item else fingerprint(item)
                    if fingerprint(body) != digest or entry["session"] != sid or entry["base"] != base:
                        raise ValueError("Broken tactical provenance")
                    found[sid] = digest
                    data[_ref(item)] = entry["cases"]
        if pin is not None and pin != found:
            raise ValueError("Original tactical record missing or changed")
        return data, found

    def save(self, item):
        if (
            not item.get("scope")
            or not item.get("session")
            or item.get("version") != 1
            or item["outcome"] not in _WINS | _LOSSES | {"draw"}
            or item["ended"] < item["started"]
        ):
            raise ValueError("Invalid campaign evidence")
        data = _json(item)
        key = (self.profile, item["session"])
        digest = fingerprint(item)
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.execute(f"""CREATE TABLE IF NOT EXISTS {_TABLE}(
                profile TEXT NOT NULL, session TEXT NOT NULL, scope TEXT NOT NULL,
                ended REAL NOT NULL, outcome TEXT NOT NULL, digest TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(profile,session))""")
            db.execute(f"CREATE INDEX IF NOT EXISTS campaign_v1_recent ON {_TABLE}(profile,scope,ended)")
            put = db.execute(
                f"INSERT OR IGNORE INTO {_TABLE} VALUES(?,?,?,?,?,?,?)",
                (*key, item["scope"], item["ended"], item["outcome"], digest, data),
            )
            old = db.execute(
                f"SELECT digest,payload,scope,ended,outcome FROM {_TABLE} WHERE profile=? AND session=?", key
            ).fetchone()
            if old != (digest, data, item["scope"], item["ended"], item["outcome"]):
                raise ValueError("Conflicting evidence for the same match")
            return bool(put.rowcount)

    def link(self, item, scope, contacts, source_journal, *, write=True):
        """Append a verified lookup, never edit or duplicate the source attempt."""
        sid = item["session"]
        if not scope or not item.get("scope") or scope == item["scope"]:
            raise ValueError("Expected an older attempt with a different opening signature")
        payload = _json(dict(sourceScope=item["scope"], sourceDigest=fingerprint(item),
                             scope=scope, contacts=contacts, sourceJournal=source_journal))
        data = (self.profile, sid, scope, fingerprint(payload), payload)
        mode = "rw" if write else "ro"
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True, timeout=3)) as db, db:
            if db.execute(
                f"SELECT digest,payload,scope,ended,outcome FROM {_TABLE} WHERE profile=? AND session=?",
                (self.profile, sid),
            ).fetchone() != (fingerprint(item), _json(item), item["scope"], item["ended"], item["outcome"]):
                raise ValueError("Historical run missing or different from its archive")
            if not write:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_LINKS,)).fetchone():
                    old = db.execute(f"SELECT * FROM {_LINKS} WHERE profile=? AND session=?",
                                     (self.profile, sid)).fetchone()
                    if old is not None and old != data:
                        raise ValueError("Conflicting association for a settled run")
                return False
            db.execute(f"""CREATE TABLE IF NOT EXISTS {_LINKS}(
                profile TEXT NOT NULL, session TEXT NOT NULL, scope TEXT NOT NULL,
                digest TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(profile,session))""")
            inserted = db.execute(f"INSERT OR IGNORE INTO {_LINKS} VALUES (?,?,?,?,?)", data)
            if db.execute(f"SELECT * FROM {_LINKS} WHERE profile=? AND session=?",
                          (self.profile, sid)).fetchone() != data:
                raise ValueError("Conflicting association for a settled run")
            return bool(inserted.rowcount)

    def load(self, scope, current, before, *, pin=None):
        if not scope or not self.path.is_file():
            if pin:
                raise ValueError("Pinned campaign archive unavailable")
            return []
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=0.6)) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_TABLE,)
            ).fetchone():
                if pin:
                    raise ValueError("Missing pinned campaign table")
                return []
            records = db.execute(
                f"""SELECT session,ended,outcome,digest FROM {_TABLE}
                WHERE profile=? AND scope=? AND session<>? AND ended<? ORDER BY ended DESC,session""",
                (self.profile, scope, current, before),
            ).fetchall()
            links = {}
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_LINKS,)).fetchone():
                joined = db.execute(
                    f"""SELECT a.session,a.ended,a.outcome,a.digest,a.scope,b.digest,b.payload FROM {_LINKS} b
                    JOIN {_TABLE} a USING(profile,session)
                    WHERE b.profile=? AND b.scope=? AND a.session<>? AND a.ended<?""",
                    (self.profile, scope, current, before),
                )
                for sid, ended, outcome, original, source_scope, digest, raw in joined:
                    if pin is not None and sid not in pin:
                        continue
                    link = json.loads(raw)
                    if (fingerprint(raw) != digest or link["sourceDigest"] != original
                            or link["sourceScope"] != source_scope
                            or link["scope"] != scope or link["sourceScope"] == scope
                            or set(link) != {"sourceScope", "sourceDigest", "scope", "contacts", "sourceJournal"}):
                        raise ValueError("Unverifiable scenario association")
                    links[sid] = link
                    records.append((sid, ended, outcome, original))
                records.sort(key=lambda row: (-row[1], row[0]))
            # Preserve at least the last attempt of either result even after many retries.
            if pin is None:
                chosen = {v[0] for v in records[:10]}
                for group in (_LOSSES, _WINS):
                    row = next((v for v in records if v[2] in group), None)
                    if row:
                        chosen.add(row[0])
            else:
                chosen = set(pin)
                if len(chosen) > 12 or not chosen.issubset({v[0] for v in records}):
                    raise ValueError("Missing original campaign memory")
            known = []
            for sid, ended, outcome, digest in records:
                if sid not in chosen:
                    continue
                body = db.execute(
                    f"SELECT payload FROM {_TABLE} WHERE profile=? AND session=?", (self.profile, sid)
                ).fetchone()[0]
                item = json.loads(body)
                if (
                    fingerprint(item) != digest
                    or item.get("version") != 1
                    or item["session"] != sid
                    or item["scope"] != links.get(sid, {}).get("sourceScope", scope)
                    or item["outcome"] != outcome
                    or item["ended"] != ended
                ):
                    raise ValueError("Mismatched campaign index")
                if sid in links:
                    item.update(links[sid])
                if pin is not None and pin.get(sid) != fingerprint(item):
                    raise ValueError("Mismatched campaign index")
                known.append(item)
            return known


def _ref(attempt):
    return fingerprint(attempt["session"])[:12]


def _flag(item):
    return {"attempt": _ref(item), "result": item["outcome"]}


def _status(o):
    changes = {
        k: o[k]
        for k in ("owned", "hit", "lastHit", "drop", "lastHP")
        if o.get(k) is not None and (k != "drop" or o[k])
    }
    if o.get("interactions"):
        changes["orders"] = {k: v for k, v in list(o["interactions"].items())[:3]}
    return dict(kind=o["kind"], cell=o["cell"], first=o["first"], last=o["last"], **changes)


def _landmark(o):
    return (o["kind"], *o["cell"])


def _eventful(o):
    return bool(o.get("interactions") or o.get("hit") or ("owned" in o and not o["firstMine"]))


def _proximity(item, o):
    """Rank observations that preceded a screen update. Correlation, not a mission predicate."""
    moments = [v[0] for v in o.get("interactions", {}).values()]
    if not o["firstMine"] and "owned" in o:
        moments.append(o["owned"])
    if "lastHit" in o:
        moments.append(o["lastHit"])
    prompts = [r["frame"] for r in item["signals"] if len(_signal(r["text"])) > 4]
    return min((t - at for at in moments for t in prompts if t >= at), default=float("inf"))


def _ranked(item):
    """Don't let a bulk transfer of ownership swamp a distinctive site transformation."""
    places = [o for o in item["landmarks"] if _eventful(o)]
    changes = Counter(o["owned"] for o in places if "owned" in o and not o["firstMine"])
    kinds = defaultdict(set)
    for o in places:
        kinds[tuple(o["cell"])].add(o["kind"])

    def priority(site):
        changed = len(kinds[tuple(site["cell"])]) > 1
        solo = changes[site.get("owned")] == 1 and not site["firstMine"]
        return (
            not changed,
            not (site.get("interactions") or solo),
            _proximity(item, site),
            -site.get("drop", 0),
            -site["first"],
        )

    return sorted(places, key=priority)


def _focus(item):
    ordered = _ranked(item)
    if not ordered:
        return []
    important = ordered[:3]
    hazard = max(ordered, key=lambda o: o.get("drop", 0))
    if hazard.get("drop") and hazard not in important:
        important.append(hazard)
    else:
        important = ordered[:4]
    return sorted(important, key=lambda o: o["first"])


def checkpoints(item, views):
    """Store same-frame facts without inferring that a HUD message was caused by a unit."""
    ranked = _ranked(item)
    for prompt in item["signals"]:
        frame = prompt["frame"]
        if frame not in views:
            continue
        units, buildings = views[frame]
        presence = {(kind, x, y): (mine, hp) for _, kind, x, y, mine, hp in buildings}
        site = next(
            (s for s in ranked if s["first"] <= frame <= s["last"] and _landmark(s) in presence), None
        )
        if not site:
            continue
        mine, hp = presence[_landmark(site)]
        x, y = site["cell"]
        near = Counter(k for _, k, u, v, _ in units if max(abs(x - u), abs(y - v)) <= 5)
        prompt["nearby"] = {
            "kind": site["kind"],
            "cell": site["cell"],
            "mine": mine,
            "hp": hp,
            "myVisibleWithin5": dict(near.most_common(10)),
        }
    return item


def _approach(item, landmark):
    """A sparse index into *one* continuous trace. Never join two paths or propose a route."""
    x, y = landmark["cell"]
    metric = lambda p: max(abs(p[0] - x), abs(p[1] - y))
    best = None
    for group in item["tracks"]:
        points = group["points"]
        if len(points) < 5:
            continue
        end = min(range(len(points)), key=lambda n: metric(points[n]))
        if end < 4 or metric(points[end]) > 5:
            continue
        before = max(range(end), key=lambda n: metric(points[n]))
        gain = metric(points[before]) - metric(points[end])
        if gain < 4:
            continue
        score = (metric(points[end]), -gain, -points[end][2])
        if not best or score < best[0]:
            best = score, group["kind"], points[before : end + 1]
    if not best:
        return None
    _, kind, pts = best
    pick = sorted({round(i * (len(pts) - 1) / 6) for i in range(7)})
    return {
        **_flag(item),
        "near": landmark["kind"],
        "cell": landmark["cell"],
        "kind": kind,
        "sampledCells": [pts[k][:2] for k in pick],
        "frames": [pts[0][2], pts[-1][2]],
        "observedDrop": sum(v[4] for v in pts),
        "steps": len(pts) - 1,
    }


def _path(row):
    item, segment, index = row
    pts = segment["points"][index : index + 7]
    x, y, start, key = pts[0][:4]
    result = dict(
        **_flag(item),
        kind=segment["kind"],
        cell=[x, y],
        frame=start,
        nextCells=[v[:2] for v in pts[1:]],
        through=pts[-1][6],
        observedDrop=sum(v[4] for v in pts),
    )
    if key:
        order = next((o for o in item["orders"] if o["step"] == key), None)
        # An observed arrival closes the command. It cannot explain the next
        # departure, even if this unit started moving again without an order.
        if order and (order.get("atTarget", pts[0][6] + 1) > pts[0][6] and order.get("intended") != [x, y]):
            result["order"] = key
            result["submitted"] = order["frame"]
            if "atTarget" in order:
                result["observedArrival"] = order["atTarget"]
    return result


def _signal(line):
    return "".join(unicodedata.normalize("NFKC", line).split()).casefold()


def _brief(site):
    return {
        "kind": site["kind"],
        "cell": site["cell"],
        "frame": site["first"],
        **({"lossOfHP": site["drop"]} if site.get("drop") else {}),
        **({"finalSeenHP": site["lastHP"], "lastHit": site["lastHit"]} if "lastHit" in site else {}),
        **({"actions": list(site["interactions"])[:2]} if site.get("interactions") else {}),
        **({"mineThen": True} if "owned" in site else {}),
    }


class Memories:
    """Read-only snapshots. Roles have independent, bounded context and delivery state."""

    def __init__(self, items):
        self.items = list(items)
        self.sites = defaultdict(list)
        self.wounds = defaultdict(list)
        self.routes = defaultdict(list)
        self.signals = defaultdict(list)
        self.obstacles = defaultdict(list)
        self.roles = {}
        self.lock = threading.RLock()
        self.pin = {v["session"]: fingerprint(v) for v in items}
        self.by_ref = {_ref(a): a for a in items}
        if len(self.by_ref) != len(items) or len({v["scope"] for v in items}) > 1:
            raise ValueError("Mixed or duplicate attempts")
        # Most recent first. Per-tile support counts distinct runs, never the number of units.
        for run in self.items:
            for feature in run["landmarks"]:
                if _eventful(feature):
                    self.sites[(feature["kind"], *feature["cell"])].append((run, feature))
            for entry in run["signals"]:
                self.signals[_signal(entry["text"])].append((run, entry))
            for order in run["orders"]:
                if "held" in order:
                    self.obstacles[(order["kind"], *order["from"])].append((run, order))
            for group in run["tracks"]:
                pts = group["points"]
                for idx, pt in enumerate(pts):
                    key = (group["kind"], *pt[:2])
                    if pt[4]:
                        self.wounds[key].append((run, pt))
                    if idx + 1 < len(pts):
                        self.routes[key].append((run, group, idx))
        self.shared = self._stable()
        self.featured = {_landmark(v) for a in self.items for v in _focus(a)}
        self.featured.update(_landmark(o) for o in self.shared[:5])
        self._opening = self._index()

    def _stable(self):
        seen = Counter()
        late = Counter()
        for item in self.items:
            seen.update({_landmark(v) for v in item["landmarks"]})
            late.update({_landmark(o) for o in _ranked(item)[:4]})
        ranked = sorted(seen, key=lambda k: (-late[k], -seen[k], -len(self.sites.get(k, ())), k))
        return [
            {"kind": k[0], "cell": list(k[1:]), "attempts": count}
            for k in ranked
            if (count := seen[k]) > 1 and k in self.sites
        ]

    def _index(self):
        if not self.items:
            return {}
        selected = [self.items[0]]
        fastest = min((i for i in self.items if i["outcome"] in _WINS),
                      key=lambda i: i["ended"] - i["started"], default=None)
        if fastest and fastest not in selected:
            selected.append(fastest)
        for results in (_LOSSES, _WINS):
            other = next((i for i in self.items if i["outcome"] in results), None)
            if other and other not in selected:
                selected.append(other)
        summary = []
        approaches = []
        for a in selected:
            focus = _focus(a)
            important = {_landmark(o): o for o in focus}
            views = [
                s
                for s in a["signals"]
                if s.get("nearby")
                and s["nearby"].get("hp") is not None
                and _landmark(s["nearby"]) in important
            ]

            def impact(signal, important=important):
                site = important[_landmark(signal["nearby"])]
                return (
                    site.get("drop", 0),
                    signal["frame"] >= site.get("hit", 0),
                    signal["confidence"],
                    signal["frame"],
                )

            final_view = max(views, key=impact, default=None)
            summary.append(
                {
                    **_flag(a),
                    "endFrame": a["frame"],
                    "elapsedSec": round(a["ended"] - a["started"]),
                    "myReview": a["review"][:200],
                    **({"revisit": a["revisit"]} if a.get("revisit") else {}),
                    "observed": [_brief(o) for o in focus],
                    "lastHUD": [s["text"][:36] for s in a["signals"][-2:]],
                    **({"pastSnapshot": final_view} if final_view else {}),
                }
            )
            options = [*self.shared[:3], *_ranked(a)[:4]] if len(selected) == 1 else _ranked(a)[:4]
            present = {_landmark(o) for o in a["landmarks"]}
            for o in options:
                if _landmark(o) in present and (route := _approach(a, o)):
                    approaches.append(route)
                    break
        return {
            "sameBoard": len(self.items),
            "attempts": summary,
            "repeatLandmarks": self.shared[:5],
            "approaches": approaches,
        }

    def opening(self):
        from copy import deepcopy

        return deepcopy(self._opening)

    def _at(self, kind, pos, enter=None, limit=3):
        key = (kind, *pos)
        seen = set()
        result = []
        for r in self.routes.get(key, ()):
            run, _segment, _i = r
            ref = _ref(run)
            if ref in seen:
                continue
            seen.add(ref)
            best = r
            if enter is not None:
                best = next(
                    (
                        v
                        for v in self.routes[key]
                        if v[0] is run and v[2] and v[1]["points"][v[2] - 1][:2] == list(enter)
                    ),
                    best,
                )
            result.append(_path(best))
            if len(result) >= limit:
                break
        return result

    def query(self, pos=None, kind=None):
        if pos is None:
            return self.opening()
        if (
            not isinstance(pos, (list, tuple))
            or len(pos) != 2
            or not all(type(i) is int for i in pos)
            or (kind is not None and not isinstance(kind, str))
        ):
            return {"error": "Expected an observed coordinate and optional type"}
        key = tuple(pos)
        types = (
            [kind]
            if kind
            else sorted(
                {
                    k[0]
                    for index in (self.routes, self.sites, self.obstacles, self.wounds)
                    for k in index
                    if k[1:] == key
                }
            )
        )
        return {
            "paths": [p for name in types for p in self._at(name, pos)][:5],
            "places": [
                {**_flag(a), **_status(o)} for name in types for a, o in self.sites.get((name, *key), ())
            ][:4],
            "hits": [self._hurt(a, name, o) for name in types for a, o in self.wounds.get((name, *key), ())][
                :4
            ],
            "pauses": [self._hold(r, o) for name in types for r, o in self.obstacles.get((name, *key), ())][
                :3
            ],
        }

    @staticmethod
    def _hurt(item, kind, point):
        return {
            **_flag(item),
            "kind": kind,
            "cell": point[:2],
            "frame": point[2],
            "through": point[6],
            "observedDrop": point[4],
        }

    @staticmethod
    def _hold(run, order):
        return {
            **_flag(run),
            "frame": order["frame"],
            "order": order["step"],
            "cell": order["from"],
            "intended": order["intended"],
            "stillAtSameCellSec": order["held"],
        }

    def observe(self, role, tick, movers, buildings, hud):
        if not self.items:
            return {}
        with self.lock:
            last, seen, previous = self.roles.get(role, (-1, set(), {}))
            if tick < last or (tick == last and not hud):
                return {}
            positions = {u: (x, y) for u, _, x, y, _ in movers}
            self.roles[role] = (tick, seen, positions)
            candidates = []
            for line in hud:
                signal = _signal(line)
                k = ("signal", signal)
                old = self.signals.get(signal)
                if old and k not in seen and len(signal) > 4:
                    past, record = old[0]
                    candidates.append((6, k, {"thenHUD": {**_flag(past), **record}}))
            # A late HUD read can arrive in a supplement for this frame. Do
            # not replay movement or consume a second budget of place cues.
            for _, kind, x, y, mine, hp in buildings if tick != last else ():
                key = (kind, x, y)
                past = self.sites.get(key)
                if not past or key not in self.featured:
                    continue
                k = ("site", key, mine)
                if k in seen:
                    continue
                lost = next(((a, o) for a, o in past if a["outcome"] in _LOSSES and o.get("hit")), None)
                a, o = lost or past[0]
                candidates.append((7 if lost else 5, k, {"thenPlace": {**_flag(a), **_status(o)}}))
            if tick != last and role not in ("base", "speaker"):
                for u, kind, x, y, _ in movers:
                    cell = (x, y)
                    if previous.get(u) == cell:
                        continue
                    key = (kind, x, y)
                    hurt = ("hurt", kind, x // 5, y // 5)
                    if self.wounds.get(key) and hurt not in seen:
                        a, o = max(self.wounds[key], key=lambda r: r[1][4])
                        candidates.append((4, hurt, {"thenHit": self._hurt(a, kind, o)}))
                    if self.obstacles.get(key) and ("pause", key) not in seen:
                        a, o = self.obstacles[key][0]
                        candidates.append((4, ("pause", key), {"thenPause": self._hold(a, o)}))
                    # Budget geography, not actions. The map query can always read another cell.
                    zone = ("crossing", kind, x // 6, y // 6)
                    if zone in seen or key not in self.routes:
                        continue
                    paths = self._at(kind, cell, previous.get(u), limit=2)
                    attention = int(any(p["observedDrop"] for p in paths))
                    candidates.append((1 + attention, zone, {"thenPaths": paths}))
            emitted = {}
            for _, key, details in sorted(candidates, key=lambda v: -v[0]):
                if key in seen or emitted.keys() & details.keys():
                    continue
                if len(_json({**emitted, **details})) > 850:
                    continue
                emitted.update(details)
                seen.add(key)
                if len(emitted) >= 2:
                    break
            return emitted

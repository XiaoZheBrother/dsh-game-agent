"""Read-only director. Inputs are positions in a common, projected world plane."""

from dataclasses import dataclass
from math import hypot


@dataclass(frozen=True)
class Subject:
    uid: str
    x: float
    y: float
    hp: float | None = None


@dataclass(frozen=True)
class Scene:
    center: tuple
    size: tuple
    friendly: tuple
    opposing: tuple


@dataclass(frozen=True)
class Shot:
    center: tuple
    subject: tuple
    reason: str


def distance(a, b, size):
    return hypot((a[0] - b[0]) / size[0], (a[1] - b[1]) / size[1])


def around(items):
    return tuple(sum(p[i] for p in items) / len(items) for i in range(2))


class Framing:
    """Spatial hysteresis and dwell time are independent of game speed and tactics."""

    def __init__(self):
        self.last = self.since = -1e9
        self.focus = self.candidate = None
        self.hp = {}
        self.hit = {}
        self.locked = frozenset()
        self.coverage = None

    def committed(self, now):
        # A submitted pan is not a new viewport. Always re-read the real center.
        self.last = now

    def choose(self, scene, now, spoken=()):
        center, size = scene.center, scene.size
        allies = {a.uid: (a.x, a.y) for a in scene.friendly}
        enemies = {a.uid: (a.x, a.y) for a in scene.opposing}
        hp = {a.uid: a.hp for a in scene.friendly if a.hp is not None}
        self.hit = {k: t for k, t in self.hit.items() if k in allies and now - t < 2}
        self.hit.update({k: now for k, h in hp.items() if self.hp.get(k, h) > h})
        self.hp = hp
        # Prefer the strongest local cluster, not a midpoint in empty space
        # between two engagements. The number of candidates is bounded.
        groups = {}
        for uid, p in enemies.items():
            key = tuple(int(x // (0.22 * s)) for x, s in zip(p, size))
            groups.setdefault(key, []).append(uid)
        best = None
        for block in sorted(groups.values(), key=len, reverse=True)[:20]:
            seed = around([enemies[k] for k in block])
            ids = frozenset(k for k, p in enemies.items() if distance(seed, p, size) < 0.26)
            if not ids:
                continue
            front = around([enemies[k] for k in ids])
            near = [(distance(front, p, size), k, p) for k, p in allies.items()]
            near = sorted(row for row in near if row[0] < 0.44)
            if not near:
                continue
            hurt = [p for _, k, p in near if k in self.hit]
            side = around((hurt or [p for _, _, p in near])[:4])
            point = tuple(0.65 * a + 0.35 * b for a, b in zip(front, side))
            score = min(len(ids), 8) + min(len(hurt), 3) * 1.3 + min(len(near), 5) * 0.24
            if self.locked & ids:
                score += 2.6
            if spoken and (ids.intersection(spoken) or any(k in spoken for _, k, _ in near)):
                score += 1.6
            if best is None or score > best[0]:
                best = (score, point, ids)
        if best:
            if not self.locked:
                # Keep a margin for the opposite flank of a formation. Use
                # the current composition as a reference, not a fixed base.
                self.origin = center
                self.coverage = []
                for i, s in enumerate(size):
                    span = sorted(p[i] for p in allies.values() if abs(p[i] - center[i]) <= 0.5 * s)
                    trim = len(span) // 12
                    self.coverage.append((span[trim], span[-trim - 1], center[i]) if len(span) >= 8 else None)
            _, point, self.locked = best
            reason = "engagement"
        else:
            self.locked = frozenset()
            cues = [allies[k] for k in spoken if k in allies]
            if self.hit:
                point = allies[max(self.hit, key=self.hit.get)]
                reason = "damage"
            elif cues:
                point = cues[0]
                reason = "commentary"
            else:
                self.candidate = self.focus = None
                return
        self.focus = point
        # Reframe only after the subject leaves the comfortable inner rectangle.
        if all(abs(a - b) <= 0.25 * s for a, b, s in zip(point, center, size)):
            self.candidate = None
            return
        if self.candidate is None or distance(self.candidate, point, size) > 0.24:
            self.candidate, self.since = point, now
            return
        if now - self.since < 0.32 or now - self.last < 3.2:
            return
        # Do not throw an already visible opponent off screen for a prettier shot.
        # Protect both axes independently when a second front is present.
        aim = []
        for i, s in enumerate(size):
            c = center[i]
            keep = [p[i] for p in enemies.values() if abs(p[i] - c) <= 0.5 * s]
            a = point[i]
            if best and self.coverage[i]:
                left, right, home = self.coverage[i]
                # Reserve some breathing room in a broad defensive formation.
                # Release it if the engagement actually moves out of that area.
                if left - 0.24 * s <= a <= right + 0.24 * s:
                    # Keep reserve space outside the defenders. On very
                    # wide axes still bring the main subject into the inner box.
                    safe = min(max(a, min(home, right - 0.30 * s)), max(home, left + 0.30 * s))
                    margin = 0.24 * s
                    a = min(max(safe, a - margin), a + margin)
                    if right - left > 0.4 * s:
                        # Prefer the dominant axis for a diagonal entry so the
                        # other edge remains available for a second attack.
                        delta = [abs(point[j] - self.origin[j]) / size[j] for j in range(2)]
                        limit = 0.22 if delta[i] == max(delta) else 0.05
                        a = min(max(a, home - limit * s), home + limit * s)
            if keep:
                a = min(max(a, min(c, max(keep) - 0.45 * s)), max(c, min(keep) + 0.45 * s))
            aim.append(a)
        if not best and reason == "damage" and distance(point, center, size) < 0.38:
            return
        if distance(aim, center, size) < 0.17:
            return
        return Shot(tuple(aim), point, reason)

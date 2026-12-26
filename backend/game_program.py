"""Output side of a single-viewport director. No calls to the driver or models.

A gameplay locator sometimes MUST move the physical camera. A recording can
bridge a short excursion when (and only when) an observed return confirms it.
Time is in seconds on the source clock, before any edit or speed conversion.
"""
from dataclasses import dataclass
from math import ceil, isfinite
from statistics import median

from game_framing import distance, speech_subjects


@dataclass(frozen=True)
class View:
    at: float
    center: tuple
    size: tuple
    key: str
    purpose: str
    previous_at: float
    session: str


class Switcher:
    """Only the output needs to see the return. Gameplay never waits for it."""

    def __init__(self, transient=.8):
        self.transient = transient
        self.previous = self.current = None
        self.protect = False
        self.returning = False

    def observe(self, view, protected=False, *, retained=None):
        """An explicit take, on-air subject or an unexplained move wins by default."""
        a, b, c = self.previous, self.current, view
        if b and b.session == c.session and b.size == c.size and b.center == c.center:
            self.protect |= protected
            return
        protected_before = self.protect
        was_return, self.returning = self.returning, False
        self.previous, self.current, self.protect = b, c, protected
        if not (a and b and a.session == b.session == c.session and a.size == b.size == c.size
                and 0 < c.at-b.at <= self.transient
                and 0 <= b.at-b.previous_at < .4 and 0 <= c.at-c.previous_at < .4):
            return
        out = distance(a.center, b.center, b.size)
        back = distance(b.center, c.center, b.size)
        gap = distance(a.center, c.center, b.size)
        # Same part of the map on either side of a distinctly different view.
        # An intentional progression A -> B -> C must not become a teleport.
        if min(out, back) < .45 or gap > min(.7, .55*min(out, back)):
            return
        if b.purpose != "locator" or protected_before or c.purpose == "unknown":
            if retained is not None:
                reason = b.purpose
                if reason == "locator":
                    reason = "protected" if protected_before else "unknown"
                retained.append(dict(key=b.key, start=b.at, stop=c.at, reason=reason,
                                     previousBridge=was_return))
            return
        self.previous = a
        self.returning = True
        return dict(key=b.key, returnKey=c.key, start=b.at, stop=c.at,
                    enter=[b.previous_at, b.at], leave=[c.previous_at, c.at],
                    before=a.center, during=b.center, after=c.center)


def plan(samples, movements, played, projection):
    """Correlate verified moves, player observations and actual playback receipts.

    This is a presentation-only pass over the closed journal. Gaps, mixed
    sessions and uncertain movements are never an invitation to synthesize
    pictures. A new adapter supplies the projection and receipt interpretation.
    """
    switcher = Switcher()
    pans = iter(sorted(movements, key=lambda x: x["at"]))
    pan = next(pans, None)
    lines = sorted((r for r in played if r.get("status") in {"played", "interrupted"} and r.get("audio") is True
                    and type(r.get("started")) in (int, float) and r["started"] < r["at"]),
                   key=lambda r: r["started"])
    by_frame = {}
    for row in lines:
        by_frame.setdefault((row["session"], row["frame"]), []).append(row)
    cues, cuts, changes, boundaries, retained = {}, [], [], [], []
    active, recent, index = [], [], 0
    last = prior = last_session = last_world = shot_before = None
    mentions = getattr(projection, "mentions", None)
    for meta, world in samples:
        at, frame = meta["at"], meta["frame"]
        session = world["sessionId"]
        if (not session or world["frame"] != frame or (last_session and session != last_session)
                or (prior and (at < prior[0] or frame < prior[1]))):
            raise ValueError("discontinuous recording")
        prior, last_session = (at, frame), session
        scene = projection.scene(world)
        if not scene:
            switcher = Switcher()
            if last:
                boundaries.append(at)
            last = last_world = shot_before = None
            recent.clear()
            continue
        for row in by_frame.pop((session, frame), ()):
            ids, source = speech_subjects(projection, row, world, row.get("actionSubjects", ()))
            cues[row["step"]] = dict(step=row["step"], start=row["started"], stop=row["at"],
                                     origin=at, frame=frame, ids=ids, source=source,
                                     seenAtSource=bool(projection.visible_points(world, ids)) if ids else False,
                                     seen=[], samples=0, visible=0)
        while index < len(lines) and lines[index]["started"] <= at:
            line = lines[index]
            index += 1
            if line["session"] == session and line["step"] in cues:
                active.append((cues[line["step"]], line))
        active = [(cue, line) for cue, line in active if at < cue["stop"]]
        protected = False
        changed = not last or scene.center != last.center or scene.size != last.size
        if changed:
            shot_before = last_world
        for cue, line in active:
            cue["samples"] += 1
            # The game might briefly reveal the only view of a subject she
            # is talking about. A name match can veto removal, not direct a pan.
            if (mentions and shot_before and line.get("scope") == "scene"
                    and "focusIds" not in line and not cue["ids"]
                    and mentions(line["text"], world) and not mentions(line["text"], shot_before)):
                protected = True
                if changed or "mentionedAt" not in cue:
                    cue.setdefault("mentionedAt", []).append(at)
            if cue["ids"] and projection.visible_points(world, cue["ids"]):
                cue["visible"] += 1
                # A continuous interval in the observation stream, not proof
                # of pixel-level visibility through trees or other objects.
                if not cue["seen"] or not last or cue["seen"][-1][1] != last.at:
                    cue["seen"].append([at, at])
                cue["seen"][-1][1] = at
                protected = True
        # The observation may have been sampled between send and settlement.
        # Consume a movement only on a change, never on the old viewport.
        recent = [p for p in recent if at-p["at"] < .4]
        while pan and pan["at"] <= at:
            if pan["session"] == session and at-pan["at"] < .4:
                recent.append(pan)
                # A manual reaffirmation of this exact same shot also owns it.
                if pan["purpose"] == "manual" and (pan.get("confirmedCenter") == scene.center
                        or (not changed and pan.get("confirmedCenter") is None)):
                    protected = True
            pan = next(pans, None)
        known = (len(recent) == 1 and last and at-recent[0]["at"] < .4
                 and recent[0]["frame"] <= frame)
        item = recent[0] if known else {}
        purpose, key = item.get("purpose", "unknown"), item.get("key", "")
        if item.get("confirmedCenter") and item["confirmedCenter"] != scene.center:
            purpose = "unknown"
        view = View(at, scene.center, scene.size, key, purpose, last.at if last else at, session)
        if changed:
            recent.clear()
            changes.append(dict(at=at, frame=frame, center=scene.center, size=scene.size,
                                key=key, purpose=purpose))
            if purpose in {"manual", "unknown"}:
                boundaries.append(at)
        if protected and (changed or not switcher.protect):
            boundaries.append(at)
        if corridor := switcher.observe(view, protected, retained=retained):
            cuts.append(corridor)
        last, last_world = view, world
    for cue in cues.values():
        # A review marker is not a command to show a past shot as live.
        # The source time is meaningful only when the subject was there.
        if cue["seenAtSource"] and cue["samples"] and cue["visible"] * 2 < cue["samples"]:
            cue["reviewAt"] = cue["origin"]
    return dict(version=1, clock="epoch-seconds", session=last_session,
                views=changes, bridges=cuts, speech=list(cues.values()),
                retained=retained, boundaries=sorted(set(boundaries)))


def align_cut(cut, frame_at, differences, fps):
    """Snap both edges to a unique raster change or leave the footage alone.

    differences[n] is the mean absolute luma change (0..255) from n-1 to n
    within the playing field. frame_at converts source dates to video frames.
    """
    if not differences or fps <= 0 or any(not isfinite(v) or not 0 <= v <= 255 for v in differences.values()):
        return
    threshold = max(7., 5*median(differences.values()))
    # The envelope includes fractional-frame rounding of a prior menu cut.
    allowance = max(1, ceil(.18*fps))
    edges = []
    for label in ("enter", "leave"):
        lo, hi = map(frame_at, cut[label])
        peaks = sorted(((d, i) for i, d in differences.items()
                        if lo-allowance <= i <= hi+allowance and d >= threshold), reverse=True)
        if not peaks:
            return
        edges.append([i for d, i in peaks if d >= .6*peaks[0][0]])
    # The uncertainty bands can overlap on a two-sample visit. A single
    # edge cannot prove a return, and a third peak makes the pairing ambiguous.
    if len(set(edges[0]) | set(edges[1])) != 2:
        return
    pairs = [(a, b) for a in edges[0] for b in edges[1]
             if 0 < a < b <= a+.85*fps and not any(
                 differences.get(n, threshold) >= threshold for n in range(a+1, b))]
    if len(pairs) == 1:
        return pairs[0]


def bridge_frames(start, stop, fps, *, lower=0, upper):
    """Non-destructive presentation track. Keep length and audio clock unchanged.

    Only adjacent *recorded* frames are sampled. Caller supplies safe handles
    that cannot cross other cuts, a manual takeover, or the end of the clip.
    No extrapolated battle or generated frames.
    """
    if not (0 <= lower < start < stop < upper and 0 < stop-start <= .85*fps):
        return {}
    pad = round(1.25*fps)
    first, last = max(lower, start-pad), min(upper, stop+pad)
    left, right = start-first, last-stop
    if min(left, right) < 2 or left+right < stop-start:
        return {}
    mapping = {}
    # Split the time error between both sides, subject to available handles.
    # Never repeat any source frame more than twice.
    gap = stop-start
    delay = min(left, max(gap-right, gap//2))
    for dst, src, available, extra in ((first, first, left, delay), (start+delay, stop, right, gap-delay)):
        count = available+extra
        for i in range(count):
            mapping[dst+i] = src + round(i*(available-1)/(count-1))
    return mapping

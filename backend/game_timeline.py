"""Map a game's original event clock onto an edit without changing live receipts."""

from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class CutTimeline:
    """Kept ranges are half-open source frames. Sound and picture use the same boundaries."""

    fps: int
    ranges: tuple[tuple[int, int], ...]

    def __post_init__(self):
        if type(self.fps) is not int or self.fps <= 0 or not self.ranges:
            raise ValueError("Missing source frame rate or ranges")
        last = 0
        for a, b in self.ranges:
            if type(a) is not int or type(b) is not int or not last <= a < b:
                raise ValueError("Cuts must be ordered, non-overlapping frame ranges")
            last = b

    @property
    def frames(self):
        return sum(b - a for a, b in self.ranges)

    def locate(self, source_sec):
        """Never slide a line from a deleted event onto an unrelated later picture."""
        if not isfinite(source_sec):
            raise ValueError("Invalid source clock")
        elapsed = 0
        for a, b in self.ranges:
            if a / self.fps <= source_sec < b / self.fps:
                return source_sec + (elapsed - a) / self.fps
            elapsed += b - a
        return None

    def track(self, cues, start_epoch):
        """Return edit candidates, not a claim that a reaction was spoken in real time.

        eventAt is the recorded observation or a verified earlier event. Retrospective
        lines stay at delivery. A held, superseded or unrendered take is never promoted.
        """
        result = []
        for cue in cues:
            spoken = cue.get("started")
            when = spoken if cue.get("scope") == "reflection" else cue.get("eventAt")
            if when is None:
                when = spoken
            at = self.locate(when - start_epoch) if when is not None else None
            if cue.get("status") != "played" or spoken is None:
                reason = "not-played"
            elif at is None:
                reason = "outside-cut"
            else:
                reason = None
            result.append({"step": cue["step"], "anchor": at, "reason": reason, "liveAt": spoken})
        return result

    def program_frames(self, program, start_epoch, measures):
        """Return sparse picture-only edits in cut-frame time. Keep the audio clock.

        measures(key, lo, hi) supplies neighbouring luma differences keyed by
        frame number. Missing evidence and cuts across removed material are
        left alone. No output frame may source a different kept range.
        """
        from game_program import align_cut, bridge_frames

        if program.get("version") != 1 or program.get("clock") != "epoch-seconds":
            raise ValueError("Unsupported camera timeline")
        edits = []
        lower = 0
        for cut in sorted(program["bridges"], key=lambda row: row["start"]):
            offset = 0
            for a, b in self.ranges:
                if (a/self.fps <= cut["enter"][0]-start_epoch
                        < cut["leave"][1]-start_epoch < b/self.fps):
                    break
                offset += b-a
            else:
                continue
            def index(at):
                return round((at-start_epoch)*self.fps)-a+offset
            first = max(offset+1, index(cut["start"])-round(1.6*self.fps))
            end = min(offset+b-a, index(cut["stop"])+round(1.6*self.fps))
            differences = measures(cut["key"], first, end)
            if not differences or any(n not in differences for n in range(first, end)):
                continue
            edges = align_cut(cut, index, differences, self.fps)
            if not edges or not first <= edges[0] < edges[1] < end:
                continue
            start, stop = edges
            # Other strong transitions bound the usable footage on both sides.
            left = max([lower, first-1] + [i for i, d in differences.items() if i < start and d >= 6])
            right = min([end] + [i for i, d in differences.items() if i > stop and d >= 6])
            # A manual return itself can be the far cut. Do not stretch
            # through any *other* intentional or protected boundary.
            for at in program.get("boundaries", ()):
                if at < cut["enter"][0]:
                    left = max(left, index(at))
                elif at > cut["leave"][1]:
                    right = min(right, index(at))
            mapping = bridge_frames(start, stop, self.fps, lower=left, upper=right)
            if mapping:
                edits.append(dict(key=cut["key"], start=start, stop=stop, left=min(mapping),
                                  right=max(mapping)+1, src=list(mapping.values())))
                lower = max(mapping)+1
        return edits

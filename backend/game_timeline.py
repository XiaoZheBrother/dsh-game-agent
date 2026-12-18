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

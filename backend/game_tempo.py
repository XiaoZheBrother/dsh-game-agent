"""Game-relative scheduling and editorial clock. No control, retry or lease timers here."""
from dataclasses import dataclass
from math import isfinite


def hz(runtime):
    v = getattr(runtime, "reference_hz", None)
    return v if type(v) in (int, float) and isfinite(v) and v > 0 else None


def routine(runtime, sample=None):
    """Routine reviews follow world progress; unclocked games use the previous wall clock."""
    rate = hz(runtime)
    if rate is None:
        return runtime.clock() if sample is None else sample.clock
    point = sample if sample is not None else getattr(runtime, "latest", None)
    return point.tick / rate if point is not None else 0.0


def stationary(runtime, sample, track):
    start = getattr(track, "unchanged_tick", None)
    if hz(runtime) and start is not None:
        return (sample.tick - start) / hz(runtime)
    return sample.clock - track.unchanged


@dataclass(frozen=True)
class Playback:
    """One unbroken gameplay window in seconds. Leave setup and the result screen at 1x."""
    start: float
    stop: float
    duration: float
    played_hz: float
    reference_hz: float

    def __post_init__(self):
        if not (all(isfinite(x) for x in (self.start, self.stop, self.duration, self.played_hz,
                                          self.reference_hz)) and 0 <= self.start < self.stop <= self.duration
                and self.played_hz > 0 and self.reference_hz > 0):
            raise ValueError("invalid gameplay window or clock")

    @property
    def speed(self):
        return self.reference_hz / self.played_hz

    def at(self, t):
        """Map a source timestamp; a voice clip's duration and pitch are never transformed."""
        t = min(max(t, 0.0), self.duration)
        return t - max(0., min(t, self.stop) - self.start) * (1. - 1. / self.speed)

    def sections(self):
        return [(a, b, scale) for a, b, scale in ((0., self.start, 1.), (self.start, self.stop, self.speed),
                                                  (self.stop, self.duration, 1.)) if b > a]

    def voices(self, cues):
        """Map start times; do not speed up a syllable or overlap two lines by the same speaker."""
        end = 0.
        for source, length in sorted(cues, key=lambda c: c[0]):
            if length < 0 or not isfinite(source) or not isfinite(length):
                raise ValueError("invalid voice cue")
            start = max(end, self.at(source))
            end = start + length
            yield start, end

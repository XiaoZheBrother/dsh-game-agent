"""Offline-only raster check for a constant-rate recording. No controller imports."""
import json
import subprocess
from fractions import Fraction
from math import isfinite
from pathlib import Path

from game_timeline import CutTimeline


def source_timeline(clock, capture):
    """Source clock with an optional, single removed menu. Never guess speed."""
    fps, count, epoch = clock["fps"], clock["frames"], clock["epoch"]
    if (type(fps) is not int or not 0 < fps <= 240 or type(count) is not int or count <= 0
            or not isfinite(epoch) or abs(epoch - capture["startEpoch"]) > .5 / fps
            or clock.get("factor") != 1 or any(section[2] != 1 for section in clock.get("sections", ()))):
        raise ValueError("Expected matching, unretimed recording and capture clock")
    ranges = [(0, count)]
    if clock.get("skipMenu"):
        start, end = clock["skipMenu"]
        if not 0 <= start <= end or not isfinite(end):
            raise ValueError("Invalid removed range")
        a, b = round(start*fps), round(end*fps)
        if a >= count:
            raise ValueError("Menu beyond video")
        if a < b:
            ranges = ([(0, a)] if a else []) + [(b, b+count-a)]
    return CutTimeline(fps, tuple(ranges))


def video_edits(report, video, clock, capture, *, roi=(0, 0, 192, 144)):
    """Return verified frame indices. roi is a rectangle in the 192x144 proxy."""
    timeline = source_timeline(clock, capture)
    video = Path(video).resolve(strict=True)
    if not video.is_file():
        raise ValueError("Expected a local recording")
    stream = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=r_frame_rate,avg_frame_rate,nb_frames,start_time,width,height",
        "-of", "json", str(video),
    ], timeout=45))["streams"][0]
    fps = timeline.fps
    if (Fraction(stream["r_frame_rate"]) != fps or Fraction(stream["avg_frame_rate"]) != fps
            or int(stream["nb_frames"]) != timeline.frames or abs(float(stream["start_time"])) > .5/fps
            or any(stream[k] != capture[k] for k in ("width", "height"))):
        raise ValueError("Video does not match the original gameplay clock and geometry")
    x, y, w, h = roi
    if not (0 <= x < x+w <= 192 and 0 <= y < y+h <= 144):
        raise ValueError("Invalid playing field")
    filters = f"scale=192:144:flags=area,format=gray,crop={w}:{h}:{x}:{y}"

    def measures(_key, lo, hi):
        first, count = lo-1, hi-lo+1
        if first < 0 or count < 2 or count > 5*fps:
            return {}
        buf = subprocess.check_output([
            "ffmpeg", "-nostdin", "-v", "error", "-threads", "2", "-ss", f"{first/fps:.9f}",
            "-i", str(video), "-map", "0:v:0", "-frames:v", str(count),
            "-vf", filters, "-f", "rawvideo", "-",
        ], timeout=120)
        size = w*h
        if len(buf) != count*size:
            return {}
        return {first+i: sum(abs(a-b) for a, b in zip(buf[(i-1)*size:i*size], buf[i*size:(i+1)*size]))/size
                for i in range(1, count)}

    return dict(fps=fps, frames=timeline.frames, file=video.name,
                edits=timeline.program_frames(report, clock["epoch"], measures))

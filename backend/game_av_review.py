"""Review one recorded game utterance using the watch-along audiovisual reviewer."""
import argparse
import importlib.util
import json
from pathlib import Path


def read(path):
    return path.read_text(encoding="utf-8-sig")


def review(recording, film, index, backend, config, persona, output):
    from imageio_ffmpeg import get_ffmpeg_exe
    from faster_whisper import WhisperModel

    comments = json.loads(read(recording / "records.json"))["comments"]
    if not 0 <= index < len(comments):
        raise ValueError("Unknown recorded utterance")
    source = comments[index]
    events = json.loads(read(recording / "timeline.json"))["events"]
    rows = [row for row in events if row[0] == index]
    if len(rows) != 1 or not film.is_file():
        raise ValueError("Expected one recorded performance and its mixed rehearsal")
    _, at, duration = rows[0]
    event = dict(output_at=at, duration=duration, text=source["text"], captions=[])
    spec = importlib.util.spec_from_file_location("watch_along_review", backend)
    reviewer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reviewer)
    ff = get_ffmpeg_exe()
    with output.with_suffix(".log").open("wb") as log, reviewer.server(config, log) as url:
        decision = reviewer.audition(url, ff, film, event, persona)
    full, wanted = map(reviewer.letters, (event["text"], decision["final"]))
    result = dict(index=index, screen=source.get("screen"), film=str(film),
                  at=at, before=duration, original=event["text"], decision=decision)
    if full == wanted:
        result.update(action="keep", after=duration, selected=event["text"])
    elif wanted and full.startswith(wanted):
        boundary = next(i for i in range(1, len(event["text"])+1)
                        if reviewer.letters(event["text"][:i]) == wanted)
        model = WhisperModel(config["alignment_model"], device="cpu", compute_type="int8")
        end = reviewer.endpoint(event, wanted, recording / f"say{index}.wav", model, ff)
        while boundary < len(event["text"]) and event["text"][boundary] in "」』”’":
            boundary += 1
        verified = end is not None and 0 < end < duration
        result.update(action="stop" if verified else "unresolved",
                      after=end if verified else None, selected=event["text"][:boundary])
    else:
        result.update(action="unresolved", after=None)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("recording", "film", "backend", "config", "persona", "output"):
        p.add_argument("--"+name, type=Path, required=True)
    p.add_argument("--index", type=int, required=True)
    a = p.parse_args()
    review(a.recording, a.film, a.index, a.backend, json.loads(read(a.config)),
           read(a.persona), a.output)

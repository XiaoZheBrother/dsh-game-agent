"""Prepare aligned game commentary, subtitles and edit spans from first-listen receipts."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import wave


def prepare(recording, edit_sheet, reviews, destination, ffmpeg):
    sheet = json.loads(edit_sheet.read_text(encoding="utf-8-sig"))
    if len(reviews) != len(sheet["comments"]):
        raise ValueError("Expected one review per recorded utterance")
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        staging = Path(tmp) / "performance"
        staging.mkdir()
        for i, comment in enumerate(sheet["comments"]):
            original = recording / f"say{i}.wav"
            review = json.loads(reviews[i].read_text(encoding="utf-8-sig"))
            with wave.open(str(original)) as w:
                duration = w.getnframes() / w.getframerate()
            if (review["index"] != i or review["original"] != comment["text"]
                    or abs(review["before"] - duration) > .02):
                raise ValueError(f"Review does not match performance {i}")
            voice = next(entry for entry in review["decision"]["inputs"] if entry.get("kind") == "own_voice")
            heard = subprocess.check_output([ffmpeg, "-v", "error", "-ss", "0", "-i", str(original),
                                             "-t", str(review["before"]), "-vn", "-ac", "1",
                                             "-ar", "16000", "-f", "wav", "-"])
            if hashlib.sha256(heard).hexdigest() != voice["sha256"]:
                raise ValueError(f"Reviewed voice differs from performance {i}")
            target = staging / original.name
            if review["action"] == "keep":
                target.write_bytes(original.read_bytes())
            elif review["action"] == "stop" and 0 < review["after"] < duration:
                end = review["after"]
                if not review["selected"] or not comment["text"].startswith(review["selected"]):
                    raise ValueError(f"Selected words do not match performance {i}")
                subprocess.run([ffmpeg, "-v", "error", "-i", str(original), "-t", str(end),
                                "-af", f"afade=t=out:st={max(0,end-.02)}:d=0.02",
                                "-c:a", "pcm_s16le", str(target)], check=True)
                comment["text"] = review["selected"]
            else:
                raise ValueError(f"Unresolved first listen for performance {i}")
            comment["review"] = str(reviews[i].resolve())
            comment["original_audio_sha256"] = hashlib.sha256(original.read_bytes()).hexdigest()
        (staging / edit_sheet.name).write_text(json.dumps(sheet, ensure_ascii=False, indent=2), "utf8")
        staging.rename(destination)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("recording", "edit-sheet", "destination"):
        p.add_argument("--"+key, type=Path, required=True)
    p.add_argument("--reviews", nargs="+", type=Path, required=True)
    p.add_argument("--ffmpeg", default="ffmpeg")
    a = p.parse_args()
    prepare(a.recording, a.edit_sheet, a.reviews, a.destination, a.ffmpeg)

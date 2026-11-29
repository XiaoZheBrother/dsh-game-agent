"""Review one recorded game utterance using the watch-along audiovisual reviewer."""
import argparse
import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import urllib.request


def read(path):
    return path.read_text(encoding="utf-8-sig")


def first_listen(url, ff, film, event, persona, recording, index):
    """Send the original frames and mix once, with their production provenance."""
    at, duration = event["output_at"], event["duration"]
    start = max(0, at - 1.5)
    parts, evidence = [], []

    def label(value):
        parts.append({"type": "text", "text": value})
        evidence.append({"label": value})

    def attach(t, args, kind):
        data = subprocess.check_output([ff, "-v", "error", "-ss", str(t),
                                       "-i", str(film), *args])
        if not data:
            raise ValueError("Empty review media")
        encoded = base64.b64encode(data).decode()
        if kind == "frame":
            parts.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + encoded}})
        else:
            parts.append({"type": "input_audio", "input_audio": {"format": "wav", "data": encoded}})
        evidence.append({"kind": kind, "source": str(film), "at": t,
                         "sha256": hashlib.sha256(data).hexdigest()})

    for t in (start, at + duration * .33, at + duration * .66, at + duration - .1):
        label(f"录像时间 {t:.2f} 秒。游戏窗口中的名字和对白来自剧情；旁边的形象和下方的解说字幕属于大肥鱼。")
        attach(t, ["-frames:v", "1", "-vf", "scale=768:-2", "-f", "image2pipe", "-c:v", "mjpeg", "-"], "frame")
    label(f"同一录像的混音，{start:.2f} 至 {at+duration:.2f} 秒。游戏原声来自游戏录音；"
          f"从 {at:.2f} 秒起，说给观众听的解说是你（大肥鱼）上次试玩时说的话，用你的合成声线配音。")
    attach(start, ["-t", str(at-start+duration), "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", "-"], "mix")
    label("制作记录 · 上述大肥鱼配音的逐字稿（发言者：你；听众：观众）：\n" + event["text"])
    label("这是游戏录制流程送来的回放。结合实际声音、画面和自己的感受，决定让观众听到什么。"
          "整段保留和在自己选的位置收口都可以。只输出你决定让观众听到的逐字原文，从第一个字写到最后一个字。")
    payload = {"messages": [{"role": "system", "content": persona}, {"role": "user", "content": parts}],
               "temperature": .35, "seed": 17, "max_tokens": 550, "chat_template_kwargs": {"enable_thinking": False}}
    req = urllib.request.Request(url + "/v1/chat/completions", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as response:
        choice = json.load(response)["choices"][0]
    return {"final": choice["message"]["content"], "finish_reason": choice["finish_reason"],
            "inputs": evidence, "game_audio_source": str(recording/"game-music.wav"),
            "commentary_source": str(recording/f"say{index}.wav")}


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
        decision = first_listen(url, ff, film, event, persona, recording, index)
    full, wanted = map(reviewer.letters, (event["text"], decision["final"]))
    result = dict(index=index, screen=source.get("screen"), film=str(film),
                  at=at, before=duration, original=event["text"], decision=decision)
    if decision["finish_reason"] != "stop":
        result.update(action="unresolved", after=None)
    elif full == wanted:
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

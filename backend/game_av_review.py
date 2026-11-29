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


def experience(records, source):
    """Recover only what was known when the confirmed audience utterance was made."""
    pools = [w["new_events"] for w in records.get("windows", [])
             if w.get("name") == source.get("window")]
    if not pools:
        pools = [records.get("provenance", [])]
    matches = [(events, i) for events in pools for i, e in enumerate(events)
               if e.get("type") == "player_speech" and e.get("text") == source["text"]
               and e.get("channel", "audience") == "audience"]
    if len(matches) != 1:
        raise ValueError("Missing or ambiguous original audience speech receipt")
    events, i = matches[0]
    past = events[:i]
    frame = next(e for e in reversed(past) if e["type"] == "game_screen")
    return {"scene": frame["data"], "scene_event": frame["id"],
            "viewpoint": next((e["viewpoint"] for e in reversed(past)
                               if e.get("viewpoint")), None),
            "my_recent_actions": [e for e in past if e["type"] == "action"][-2:],
            "my_recent_expectation": next((e for e in reversed(past)
                                            if e["type"] == "role_expectation"), None),
            "my_delivered_line": events[i]}


def first_listen(url, ff, film, event, persona, recording, index):
    """Send the original frames and mix once, with their production provenance."""
    at, duration = event["output_at"], event["duration"]
    start = max(0, at - 1.5)
    parts, evidence = [], []

    def label(value):
        parts.append({"type": "text", "text": value})
        evidence.append({"label": value})

    def attach(t, args, kind, path=film):
        data = subprocess.check_output([ff, "-v", "error", "-ss", str(t),
                                       "-i", str(path), *args])
        if not data:
            raise ValueError("Empty review media")
        encoded = base64.b64encode(data).decode()
        if kind == "frame":
            parts.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + encoded}})
        else:
            parts.append({"type": "input_audio", "input_audio": {"format": "wav", "data": encoded}})
        evidence.append({"kind": kind, "source": str(path), "source_offset": t,
                         "sha256": hashlib.sha256(data).hexdigest()})

    for t in (start, at + duration * .33, at + duration * .66, at + duration - .1):
        label(f"录像时间 {t:.2f} 秒。游戏窗口中的名字和对白来自剧情；旁边的形象和下方的解说字幕属于大肥鱼。")
        attach(t, ["-frames:v", "1", "-vf", "scale=768:-2", "-f", "image2pipe", "-c:v", "mjpeg", "-"], "frame")
    label(f"同一录像的混音，{start:.2f} 至 {at+duration:.2f} 秒。游戏原声来自游戏录音；"
          f"从 {at:.2f} 秒起，说给观众听的解说是你（大肥鱼）上次试玩时说的话，用你的合成声线配音。")
    attach(start, ["-t", str(at-start+duration), "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", "-"], "mix")
    audio = ["-vn", "-ac", "1", "-ar", "16000", "-f", "wav", "-"]
    label("分轨 A：同一时段游戏引擎录下的原声。")
    attach(start, ["-t", str(at-start+duration), *audio], "game_audio", recording/"game-music.wav")
    label("分轨 B：大肥鱼刚才说给观众听的本人解说。")
    attach(0, ["-t", str(duration), *audio], "own_voice", recording/f"say{index}.wav")
    episode = json.dumps(event["experience"], ensure_ascii=False)
    instruction = (persona + "\n你正在回听自己的游戏录像。本轮所有输入来自录像工具，现场没有搭档发言。"
                   "游戏经历及你自己的发言回执在此：" + episode +
                   "\n看画面并听完整混音和分轨后，自己决定整段保留（keep）还是在某处收口（stop）。"
                   "请用 JSON 返回 decision、endpoint、reason。收口时 endpoint 为原话中唯一对应的连续尾词；"
                   "保留时 endpoint 为空。reason 写下你的真实取舍。")
    payload = {"messages": [{"role": "system", "content": instruction}, {"role":"user","content":parts}],
               "response_format":{"type":"json_object"}, "temperature": .35, "seed": 17,
               "max_tokens": 550, "chat_template_kwargs": {"enable_thinking": False}}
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

    records = json.loads(read(recording / "records.json"))
    comments = records["comments"]
    if not 0 <= index < len(comments):
        raise ValueError("Unknown recorded utterance")
    source = comments[index]
    events = json.loads(read(recording / "timeline.json"))["events"]
    rows = [row for row in events if row[0] == index]
    if len(rows) != 1 or not film.is_file():
        raise ValueError("Expected one recorded performance and its mixed rehearsal")
    _, at, duration = rows[0]
    event = dict(output_at=at, duration=duration, text=source["text"], captions=[],
                 experience=experience(records, source))
    spec = importlib.util.spec_from_file_location("watch_along_review", backend)
    reviewer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reviewer)
    ff = get_ffmpeg_exe()
    with output.with_suffix(".log").open("wb") as log, reviewer.server(config, log) as url:
        decision = first_listen(url, ff, film, event, persona, recording, index)
    full = reviewer.letters(event["text"])
    wanted = ""
    try:
        parsed = json.loads(decision["final"].strip().removeprefix("```json").removesuffix("```").strip())
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        if parsed.get("decision") == "keep" and not parsed.get("endpoint"):
            wanted = full
        elif parsed.get("decision") == "stop" and isinstance(parsed.get("endpoint"), str):
            anchor = reviewer.letters(parsed["endpoint"])
            if anchor and full.count(anchor) == 1:
                wanted = full[:full.index(anchor) + len(anchor)]
    result = dict(index=index, screen=source.get("screen"), film=str(film),
                  at=at, before=duration, original=event["text"], decision=decision,
                  experience=event["experience"])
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

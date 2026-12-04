"""Review one recorded game utterance using the watch-along audiovisual reviewer."""
import argparse
import base64
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import subprocess
import urllib.request

from game_observation import review_sources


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
    return {"source_events": review_sources(events, i), "scene": frame["data"], "scene_event": frame["id"],
            "viewpoint": next((e["viewpoint"] for e in reversed(past)
                               if e.get("viewpoint")), None),
            "last_in_game_player_line": next((e for e in reversed(past)
                                              if (e["type"] == "game_screen"
                                                  and e["data"].get("speaker_role") == "player"
                                                  and e["data"].get("line"))
                                              or (e["type"] == "action" and e.get("kind") == "dialogue"
                                                  and e.get("line"))), None),
            "my_recent_actions": [e for e in past if e["type"] == "action"][-2:],
            "my_recent_expectation": next((e for e in reversed(past)
                                            if e["type"] == "role_expectation"), None),
            "my_delivered_line": events[i]}


def first_listen(url, ff, film, event, persona, recording, index, actor=None):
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
          f"从 {at:.2f} 秒起，说给观众听的解说来自大肥鱼本次试玩的发言录音。")
    attach(start, ["-t", str(at-start+duration), "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", "-"], "mix")
    audio = ["-vn", "-ac", "1", "-ar", "16000", "-f", "wav", "-"]
    label("分轨 A：同一时段游戏引擎录下的原声。")
    attach(start, ["-t", str(at-start+duration), *audio], "game_audio", recording/"game-music.wav")
    label("分轨 B：大肥鱼刚才说给观众听的本人解说。")
    attach(0, ["-t", str(duration), *audio], "own_voice", recording/f"say{index}.wav")
    episode = json.dumps(event["experience"], ensure_ascii=False)
    instruction = (persona + "\n你正在回听自己的游戏录像。本轮附件来自录像工具，观众来信以带来源的消息回执为准。"
                   "游戏经历及你自己的发言回执在此：" + episode +
                   "\n看画面并听完整混音和分轨后，自己决定整段保留（keep）还是在某处收口（stop）。"
                   "请用 JSON 返回 decision、endpoint、reason。收口时 endpoint 为原话中唯一对应的连续尾词；"
                   "保留时 endpoint 为空。reason 写下你的真实取舍。")
    def perceive(instruction, attachments, structured=False):
        payload = {"messages": [{"role": "system", "content": instruction},
                                {"role": "user", "content": attachments}],
                   **({"response_format": {"type": "json_object"}} if structured else {}),
                   "temperature": .35, "seed": 17, "max_tokens": 1100,
                   "chat_template_kwargs": {"enable_thinking": False}}
        req = urllib.request.Request(url + "/v1/chat/completions", data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=180) as response:
            choice = json.load(response)["choices"][0]
        return choice

    if actor:
        observations = {}
        requests = {
            "frame": "只看这些画面，记录画面发生了什么变化。",
            "game_audio": "听这段游戏原声，简述实际听到的声音，分辨不清可以说明。",
            "own_voice": "听这段大肥鱼解说独轨，简述可辨的语速、重音、停顿。",
            "mix": "听这段成片混音，描述解说和背景音是否听得清、有无相互遮盖。",
        }
        for kind, request in requests.items():
            selected = [item for item, provenance in zip(parts, evidence)
                        if provenance.get("kind") == kind]
            choice = perceive(request + "无需转写台词或评价取舍。", selected)
            note = choice["message"]["content"].strip()
            if choice["finish_reason"] != "stop" or not note or note in {"空", "无"}:
                raise ValueError(f"Incomplete audiovisual observation for {kind}")
            observations[kind] = note
        observation = json.dumps(observations, ensure_ascii=False)
    else:
        choice = perceive(instruction, parts, structured=True)
        observation = choice["message"]["content"]
    final = observation
    if actor:
        if not observation.strip() or observation.strip() in {"空", "无"}:
            raise ValueError("No usable audiovisual observation")
        packet = {"gameplay_at_speech": event["experience"],
                  "recorded_voice_seconds": event["duration"],
                  "perception_model_report_unverified": observation}
        prompt = (persona + "\n你在回听自己刚玩过的这一段。下面是试玩回执和视听工具的观察。"
                  "这次由你自己决定整段保留还是在哪儿收口。返回 JSON，decision 为 keep 或 stop，"
                  "endpoint 为收口处唯一的连续原字，整段保留时留空，reason 为你的理由。\n"
                  + json.dumps(packet, ensure_ascii=False))
        final = actor(prompt)
    return {"final": final, "finish_reason": choice["finish_reason"],
            "observation": observation if actor else None,
            "inputs": evidence, "game_audio_source": str(recording/"game-music.wav"),
            "commentary_source": str(recording/f"say{index}.wav")}


def review(recording, film, index, backend, config, persona, output, actor=None):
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
        decision = first_listen(url, ff, film, event, persona, recording, index, actor)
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
    p.add_argument("--actor", help="Gameplay decision function, as module:callable")
    a = p.parse_args()
    actor = None
    if a.actor:
        module, name = a.actor.split(":", 1)
        actor = getattr(importlib.import_module(module), name)
    review(a.recording, a.film, a.index, a.backend, json.loads(read(a.config)),
           read(a.persona), a.output, actor)

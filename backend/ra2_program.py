"""Read-only RA2 adapter for the director's recording sidecar."""
import argparse
import json
from pathlib import Path

import game_program
import ra2_framing
from game_framing import manual_pan
from game_session_log import read_samples, read_stream


def camera_sends(dispatch, native):
    """A send alone is insufficient evidence for hiding an operational detour."""
    queued, prerequisites, accepted, centers = {}, set(), {}, {}
    for item in dispatch:
        key = item["key"]
        if item["status"] == "queued":
            queued[key] = item
            req = item["request"]
            parent = req.get("after")
            if (parent in queued and req["method"] in ra2_framing.LOCATED_WRITES
                    and not req.get("when") and not manual_pan(req)
                    and key.rpartition(".")[0] == parent.rpartition(".")[0]):
                prerequisites.add(parent)
        if item["status"] == "closed" and key in queued:
            result = item["receipt"]
            # A native locate can succeed independently of the action it precedes.
            for part in (result, result.get("focus")):
                if not isinstance(part, dict) or part.get("status") not in {"submitted", "confirmed"}:
                    continue
                for ack in part.get("settled") or ():
                    if (ack.get("state") in {"submitted", "confirmed"}
                            and ack.get("action") == "camera" and ack.get("id")):
                        accepted[ack["id"]] = key
                        vp = part.get("viewport")
                        if vp:
                            centers[ack["id"]] = (vp["x"] + vp["width"]/2, vp["y"] + vp["height"]/2)

    for send in native:
        params = send.get("params") or {}
        if send.get("phase") != "send" or params.get("action") != "camera":
            continue
        key = accepted.get(params.get("commandId"), "")
        purpose = "unknown"
        if key:
            job = queued[key]
            req = job["request"]
            if key.startswith("view/"):
                purpose = "automatic" if key.startswith("view/auto/") else "follow"
            elif job.get("respondTo") is not None:
                purpose = "manual"
            elif (req.get("locate") or req.get("locateNew")
                  or req["method"] in ("place-building", "set-primary")
                  or (req["method"] == "look" and key in prerequisites
                      and req.get("params", {}).get("settle") is True)):
                purpose = "locator"
            elif manual_pan(req):
                purpose = "manual"
        yield dict(key=key, purpose=purpose, at=send["at"], session=params["sessionId"],
                   confirmedCenter=centers.get(params.get("commandId")),
                   frame=params["observedFrame"])


def review(root):
    intents = {(v.get("run"), v["session"], v["step"]): v["subjects"]
               for v in read_stream(root, "解说轨迹") if v.get("stage") == "intent" and v.get("subjects")}
    cues = [dict(d, actionSubjects=intents.get((d.get("run"), d["session"], d["step"]), []))
            for d in read_stream(root, "播报回执")]
    return game_program.plan(
        read_samples(root / "observations.jsonl.gz"),
        camera_sends(read_stream(root, "dispatch"), read_stream(root, "native")),
        cues, ra2_framing,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Review camera cuts without opening the game.")
    parser.add_argument("recording", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--video", type=Path, help="Game-only, source-rate CFR recording")
    parser.add_argument("--clock", type=Path, help="Matching replay clock JSON")
    args = parser.parse_args()
    if bool(args.video) != bool(args.clock):
        parser.error("--video and --clock must be supplied together")
    if args.output.exists():
        parser.error("Choose an unused output path")
    program = review(args.recording)
    if args.video:
        from game_program_video import video_edits
        meta = json.loads(args.clock.read_text("utf-8-sig"))
        capture = json.loads((args.recording / "录制时钟.json").read_text("utf-8-sig"))
        # Exclude the sidebar, top margin and lower controls of the RA2 view.
        program["video"] = video_edits(program, args.video, meta, capture, roi=(0, 10, 153, 128))
    with args.output.open("x", encoding="utf8") as f:
        json.dump(program, f, ensure_ascii=False, indent=2, allow_nan=False)

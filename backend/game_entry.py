"""Identify one game build and apply scoped game defaults. No provider settings are changed."""

import hashlib
import json
import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent
ENGINE = "realtime-v2"
CORE = (
    "game_framing",
    "ra2_framing",
    "game_campaign",
    "game_campaign_evidence",
    "game_campaign_review",
    "game_survey",
    "game_mandate",
    "game_world",
    "ra2_campaign_memory",
    "ra2_campaign_receipts",
    "game_cooperation",
    "game_conditions",
    "game_contingency",
    "game_task_rules",
    "game_shadow",
    "game_response_review",
    "game_control",
    "ra2_selection",
    "game_dispatch",
    "game_realtime",
    "game_loop",
    "ra2_realtime",
    "ra2_campaign",
    "game_crew",
    "game_attention",
    "game_local_advice",
    "game_local_ballot",
    "game_ballot_replay",
    "game_operations",
    "game_principles",
    "game_study",
    "game_supply",
    "ra2_operations",
    "game_proposal",
    "game_local_memory",
    "game_experience",
    "viewer_learning",
    "game_delegation",
    "game_formation",
    "ra2_delegation",
    "ra2_mission",
    "ra2_attention",
    "game_admission",
    "ra2_crew",
    "ra2_building",
    "game_director",
    "game_adapter",
    "ra2_live",
    "game_progress",
    "ra2_travel",
    "game_match_actor",
    "game_turn",
    "game_advisor",
)


def identity(folder=BACKEND):
    folder = Path(folder).resolve()
    digest = hashlib.sha256()
    paths = sorted(p for p in folder.glob("*.py") if not p.name.startswith("test_"))
    adapter = folder.parent / "adapters" / "ra2"
    paths.append(adapter / "control-worker.mjs")
    paths.extend(sorted(adapter.glob("player-*.mjs")))
    for path in paths:
        digest.update(path.name.encode() + b"\0" + path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return {"engine": ENGINE, "backend": str(folder), "digest": digest.hexdigest()}


LOADED_DIGEST = identity()["digest"]


def verify(expected=None):
    for name in CORE:
        module = sys.modules.get(name)
        if module is not None and Path(module.__file__).resolve().parent != BACKEND:
            raise RuntimeError("Mixed game backends: " + name)
    result = identity()
    if result["digest"] != LOADED_DIGEST:
        raise RuntimeError("Game code changed in a running process. Restart the game controller.")
    if expected and expected != result["digest"]:
        raise RuntimeError("Game backend changed. Check installed plugin before starting.")
    return result


def profile_data(home):
    if not home:
        return
    profile = Path(home) / "dsh-game-agent" / "realtime.json"
    if not profile.is_file():
        return
    data = json.loads(profile.read_text("utf-8-sig"))
    if not isinstance(data, dict) or data.get("engine") != ENGINE:
        raise ValueError("Unrecognized game-only runtime configuration")
    if not isinstance(data.get("digest"), str) or not data["digest"]:
        raise ValueError("Missing game engine digest")
    return data


def defaults(args):
    home = (
        getattr(args, "viewer_home", None)
        or os.environ.get("DSH_HOME")
        or os.environ.get("DAFEIYU_PREFILL_HOME")
    )
    data = profile_data(home)
    if not data:
        return
    args.expected_digest = data["digest"]
    args.request_pacing = data.get("requestPacing", {})
    if args.request_pacing is not None:
        from game_admission import parse_pacing

        parse_pacing(args.request_pacing)
    # Explicit role selection and existing match bindings always win over defaults.
    saved = args.output / "game-roles.json"
    explicit = any(
        getattr(args, k, None)
        for k in ("model", "strategy_model", "crew", "base_model", "intel_model", "commentary_model")
    )
    if not explicit:
        if saved.is_file():
            route = json.loads(saved.read_text("utf-8-sig"))
            roles = route.get("crew") or {}
            args.model = route.get("player")
            args.strategy_model = route.get("planner")
            args.crew = bool(roles)
            args.base_model = roles.get("base")
            args.intel_model = roles.get("intel")
            args.commentary_model = roles.get("speaker")
        else:
            models = data.get("models") or {}
            if models:
                if set(models) != {"front", "strategy", "intel", "speaker", "base"} or not all(
                    isinstance(v, str) and v.strip() for v in models.values()
                ):
                    raise ValueError("Incomplete game-only model routing")
                args.crew = True
                args.model = models["front"]
                args.strategy_model = models["strategy"]
                args.base_model = models["base"]
                args.intel_model = models["intel"]
                args.commentary_model = models["speaker"]
    if (
        getattr(args, "experience", None) is None
        and data.get("experience")
        and not (args.output / "战役经验.sqlite3").exists()
    ):
        args.experience = Path(data["experience"])
    # A paused session or a restart must not silently gain permission to browse.
    if not getattr(args, "ocr", False) and data.get("ocr") is True:
        args.ocr = True


def bind_mode(root, mode, session=None, *, channel=None):
    from game_realtime import atomic

    path = root / "match-mode.json"
    if path.exists():
        old = json.loads(path.read_text("utf8"))
        if (
            old["mode"] != mode
            or (session and old.get("session") not in (None, session))
            or (channel and old.get("channel") not in (None, channel))
        ):
            raise RuntimeError("Match mode or session or channel changed")
        if (old.get("session") or not session) and (old.get("channel") or not channel):
            return
        session = session or old.get("session")
        channel = channel or old.get("channel")
    elif mode != "campaign" and (root / "model-binding.json").exists():
        raise RuntimeError("Cannot resume an unmarked campaign as skirmish")
    legacy = root / "本地机制回执.json"
    if channel and legacy.exists():
        receipt = json.loads(legacy.read_text("utf8"))
        if receipt.get("channel") not in (None, channel) or receipt.get("mode", mode) != mode:
            raise RuntimeError("Match metadata belongs to another game channel or mode")
    atomic(path, {"mode": mode, "session": session, "channel": channel})


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, help="Require the configured game build under this DSH home")
    home = parser.parse_args().home
    profile = profile_data(home)
    if home and not profile:
        parser.error("No game controller pinned under this home")
    print(json.dumps(verify(profile["digest"] if profile else None), ensure_ascii=False))

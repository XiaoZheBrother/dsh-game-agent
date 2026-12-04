"""Source-labelled game observations and actor-selected tool receipts."""
from copy import deepcopy


def review_sources(events, delivered_index):
    sources = []
    for item in events[:delivered_index + 1]:
        kind = item.get("type")
        data = item.get("data") or {}
        if kind == "game_screen" and data.get("line"):
            origin, speaker, heard, text = (
                data.get("line_channel", "game_screen"), data.get("speaker"),
                data.get("addressees", []), data["line"])
        elif kind == "player_speech" and item.get("channel") == "audience":
            origin, speaker, heard, text = "own_commentary", "大肥鱼", ["观众"], item["text"]
        elif kind in {"audience_message", "viewer_message", "danmaku"}:
            origin, speaker, heard, text = "audience_message", item.get("sender"), ["大肥鱼"], item.get("text")
        else:
            continue
        sources.append(dict(origin=origin, speaker=speaker, recipients=heard, text=text,
                            event_id=item.get("id"), time=item.get("at", item.get("time"))))
    return sources


def recall_audit(decisions, *, automatic_recommendations, read_actions):
    """Project an ordered decision log; preserve missing receipts and explicit empty results."""
    rows = []
    for index, decision in enumerate(decisions):
        action = decision["action"]
        row = {"index": index, "action": action, "reason": decision.get("reason"),
               "target": decision.get("target"), "say": decision.get("say")}
        if action in read_actions:
            receipt = decision.get("observation")
            row.update(query=decision.get("query"), receipt=deepcopy(receipt),
                       returned=deepcopy(receipt.get("results")) if isinstance(receipt, dict) else None)
        if "receipt" in decision:
            row["action_receipt"] = deepcopy(decision["receipt"])
        rows.append(row)
    return {"automatic_recommendations": automatic_recommendations, "decisions": rows,
            "requested_reads": [r for r in rows if r["action"] in read_actions]}

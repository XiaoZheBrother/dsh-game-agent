"""Lossless, step-local live reports. Never chain deltas across unreliable deliveries."""
import json

# Only these snapshots have replace-by-key semantics. Events and receipts remain whole.
GROUPS = ("team", "operations", "progress", "localControl", "mission")
VOLATILE = (*GROUPS, "outstanding", "waitingForObservation", "outcomes", "localAttention")
NOTE = ("只对照本步开头，勿叠加前次补充。same未列字段沿用开头，clear清空；"
        "行表Delta中put按ID替换整行，out仅表示不在该表，不代表死亡。")
PROTOCOL = ("同一步补充按本步第一份观察独立更新，事件和回执保留。relative.same列出的对象只发变化字段，"
            "relative.clear列出已消失字段。表名Delta中的put按ID替换、out移出该表，不推断原因。")


def _size(obj):
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def _rows(table):
    if not isinstance(table, list):
        return None
    found = {}
    for row in table:
        if not isinstance(row, (tuple, list)) or not row or type(row[0]) not in (str, int):
            return None
        key = str(row[0])
        if key in found:
            return None
        found[key] = row
    return found


def update(anchor, packet, tables=()):
    """Full first message per turn, optional keyed snapshots on subsequent same-step interrupts."""
    if (not anchor or "step" not in packet or anchor.get("step") != packet["step"]
            or anchor.get("role") != packet.get("role") or "relative" in packet):
        return packet
    first, current = anchor.get("now"), packet.get("now")
    if not isinstance(first, dict) or not isinstance(current, dict) or "frame" not in current:
        return packet
    base = first.get("frame")
    if type(base) is not int or type(current["frame"]) is not int or current["frame"] < base:
        return packet
    out = dict(packet)
    same = []
    clear = [k for k in VOLATILE if k in anchor and k not in packet]
    for k in ("replyFormat", "wokeFor", "outstanding", "waitingForObservation"):
        if k in packet and anchor.get(k) == packet[k]:
            out.pop(k)
            same.append(k)
    for group in ("now", *GROUPS):
        start, live = anchor.get(group), packet.get(group)
        if not isinstance(live, dict) or not isinstance(start, dict):
            continue
        partial = {k: v for k, v in live.items() if k not in start or start[k] != v or k == "frame"}
        absent = [group + "." + k for k in start if k not in live]
        if group == "now":
            for key in tables:
                suffix = key + "Delta"
                if key not in partial or suffix in live or suffix in start:
                    continue
                before, now = _rows(start.get(key)), _rows(live[key])
                if before is None or now is None:
                    continue
                delta = {"put": [v for k, v in now.items() if v != before.get(k)],
                         "out": [r[0] for k, r in before.items() if k not in now]}
                if _size(delta) + 5 < _size(live[key]):
                    partial.pop(key)
                    partial[suffix] = delta
        if _size(partial) + _size(absent) + len(group) < _size(live):
            same.append(group)
            clear.extend(absent)
            out[group] = partial
    out["relative"] = dict(frame=base, same=same, clear=clear, note=NOTE)
    return out if _size(out) < _size(packet) else packet

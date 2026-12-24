"""A bounded view of the existing game notebook. Never reads the disk in a model turn."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path


def _text(x):
    return " ".join(x.split()) if isinstance(x, str) else ""


def _terms(text):
    """No coordinates, object IDs or labels from the menu can be a retrieval key."""
    result = set()
    for word in re.findall(r"[\u3400-\u9fff]+|[a-z][a-z0-9_-]*", unicodedata.normalize("NFKC", text).casefold()):
        if word.isascii():
            if len(word) > 1:
                result.add(word)
        else:
            result.update(word[i : i + n] for n in (2, 3, 4) for i in range(len(word) - n + 1))
    return result


def _review_id(game, session):
    return "match-note-" + hashlib.sha256(json.dumps([game, session]).encode()).hexdigest()[:32]


def _case_id(game, session, ref):
    return "response-note-" + hashlib.sha256(json.dumps([game, session, ref]).encode()).hexdigest()[:32]


def remember_cases(database, game, mode, event_id, row, evidence):
    """Only the player's own optional hypotheses about cases shown in this completed match."""
    if (not event_id or not game or not _native(row) or evidence.get("session") != row["session"]
            or not Path(database).is_file()):
        return []
    from game_experience import GameExperience
    choices = row["reflection"].get("lessons")
    if not isinstance(choices, list):
        return []
    shown = {c["case"]: c for c in evidence["shown"]}
    if len(shown) != len(evidence["shown"]):
        return []
    saved = []
    for item in choices:
        if not isinstance(item, dict) or not all(_text(item.get(k)) for k in ("case", "when", "claim", "expect")):
            continue
        ref = item["case"]
        case = shown.pop(ref, None)
        if not case:
            continue
        key = _case_id(game, row["session"], ref)
        source = "game-event:" + str(event_id)
        note = {k: item[k] for k in ("when", "claim", "expect")}
        from game_task_rules import probe_of
        if fingerprint := probe_of(item.get("probe")):
            note["probe"] = fingerprint
        note.update(tags=[mode, "应变", case["kind"]],
                    origin=dict(type="response-review", mode=mode, session=row["session"],
                                event=event_id, case=case, native=row["native"]))
        added = GameExperience(database).record(game, key, source, "candidate", note, only_new=True)
        saved.append(dict(id=key, source=source, case=ref, added=added, verdict="candidate"))
    return saved


def _native(row):
    session, result = row.get("session"), row.get("native")
    review = row.get("reflection")
    return (
        type(session) is str
        and bool(session)
        and isinstance(result, dict)
        and result.get("sessionId") == session
        and result.get("source") == "native-game-loop"
        and bool(_text(result.get("outcome")))
        and isinstance(review, dict)
        and bool(_text(review.get("review")))
    )


def remember(database, game, mode, event_id, row):
    """Link the actor's own words to their existing receipt. One candidate per match, never a win rule."""
    if not event_id or not game or not _native(row):
        return None
    from game_experience import GameExperience

    db = Path(database)
    if not db.is_file():
        return None
    key = _review_id(game, row["session"])
    source = "game-event:" + str(event_id)
    note = {
        "claim": row["reflection"]["review"],
        "tags": [mode, "复盘", row["native"]["outcome"]],
        "origin": {
            "type": "game-reflection",
            "session": row["session"],
            "event": event_id,
            "mode": mode,
            "native": row["native"],
            **({"campaignScope":row["campaignScope"]} if row.get("campaignScope") else {}),
        },
    }
    applied = GameExperience(db).record(game, key, source, "candidate", note, only_new=True)
    return {"id": key, "source": source, "added": applied, "verdict": "candidate"}


@dataclass(frozen=True)
class Card:
    key: str
    source: str
    kind: str
    phrase: str
    cues: frozenset
    verified: bool
    trigger: str
    probe: str | None = None


def _clean(value):
    return re.sub(r"[\(（]?\s*-?\d+\s*[,，]\s*-?\d+\s*[\)）]?|[A-Za-z_-]*[0-9]{3,}[A-Za-z0-9_-]*", "…", _text(value))


def _card(key, source, kind, text, condition="", *, verified=False, direct=False, probe=None):
    if not _text(text) or not key or not source:
        return None
    # Only a complete machine event name can match live control. Free text
    # (even on a verified card) and viewer statements stay on the read side.
    trigger = condition if direct and verified and re.fullmatch(r"[a-z][a-z_-]{1,47}", condition) else ""
    condition, claim = _clean(condition), _clean(text)
    phrase = (f"条件《{condition}》" if condition else "") + claim
    cues = _terms(condition or claim)
    if not cues or len(phrase) > 200:
        return None
    return Card(key, source, kind, phrase, frozenset(cues), verified, trigger, probe)


def _tested(card, parent, parent_state, prior):
    tested = card.get("tested")
    if not isinstance(tested, dict) or not parent or tested.get("previous") != parent:
        return False
    steps = tested.get("steps")
    if not isinstance(steps, list) or not steps or any(type(x) is not int or x < 0 for x in steps):
        return False
    try:
        before = json.loads(prior)
    except (TypeError, ValueError):
        return False
    return (
        parent_state in ("candidate", "revise", "keep", "inconclusive")
        and isinstance(before, dict)
        and not before.get("retired")
        and not before.get("supersededBy")
        and all(before.get(k) == card.get(k) for k in ("claim", "when", "expect", "tags", "origin", "probe"))
    )


def _bound(record, campaign_scope, campaign_sessions):
    """A re-indexed session must still match that specific recording's original scope."""
    if not record.get("campaignScope"):
        return True
    sid = record.get("session")
    if not campaign_scope or not sid or sid not in campaign_sessions:
        return False
    source = campaign_sessions[sid] if isinstance(campaign_sessions, dict) else campaign_scope
    return record["campaignScope"] == source


def _shared(path, game, seen, viewers, session=None, campaign_scope=None, campaign_sessions=()):
    """Filter latest version first. A retired, revised or invalid row shadows all ancestors."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.35)) as db:
        # A retired note older than the working set still shadows the legacy event.
        seen.update(
            r[0]
            for r in db.execute(
                "SELECT DISTINCT lesson FROM game_experience_versions WHERE game=? AND lesson LIKE 'match-note-%'",
                (game,),
            )
        )
        rows = db.execute(
            """
            SELECT v.lesson,v.source,v.verdict,v.data,p.source,p.verdict,p.data FROM game_experience_versions v
            JOIN (SELECT max(rowid) AS n FROM game_experience_versions
                  WHERE game=? AND lesson NOT LIKE 'strategic-prior-%' GROUP BY lesson) l
            ON v.rowid=l.n LEFT JOIN game_experience_versions p ON p.rowid=(
              SELECT max(o.rowid) FROM game_experience_versions o WHERE o.game=v.game AND o.lesson=v.lesson
                AND o.rowid < v.rowid)
            ORDER BY v.rowid DESC LIMIT 512""",
            (game,),
        ).fetchall()
    for key, source, verdict, raw, previous, state, prior in rows:
        if not isinstance(key, str):
            continue
        seen.add(key)
        if key.startswith("viewer-"):
            # Only the existing origin/account/evidence validator can admit a comment.
            value = viewers.get(key)
            if value and value["source"] == source and value["verdict"] == verdict == "keep":
                c = value["card"]
                if _text(c.get("when")):
                    yield _card(key, source, "观众已验证情境", c.get("claim"), c["when"], verified=True)
            continue
        try:
            c = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(c, dict) or c.get("retired") or c.get("supersededBy"):
            continue
        origin = c.get("origin") or {}
        if not isinstance(origin, dict) or origin.get("type") == "viewer-comment":
            continue
        if not _bound(origin, campaign_scope, campaign_sessions):
            continue
        if key.startswith("response-note-") or origin.get("type") == "response-review":
            match = origin.get("session")
            case = origin.get("case")
            if (not match or match == session or not isinstance(case, dict)
                    or origin.get("type") != "response-review" or not isinstance(case.get("case"), str)
                    or key != _case_id(game, match, case["case"])):
                continue
            if ((verdict == "candidate" and origin.get("event") and source == "game-event:" + str(origin["event"]))
                    or verdict in ("inconclusive", "revise") and source.startswith("response-review:")):
                yield _card(key, source, "本人应变假设，待验证", c.get("claim"), c.get("when"), probe=c.get("probe"))
            elif verdict == "keep" and _tested(c, previous, state, prior):
                yield _card(key, source, "本人应变复核", c.get("claim"), c.get("when"), verified=True, probe=c.get("probe"))
            continue
        if verdict == "keep" and _text(c.get("when")) and _tested(c, previous, state, prior):
            note = key.startswith("match-note-") or origin.get("type") == "game-reflection"
            yield _card(key, source, "已复核", c.get("claim"), c["when"], verified=True, direct=not note)
        elif (
            key.startswith("match-note-")
            and verdict == "candidate"
            and origin.get("type") == "game-reflection"
            and origin.get("session")
            and key == _review_id(game, origin["session"])
        ):
            yield _card(key, source, "本人旧局复盘，未验证", c.get("claim"))


def _previous(store, game, session, seen, before, campaign_scope=None, campaign_sessions=()):
    # The adapter supplies a game-specific ledger. Never scan arbitrary agent or chat memories.
    with store.connect() as db:
        rows = db.execute(
            "SELECT id,data FROM events WHERE kind IN ('campaign-reflection','skirmish-reflection') "
            "AND created < ? ORDER BY created DESC LIMIT 48",
            (before,),
        ).fetchall()
    for event_id, raw in rows:
        try:
            r = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(r, dict) or not _native(r) or r["session"] == session:
            continue
        if not _bound(r, campaign_scope, campaign_sessions):
            continue
        key = _review_id(game, r["session"])
        if key not in seen:
            seen.add(key)
            yield _card(key, "game-event:" + event_id, "本人旧局复盘，未验证", r["reflection"]["review"])


def _supported(store):
    for item in store.learning.all():
        if (
            item.get("supported", 0) <= 0
            or item.get("contradicted")
            or item.get("supersededBy")
            or item.get("retired")
            or item.get("reviewStatus")
            or not _text(item.get("when"))
            or not item.get("evidence")
        ):
            continue
        yield _card(
            item["id"],
            "lesson:" + item["id"],
            "有回执支持",
            item.get("text"),
            item["when"],
            verified=True,
            direct=True,
        )


class LocalBook:
    def __init__(self, cards=(), warnings=()):
        self.cards = tuple(c for c in cards if c)
        self.warnings = list(warnings)

    @classmethod
    def capture(cls, game, session, *, database=None, viewers=(), store=None, before=None,
                campaign_scope=None, campaign_sessions=()):
        """A replay cutoff excludes undated book versions, not just future match rows."""
        cards, warnings, seen = [], [], {_review_id(game, session)}

        def collect(name, records):
            try:
                cards.extend(c for c in records if c and c.key != _review_id(game, session))
            except (OSError, sqlite3.Error, TypeError, ValueError, KeyError, AttributeError) as exc:
                warnings.append(name + ":" + type(exc).__name__)

        if before is None and database and Path(database).is_file():
            collect("book", _shared(Path(database), game, seen, {x["id"]: x for x in viewers},
                                    session, campaign_scope, campaign_sessions))
        if store:
            if before is None:
                collect("lessons", _supported(store))
            if not any(w.startswith("book:") for w in warnings):
                collect("events", _previous(store, game, session, seen, float("inf") if before is None else before,
                                           campaign_scope, campaign_sessions))
        return cls(cards, warnings)

    def summary(self):
        return {
            "kinds": dict(Counter(c.kind for c in self.cards)),
            "warnings": self.warnings,
            "entries": [{"id": c.key, "source": c.source, "verified": c.verified} for c in self.cards],
        }

    def recall(self, packet, *, control):
        """Only reviewed, applicable lessons enter delegated choices. Notes inform observation only."""
        plan = packet.get("plan") or {}
        texts = list(plan.values()) if isinstance(plan, dict) else [plan]
        event = (packet.get("event") or {}).get("kind")
        # Each concurrent actor and each subject is one context. Do not build a
        # spurious match out of unrelated words from two different tasks.
        scenes = [
            _terms(t) for text in [packet.get("intent"), *texts] for t in re.split("[。；！？;!?]", _text(text)) if t
        ]
        for obj in packet.get("candidates", {}).values():
            scenes.append(_terms(_text(obj.get("signal")) + " " + _text(obj.get("type"))))
        for group in ("mine", "visible"):
            scenes.extend(_terms(_text(v.get("type"))) for v in packet.get("observation", {}).get(group, {}).values())
        trigger = _terms(_text(event))
        scenes = [s | trigger for s in scenes] or [trigger]
        best, score = None, 0
        for card in self.cards:
            if control and (not card.trigger or event != card.trigger):
                continue
            for terms in scenes:
                overlap = terms & card.cues
                # Overlapping fragments of one noun do not make independent evidence.
                independent = any(
                    a != b and len(a) >= 3 and (a.isascii() or b.isascii() or set(a).isdisjoint(b))
                    for a in overlap
                    for b in overlap
                )
                exact = card.verified and card.cues.issubset(terms)
                if not overlap or not (independent or exact):
                    continue
                rank = sum(len(t) for t in overlap) / (1 + len(card.cues)) ** 0.5
                if rank > score:
                    best, score = (
                        {
                            "id": card.key,
                            "source": card.source,
                            "kind": card.kind,
                            "matched": sorted(overlap)[:8],
                            "verified": card.verified,
                            "text": f"{card.kind}：{card.phrase}",
                            **({"probe": json.loads(card.probe)} if card.probe and not control else {}),
                        },
                        rank,
                    )
        return [best] if best else []

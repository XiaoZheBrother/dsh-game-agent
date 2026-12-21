"""Transient player selections. An actor requests subjects, never grants itself control."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Subject:
    id: str
    kind: str
    type: str
    owner: int
    relation: str

    @classmethod
    def visible(cls, key, index):
        e = index.get(key)
        if not e or str(e.get("id")) != key:
            raise ValueError("not visible at both observations")
        if type(e.get("owner")) is not int or not e.get("kind") or not e.get("type"):
            raise ValueError("incomplete subject identity")
        return cls(key, e["kind"], e["type"], e["owner"], e.get("relation", "unknown"))


def selection(ids, original, current, *, eligible, maximum):
    """Bind every requested ID to its public identity in this observation pair.

    Eligibility authorizes only a non-destructive UI selection attempt. Only the
    adapter can observe a new selection, in the current frame, before acting.
    """
    if not 0 < len(ids) <= maximum or not all(isinstance(i, str) and i for i in ids):
        raise ValueError("missing or invalid selection")
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate subject")
    result = []
    for key in ids:
        entry = Subject.visible(key, current)
        if entry != Subject.visible(key, original):
            raise ValueError("subject identity or control changed; observe again")
        if not eligible(entry):
            raise ValueError("subject ineligible for player selection")
        result.append(entry)
    return tuple(result)


def still_visible(previous, observed, requested):
    """Only return fresh positions with matching public identities. No implied permissions."""
    result = {}
    for uid in requested:
        try:
            if Subject.visible(uid, previous) == Subject.visible(uid, observed):
                result[uid] = observed[uid]
        except ValueError:
            continue
    return result

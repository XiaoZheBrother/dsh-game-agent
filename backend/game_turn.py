"""Optional, explicitly committed first record within one actor turn.

Only a complete, step-addressed line can cross either boundary early. Ordinary
JSON, reasoning text and unaddressed partial output never cause side effects.
"""

VOICE_FIELDS = frozenset({"say", "speechMode", "whileVisible", "focusIds", "urgent", "eventIndex", "validForMs"})
COMMAND_FIELDS = frozenset(
    {
        "steps",
        "method",
        "params",
        "plan",
        "milestone",
        "respondTo",
        "follow",
        "cancel",
        "delegate",
        "tasks",
        "revoke",
        "wait",
        "after",
        "when",
        "react",
        "stopOn",
        "expiresMs",
        "expectation",
    }
)


def unique(fields):
    obj = dict(fields)
    if len(fields) != len(obj):
        raise ValueError("Duplicate fields in a command record")
    return obj


class InvalidEnvelope(ValueError):
    """A complete record with no authority to issue any operation."""


class Turn:
    def __init__(self, step, parse, commit, *, control_only=False):
        self.control_only = control_only
        self.step, self.parse, self.commit = step, parse, commit
        self.buffer, self.item, self.closed = "", None, False
        self.first = self.kind = self.warning = self.invalid = None

    def tagged(self, packet):
        """Exactly one address, one payload kind, also on a non-streaming transport."""
        key = "commit" if "commit" in packet else "reaction"
        if self.control_only and key != "commit":
            raise ValueError("Only authorized actions can be committed by a controller")
        tag = packet.pop(key, None)
        if type(tag) is not int or tag != self.step:
            raise ValueError("Mismatched game step")
        if key == "commit":
            if packet.keys() - COMMAND_FIELDS or not any(packet.get(k) for k in ("steps", "delegate", "tasks", "revoke")):
                raise InvalidEnvelope("首行 commit 只放动作 steps，note 另起一行")
        elif packet.keys() - VOICE_FIELDS or not (packet.get("say") or "").strip():
            raise ValueError("Expected a voice-only reaction")
        return key, packet

    def feed(self, item, delta):
        if self.closed or not item or not isinstance(delta, str):
            return
        if self.item is None:
            self.item = item
        if item != self.item:
            return
        self.buffer += delta
        if "\n" not in self.buffer:
            return
        self.closed = True
        line = self.buffer.partition("\n")[0]
        try:
            key, packet = self.tagged(self.parse(line))
        except InvalidEnvelope as exc:
            self.invalid = str(exc)
            return
        except (ValueError, TypeError):
            return
        # A transport failure or bad tail cannot undo or duplicate this record.
        self.first, self.kind = packet, key
        self.commit(key, packet)

    def finish(self, text):
        if self.first is None and not self.closed and "\n" in text:
            self.buffer = ""
            self.feed(self.item or "complete", text)
        if self.first is None:
            if self.invalid is not None:
                # An invalid first record cannot be made executable by a second
                # line or a different final representation of the same stream.
                raise InvalidEnvelope(self.invalid)
            choice = self.parse(text)
            if "reaction" in choice or "commit" in choice:
                _, choice = self.tagged(choice)
            return choice
        try:
            line, _, tail = text.partition("\n")
            kind, origin = self.tagged(self.parse(line))
            if kind != self.kind or origin != self.first:
                raise ValueError("Conflicting early record")
            more = self.parse(tail) if tail.strip() else {}
            allowed = VOICE_FIELDS if self.kind == "commit" else COMMAND_FIELDS
            if self.control_only:
                allowed = {"note", "notify"}
                if "notify" in more and (not more.get("note") or not isinstance(more["notify"], list)
                                         or not all(isinstance(n, str) for n in more["notify"])):
                    raise ValueError("Handoff requires a note and recipient roles")
                if not isinstance(more.get("note", ""), str):
                    raise ValueError("Only a textual note can follow control commands")
            if more.keys() - allowed:
                raise ValueError("Repeated or conflicting tail ignored")
            return {**self.first, **more}
        except (ValueError, TypeError) as exc:
            self.warning = str(exc)
            return self.first

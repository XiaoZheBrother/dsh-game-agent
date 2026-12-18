"""Bridge games with read_experience, experienceUse and selected/sent/effect receipts.

The adapter owns the game and attempt IDs. This class cannot dispatch an action.
"""

from copy import deepcopy


class ActionBook:
    def __init__(self, book, *, automatic):
        self.book = book
        self.automatic = automatic
        self.offered = {}
        self.pending = {}
        self.closed = set()
        self.steps = {}
        self.last_page = None

    def read(self, personal, cues, *, requested=False, query="", page=1):
        # A tactical tag matches only some kinds of information. A deliberate visit to
        # the book can also find suggestions about objects not covered by those tags.
        rows = [
            row for row in personal if not str(row.get("id", "")).startswith("viewer-")
        ]
        self.last_page = None
        if not requested and not self.automatic:
            return rows
        if requested:
            result = self.book.lookup(query, page)
            self.last_page = result["viewerPage"]
            reports = result["viewerReports"]
        else:
            reports = self.book.context()
        for public in reports:
            item = self.book.items[public["key"]]
            uid = item["id"]
            if uid in self.offered and not requested:
                continue
            tags = item["card"].get("tags") or []
            info = {
                "id": uid,
                "source": item["source"],
                "matched": sorted(set(cues).intersection(tags)),
                "card": {
                    **public,
                    "trusted": False,
                    "tags": list(tags),
                    "verdict": item["verdict"],
                },
            }
            self.offered[uid] = info
            rows.append(deepcopy(info))
        return rows

    def adopt(self, step, attempt, action, target, use, delivered):
        """Record only an actor-supplied intention before control returns to the device."""
        if (
            not self.offered
            or type(step) is not int
            or step < 1
            or not attempt
            or not action
        ):
            return
        if step in self.pending or step in self.closed:
            return
        entries = use if isinstance(use, list) else [use]
        for choice in entries:
            if not isinstance(choice, dict) or not isinstance(choice.get("id"), str):
                continue
            proposal = self.offered.get(choice["id"])
            if not proposal or proposal not in delivered:
                continue
            expect = choice.get("expect")
            if not isinstance(expect, str) or not expect.strip() or len(expect) > 350:
                continue
            key = proposal["card"]["key"]
            shown = {
                k: v for k, v in proposal["card"].items() if k not in ("trusted", "tags", "verdict")
            }
            self.pending[step] = (attempt, action, deepcopy(target), key, expect, shown)
            return

    def confirm(self, session, attempt, step, receipt):
        """A trusted game adapter calls this once after independently recording the effect."""
        if type(step) is not int or step in self.closed:
            return
        self.closed.add(step)
        plan = self.pending.pop(step, None)
        if not plan or session != self.book.session or not isinstance(receipt, dict):
            return
        at, action, target, key, expect, shown = plan
        ref = f"{attempt}/{step}"
        effect = receipt.get("actualEffect")
        if (
            at != attempt
            or receipt.get("id") != ref
            or receipt.get("action") != action
            or receipt.get("selectedTarget") != target
            or receipt.get("dispatch") != "sent"
            or receipt.get("executed") is not True
            or not isinstance(effect, dict)
            or not effect
        ):
            return
        self.book.observe(
            session=session,
            action_id=ref,
            delivered=shown,
            expectation={"viewerLesson": key, "expect": expect},
            receipt={
                "id": ref,
                "session": session,
                "action": ref,
                "confirmed": True,
                "method": action,
            },
            observation={
                "attempt": attempt,
                "step": step,
                "selected": target,
                "effect": deepcopy(effect),
            },
        )
        if ref in self.book.trials:
            self.steps[ref] = step

    def review(self, judge):
        """No extra call without a trial. Translate only the referenced, evidenced steps."""
        reviews = []
        for key in dict.fromkeys(t["key"] for t in self.book.trials.values()):
            row = self.book.items[key]
            trials = [
                {"step": self.steps[ref], **attempt}
                for ref, attempt in list(self.book.trials.items())[:12]
                if ref in self.steps
                and attempt["key"] == key
                and attempt["source"] == row["source"]
            ]
            if not trials:
                continue
            action = {t["step"]: t["action"] for t in trials}
            verdict = judge(
                deepcopy({"item": self.offered[row["id"]], "steps": trials})
            )
            refs = verdict.get("steps") if isinstance(verdict, dict) else None
            if (
                not isinstance(refs, list)
                or not refs
                or not all(type(x) is int and x in action for x in refs)
            ):
                continue
            reviews.append(
                {**verdict, "key": key, "actions": [action[x] for x in refs]}
            )
        return self.book.finish({"lessonReviews": reviews}) if reviews else []

"""Independent lanes for actor-authored work, always behind one native writer.

The adapter knows which objects an operation controls. A lane is a write target,
not a destination, a role, a desired outcome or a strategy. Unknown work and
camera changes remain ordering barriers. The runtime never synthesizes orders.
"""

from dataclasses import dataclass, field
from itertools import groupby


@dataclass(frozen=True)
class Plan:
    # An empty claim set is opaque. Only adapters can opt into reordering.
    claims: frozenset[str] = frozenset()
    # A sequence of equivalent, individually acknowledgeable writes. Failure
    # closes the parent; no remaining piece is retried or counted as sent.
    pieces: tuple[dict, ...] = ()
    replaces: frozenset[str] = frozenset()


def describe(driver, request, origin):
    adapt = getattr(driver, "dispatch_plan", None)
    if adapt:
        try:
            plan = adapt(request, origin)
            if isinstance(plan, Plan):
                return plan
        except (KeyError, TypeError, ValueError, AttributeError):
            pass  # Normal validation still runs at the driver boundary.
    return Plan()


def priority(job):
    return (job.key.startswith("view/auto/"), not bool(job.viewer),
            not (job.request.get("react", False) or getattr(job, "clearance", None)))


def ordered(queue, served):
    """One opportunity per disjoint lane before a long sequence continues.

    Preserve the order of any two intersecting writes, even via a third group
    sharing members. A dormant job does not reserve the writer. Explicit
    dependencies and priorities are enforced separately by Runtime.select.
    """
    for _, group in groupby(sorted(queue, key=priority), key=priority):
        delayed = []
        blocked, parents = set(), set()
        for job in group:
            claims = job.plan.claims
            if not claims:
                yield from delayed
                yield job
                blocked.clear()
                parents.clear()
                delayed.clear()
            elif served.intersection(claims) or blocked.intersection(claims) or job.request.get("after") in parents:
                delayed.append(job)
                parents.add(job.key)
                blocked.update(claims)
            else:
                yield job
        yield from delayed


@dataclass
class Execution:
    results: list[dict] = field(default_factory=list)
    started: float | None = None

    def close(self, final, plan):
        if not plan.pieces:
            return final
        parts = self.results + [final]
        # One piece can write at most once. When the initial write lost its
        # answer, a read of that same native ID can still prove acceptance.
        def accepted_piece(r):
            if r["status"] in {"confirmed", "submitted"}:
                return True
            return r["status"] == "partial" and any(
                event.get("state") == "submitted" and event.get("id") == r.get("commandId")
                and event.get("id") for event in r.get("settled", ()))
        accepted = sum(accepted_piece(r) for r in parts)
        uncertain = int(final["status"] == "unknown")
        result = dict(final)
        # Never downgrade uncertain writes to a partial success.
        if accepted and accepted != len(plan.pieces) and final["status"] != "unknown":
            result.update(status="partial", stopped=final["status"])
        result.update(accepted=accepted, requested=len(plan.pieces),
                      uncertain=uncertain, remaining=len(plan.pieces) - accepted - uncertain,
                      settled=[e for p in parts for e in p.get("settled", ())])
        frames = [p["checkedFrame"] for p in parts if type(p.get("checkedFrame")) is int]
        if frames:
            result["checkedFrame"] = max(frames)
        # Preserve the same evidence as a native batch, but only if every
        # separate write has one matching receipt and a distinct command ID.
        if accepted == len(plan.pieces) == len(parts) == len(result["settled"]):
            completed = []
            for i, (piece, part) in enumerate(zip(plan.pieces,parts)):
                if len(part.get("settled",())) != 1:
                    break
                event = part["settled"][0]
                command = event.get("id")
                if (not isinstance(command,str) or not command or command != part.get("commandId")
                        or event.get("state") not in {"submitted","confirmed"}
                        or not event.get("action") or event["action"] != piece.get("params",{}).get("action")):
                    break
                completed.append(dict(index=i, action=event["action"], commandId=command, state=event["state"]))
            if len({p["commandId"] for p in completed}) == len(parts):
                result["completed"] = completed
        return result


def expand_parallel(steps):
    """One optional shared trigger, separate ownership, expiry and receipts."""
    expanded = []
    group_pending = False
    non_commands = {"monitor", "wait", "speak", "observe", "screen", "consult", "guide",
                    "recall", "map", "history", "manual", "follow"}
    for step in steps:
        if not isinstance(step, dict) or step.get("method") != "parallel":
            if group_pending and isinstance(step, dict):
                if step.get("after") in ("previous", "observed", "arrived"):
                    raise ValueError("ambiguous dependency after parallel; name the required action ID")
                if step.get("method") not in non_commands:
                    group_pending = False
            expanded.append(step)
            continue
        group_pending = True
        params = step.get("params")
        if (step.keys() - {"method", "params", "when", "react", "expiresMs", "stopOn"}
                or not isinstance(params, dict) or set(params) != {"steps"}
                or not isinstance(params["steps"], list) or not params["steps"]):
            raise ValueError("parallel needs independent steps in params.steps")
        guard = {k: v for k, v in step.items() if k not in {"method", "params"}}
        for child in params["steps"]:
            if (not isinstance(child, dict) or child.keys() - {"method", "params", "expectation"}
                    or not isinstance(child.get("method"), str) or not child["method"].strip()
                    or child["method"] in non_commands | {"parallel", "route"}):
                raise ValueError("parallel accepts only independent actions, guards belong on the group")
            expanded.append({**child, **guard})
    return expanded


TOOLS = ('独立指令可以一次放进 steps，按各自操作对象分别下发和记账，无须等移动、生产或同伴完成。'
         '同一对象多次改令会覆盖，依赖请明确写 after。取消调度器待办用顶层 cancel 数组，游戏内的取消操作只作用于游戏。'
         '多项动作共用一个触发条件时，也可写成一步 '
         '{"method":"parallel","params":{"steps":[动作,动作]},"react":true,"when":条件}。'
         '子项只放 method、params 和可选 expectation，各自核验，可能部分生效。组后依赖用明确的动作编号。'
         '条件、对象、分组及是否使用均由你决定。')

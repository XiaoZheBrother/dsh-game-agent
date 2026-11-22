"""Optional, model-owned multi-action plan. The adapter supplies observations."""
from statistics import median
from math import ceil

PLAN_INSTRUCTION = (
    "planning.observations 是现场读数，outcome 是该游戏的目标，activePlan 是你上一次留给自己的便条。"
    "plan 字段可选：省略沿用，写文字替换，null 清空。便条不会自动执行。"
)

def context(active, observations, outcome=None):
    return {"activePlan": active, "observations": observations, "outcome": outcome}

def score_horizon(current, target, seconds_left, completed_cycles):
    """Estimates for a score-by-deadline objective; never selects an action."""
    gap=max(0,target-current)
    outcome=dict(current=current,target=target,gap=gap,secondsLeftEstimate=seconds_left)
    times=[t for t in completed_cycles if t>0]
    if times:
        seconds=max(0,seconds_left)
        typical=int(seconds//median(times))
        outcome.update(sampleCount=len(times),estimatedCyclesAtObservedPaces={
            'slow':int(seconds//max(times)),'median':typical,'fast':int(seconds//min(times))},
            requiredAverageGainAtMedianPace=ceil(gap/typical) if typical else None)
    return outcome

def after_decision(active, decision):
    if "plan" not in decision:
        return active
    update = decision["plan"]
    if update is None:
        return None
    if isinstance(update, str) and update.strip():
        return update.strip()
    return active

def pre_action_clock(seconds_left, estimated_finish, reserve=0, best_effort=False):
    """Evaluate at execution time. Elapsed deliberation/wait is already on the clock."""
    if seconds_left is None or seconds_left <= 0:
        return dict(action='replan', reason='clock-unavailable-or-expired', secondsLeft=seconds_left)
    need=(max(0,estimated_finish)+max(0,reserve)) if estimated_finish is not None else None
    short=need is not None and seconds_left < need
    return dict(action='replan' if short and not best_effort else 'proceed',
                reason='insufficient-time' if short else 'no-sample' if need is None else 'within-estimate',
                secondsLeft=seconds_left, estimatedFinish=estimated_finish, reserve=reserve,
                estimatedNeed=need, bestEffort=best_effort)

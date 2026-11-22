"""Optional, model-owned multi-action plan. The adapter supplies observations."""
from statistics import median
from math import ceil

PLAN_INSTRUCTION = (
    "planning.activePlan 是本局上次留给自己的跨步计划，planning.observations 是适配器的当前观测。"
    "根据目标、局势、动作结果和可用资源，自主选择路线和下一步；如果结果有变，可以调整或放弃。"
    "planning.outcome 是本局最终目标。比较候选路线在剩余时间和资源里能否达到终点，"
    "把最新现场数字放在旧计划之上。若目标是过关，比较各路线过关的可能性；稳定增加局部进度与能达成终点是两种评价。判断只能挽回部分进度前，考虑其他可用路线及所缺的证据。给出简短的 routeAssessment 说明所选路线够不够、有什么不确定；"
    "若只能挽回部分进度，可以如实判断。动作和路线始终由你自己决定。"
    "可选 plan 字段是一段留给自己下次决策的文字，可包含目的、后续步骤、预期和改变路线的条件。"
    "省略沿用，新的文字替换，null 清空。计划不会自动执行，也不用对观众念。"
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

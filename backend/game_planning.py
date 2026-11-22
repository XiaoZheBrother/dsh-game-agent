"""Optional, model-owned multi-action plan. The adapter supplies observations."""
PLAN_INSTRUCTION = (
    "planning.activePlan 是本局上次留给自己的跨步计划，planning.observations 是适配器的当前观测。"
    "根据目标、局势、动作结果和可用资源，自主选择路线和下一步；如果结果有变，可以调整或放弃。"
    "可选 plan 字段是一段留给自己下次决策的文字，可包含目的、后续步骤、预期和改变路线的条件。"
    "省略沿用，新的文字替换，null 清空。计划不会自动执行，也不用对观众念。"
)

def context(active, observations):
    return {"activePlan": active, "observations": observations}

def after_decision(active, decision):
    if "plan" not in decision:
        return active
    update = decision["plan"]
    if update is None:
        return None
    if isinstance(update, str) and update.strip():
        return update.strip()
    return active

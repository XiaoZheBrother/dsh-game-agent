"""Read-only evidence choices for a game adapter. Reading is an actor action."""
LEARNING_GUIDANCE = (
    "鼓励主动使用已有经历和经验，也可以直接行动。recall 可找过去的事件原文，"
    "read_experience 可查有来源的经验。采用条目时，用 experienceUse 记录 id、依据和可核对的 expect。"
    "之后对照现场回执，看经验是否需要保留、修订或停用。"
)

MEMORY_ACTIONS = {
    "read_experience": {"arguments": {}, "returns": "经验本中与当前局面匹配的条目，含适用条件、预期和记录来源。"},
    "recall": {"arguments": {"query": "自己要找的事件或片段"}, "returns": "从通用记忆按查询找回的原文片段与来源，可跨活动。"},
}

def read(action, decision, *, experience, recollect):
    if action == "read_experience":
        return {"tool": action, "results": experience()}
    if action == "recall":
        query = decision.get("query")
        if not isinstance(query, str) or not 0 < len(query.strip()) <= 500:
            return {"tool": action, "error": "query 需要 1 至 500 个字符"}
        return {"tool": action, "query": query, "results": recollect(query)}
    return None

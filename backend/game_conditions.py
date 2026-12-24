"""Read-only predicates on an adapter's public snapshot. No expressions or automatic actions."""

from math import isfinite
import operator

OPS = {
    "eq": operator.eq,
    "ne": operator.ne,
    "lt": operator.lt,
    "lte": operator.le,
    "gt": operator.gt,
    "gte": operator.ge,
}
MISSING = object()

# These can be created or cleared by an observer, not by the game's public state.
# A read-only observer may wake an owner, never trigger/cancel an authorized command.
WAKE_ONLY = ("handoff", "local-return", "focus-met", "supply-review", "advice")


class KnownCounts(dict):
    """Only for a complete collection. An omitted member type has a count of zero."""


def check_write_events(request):
    rule = request.get("when") or {}
    for field in ("stopOn", "cancelOn"):
        values = request.get(field, ())
        if not isinstance(values, (list, tuple)):
            raise ValueError("expected an array of cancellation events")
        if rule.get("event") in WAKE_ONLY or any(k in WAKE_ONLY for k in values):
            raise ValueError("directed handoff or observation is only a wake event")


def number(x):
    return type(x) is int or (type(x) is float and isfinite(x))


def key(x):
    return type(x) is int or isinstance(x, str) and bool(x.strip())


def scalar(x):
    return number(x) or type(x) in (str, bool)


def validate_test(expr, depth=0):
    if not isinstance(expr, dict) or depth >= 12:
        raise ValueError("expected a bounded, structured test")
    for group in ("any", "all"):
        if group in expr:
            parts = expr[group]
            if len(expr) != 1 or not isinstance(parts, list) or not parts:
                raise ValueError("test needs a non-empty list of predicates")
            for part in parts:
                validate_test(part, depth + 1)
            return
    operations = expr.keys() & OPS.keys()
    if len(operations) != 1:
        raise ValueError("each test needs one comparison")
    op = next(iter(operations))
    if not (scalar(expr[op]) if op in ("eq", "ne") else number(expr[op])):
        raise ValueError("unexpected comparison value")
    if "path" in expr:
        path = expr["path"]
        if len(expr) != 2 or not isinstance(path, list) or not path or not all(key(k) for k in path):
            raise ValueError("expected a fact path and comparison")
    elif "count" in expr:
        if (
            expr.keys() - {"count", "where", op}
            or not isinstance(expr["count"], str)
            or not expr["count"]
            or not number(expr[op])
        ):
            raise ValueError("expected a collection and numeric comparison")
        if "where" in expr:
            validate_test(expr["where"], depth + 1)
    else:
        raise ValueError("unknown fact selector")


def matches(expr, facts):
    return _evaluate(expr, facts) is True


def level(expr, facts):
    """Expose unknown as distinct from false for edge-triggered observers."""
    return _evaluate(expr, facts)


def _evaluate(expr, facts):
    """None means missing information. Never treat it as proof of absence."""
    for group, decisive in (("any", True), ("all", False)):
        if group in expr:
            unknown = False
            for child in expr[group]:
                result = _evaluate(child, facts)
                if result is decisive:
                    return decisive
                unknown |= result is None
            return None if unknown else not decisive
    op = next(k for k in expr if k in OPS)
    right = expr[op]
    if "path" in expr:
        value = facts
        for name in expr["path"]:
            if not isinstance(value, dict):
                return None
            value = value.get(str(name), 0 if isinstance(value, KnownCounts) else MISSING)
    else:
        group = facts.get(expr["count"]) if isinstance(facts, dict) else None
        if not isinstance(group, dict):
            return None
        value = len(group)
        if "where" in expr:
            value = unknown = 0
            for row in group.values():
                result = _evaluate(expr["where"], row)
                value += result is True
                unknown += result is None
            if unknown:
                if op in ("eq", "ne") and value <= right <= value + unknown:
                    return None
                if OPS[op](value, right) != OPS[op](value + unknown, right):
                    return None
    if not scalar(value) or not (type(value) is type(right) or number(value) and number(right)):
        return None
    return OPS[op](value, right)


def validate_rule(rule, provider=None):
    if not isinstance(rule, dict):
        raise ValueError("condition must be a dictionary")
    if (
        provider is not None
        and rule.keys() - {"event", "subject", "subjects", "test", "afterMs"}
        and not callable(getattr(provider, "ready", None))
    ):
        raise ValueError("unsupported adapter condition")
    if rule.keys() & {"subject", "subjects"}:
        event = rule.get("event")
        if not isinstance(event, str) or not event.strip():
            raise ValueError("subject filter needs an event")
        if "subjects" in rule:
            ids = rule["subjects"]
            if ("subject" in rule or not isinstance(ids, list) or not ids
                    or not all(key(i) for i in ids) or len(set(map(str, ids))) != len(ids)):
                raise ValueError("subjects requires an event and distinct IDs instead of subject")
        elif not key(rule["subject"]):
            raise ValueError("subject needs an event and a single ID")
    if "test" in rule:
        if provider is not None and not callable(getattr(provider, "facts", None)):
            raise ValueError("game has no public facts")
        validate_test(rule["test"])


def event_matches(event, rule):
    if event["kind"] != rule["event"]:
        return False
    if "subjects" not in rule and "subject" not in rule:
        return True
    ids = event.get("ids")
    if not isinstance(ids, (list, tuple, set, frozenset)):
        return False
    scope = set(map(str, rule["subjects"])) if "subjects" in rule else {str(rule["subject"])}
    return any(key(i) and str(i) in scope for i in ids)


def adapter_rule(rule):
    """The runtime has already matched the event and its IDs in one observation."""
    return {k: v for k, v in rule.items() if k not in ("test", "subject", "subjects")}


def ready(rule, sample, driver):
    if "test" in rule and not matches(rule["test"], driver.facts(sample)):
        return False
    legacy = adapter_rule(rule)
    return not legacy.keys() - {"event", "afterMs"} or driver.ready(legacy, sample)


TOOLS = """即时反应是你自己提前授权的单次操作，思考中也能执行。决定好条件和动作时，可在对应步骤加 react:true 和 when。满足时优先执行一次，仍经游戏核对。步骤可设 expiresMs、stopOn，之后用 cancel:[待办ID] 撤销，修改时撤旧再交新。无需我替你选择条件或动作。未设则没有自动反应。
when 字段同时成立才执行。event 是登记后新事件，subject 指定事件对象 ID，也可改用 subjects 非空 ID 数组，命中任一即可。条件不改变动作对象。test 是当前可观察事实，已满足也可立即触发。格式为 {"path":["字段", "ID", "属性"],"lte":数值}，路径按可用数据选用，比较选 eq/ne/lt/lte/gt/gte。可用 {"count":"集合名","where":单项测试,"gte":数量}，where 可省，或用 {"all":[测试,...]}、{"any":[测试,...]}。未知值不成立。条件只写在 when 内，不要把条件写在 plan 里代替授权。"""

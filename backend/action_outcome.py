"""Evidence for one action, from its decision through the next actionable state."""
def align_action(*, step, before, stated, words, receipt, outcome_clock, action_clock,
                 next_state=None, terminal=None):
    start = before.get("secondsLeft")
    end = next_state.get("secondsLeft") if next_state is not None else None
    def elapsed(a, b):
        return a-b if a is not None and b is not None and a >= b else None
    return dict(step=step, before=before, statedExpectation=stated or None,
                ownWords=words, receipt=receipt, actionStartClock=action_clock,
                outcomeClock=outcome_clock, actionToResultSeconds=elapsed(action_clock,outcome_clock),
                nextActionable=next_state, decisionCycleSeconds=elapsed(start,end), terminal=terminal)

"""Run with python examples/feedback.py from a source checkout or installation."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from action_receipt import action_receipt
from action_outcome import align_action

def main():
    # The adapter must supply observations from its own engine.
    sent = action_receipt("collect", "gem", dispatch="sent", executed=True,
                          effect={"status": "caught", "target": {"id": "stone"}, "gain": 2})
    result = align_action(step=1, before={"secondsLeft": 40}, stated=None, words="",
                          receipt=sent, action_clock=38, outcome_clock=35,
                          next_state={"secondsLeft": 34})
    assert result["statedExpectation"] is None and result["decisionCycleSeconds"] == 6
    print(result)
    skipped = action_receipt("collect", "gem", dispatch="not_sent", reason="time expired")
    assert skipped["executed"] is False and skipped["actualEffect"] is None

if __name__ == "__main__":
    main()

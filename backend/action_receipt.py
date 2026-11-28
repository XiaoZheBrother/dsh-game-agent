"""Adapter-independent evidence: selecting, sending, observing execution and observing an effect."""
def action_receipt(action, target, *, dispatch, executed=None, effect=None, reason=None):
    if dispatch not in {'selected','not_sent','sent','unknown'}:
        raise ValueError('Invalid dispatch state')
    if executed is True and dispatch != 'sent' or effect is not None and executed is not True:
        raise ValueError('An observed effect requires confirmed execution')
    if dispatch == 'not_sent':
        executed = False
    return {'action':action,'selectedTarget':target,'dispatch':dispatch,'executed':executed,
            'actualEffect':effect,'reason':reason}

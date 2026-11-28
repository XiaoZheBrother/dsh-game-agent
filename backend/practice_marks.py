"""Agent-selected checkpoints for optional, post-game counterfactual practice."""
def bookmark(rows, attempt, step, question, noticed_at):
    if type(step) is not int or not 1 <= step < noticed_at or step > len(rows):
        return None
    event = rows[step-1]
    if event.get('attemptId') != attempt or not isinstance(question,str) or not question.strip():
        return None
    return dict(step=step,noticedAt=noticed_at,attemptId=attempt,question=question.strip()[:800])

def learning_observations(row):
    """Keep observed mismatches and explicit notice separate from inferred awareness."""
    marks=row.get('practiceMarks',[])
    events=[]
    for step,event in enumerate(row['decisions'],1):
        receipt=event.get('actionReceipt') or {}
        effect=receipt.get('actualEffect') or {}
        actual=effect.get('target') or {}
        if (receipt.get('dispatch')!='sent' or receipt.get('executed') is not True or effect.get('status')!='caught' or actual.get('id') is None or receipt.get('selectedTarget') is None or actual.get('id')==receipt['selectedTarget']):
            continue
        notices=[m['noticedAt'] for m in marks if m['attemptId']==event['attemptId'] and m['step']==step]
        events.append(dict(level=event['level'],attemptId=event['attemptId'],step=step,
                           selected=receipt['selectedTarget'],caught=actual['id'],
                           decisionsUntilMarked=min(notices)-step if notices else None))
    return dict(confirmedMismatches=events,explicitMarks=marks,
                results=[{k:r.get(k) for k in ('attemptId','level','opening','closing','goal','nativeSettlement')} for r in row['levels']])

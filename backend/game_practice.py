"""An optional post-game exercise. The adapter owns checkpoints and execution."""
def run_practice(*, marks, catalog, select, prepare, choose, execute, review, remember):
    if not catalog:
        return {'action':'skip','reason':'没有可还原操作'}
    pick=select(dict(marks=marks,actions=catalog))
    result={'selection':pick}
    if pick.get('action')=='skip':
        return result
    step=pick.get('step')
    if pick.get('action')!='replay' or type(step)!=int or not any(e['step']==step for e in catalog):
        raise ValueError('无效的练习选择')
    setup=prepare(step)
    choice=choose(dict(question=pick,**setup))
    result['choice']=choice
    if choice.get('action')=='skip':
        return result
    comparison=execute(step,pick,choice)
    result['comparison']=comparison
    card=review(comparison)
    result['review']=card
    if card.get('remember') is True:
        result['recorded']=remember(step,card)
    return result

"""Read-only event waits and asynchronous speech for an ongoing game."""
import asyncio
import json
import os
import queue
import sys
import threading
import time
from pathlib import Path


def write_json(path, value):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False), 'utf8')
    os.replace(tmp, path)


def roster(view):
    return {str(u['id']): u for u in view.get('owned', [])}


def visible(view):
    table = view.get('entities') or {}
    return {str(row[0]):dict(zip(table['columns'], row)) for row in table.get('rows', [])}


def changes(before, now):
    if now.get('session') != before.get('session'):
        return {'session-change': True}
    old, new = roster(before), roster(now)
    old_view, new_view = visible(before), visible(now)
    events = {}
    for name, ids in [('damage',[k for k in old.keys() & new.keys() if new[k].get('health',0)<old[k].get('health',0)]),
                      ('left-roster',sorted(old.keys()-new.keys())),('joined-roster',sorted(new.keys()-old.keys())),
                      ('contact',[k for k in new_view.keys()-old_view.keys() if new_view[k].get('kind') in ('vehicle','infantry','aircraft') and new_view[k].get('owner')!=now.get('player')])]:
        if ids: events[name]=ids
    def ready(v):
        return {p['type'] for p in v.get('production',[]) if p.get('total',0)>0 and p.get('progress')==p['total']}
    if ready(now)-ready(before): events['production-ready']=sorted(ready(now)-ready(before))
    if now.get('supportPowers')!=before.get('supportPowers'): events['support-change']=True
    return events


def watch(observe, initial, params):
    start=time.monotonic()
    timeout=max(0,float(params.get('durationMs',6000))/1000)
    goal=params.get('cell')
    ids=params.get('units') or ([params['unit']] if params.get('unit') else [])
    requested=set(params.get('stopOn') or ())
    previous=initial
    while True:
        time.sleep(min(.45,max(0,timeout-(time.monotonic()-start))))
        now=observe()
        events=changes(previous,now)
        if goal and ids:
            units=roster(now)
            if all(str(i) in units and units[str(i)].get('cell')==goal for i in ids):events['arrived']=ids
        if 'support-change' in events and 'support-ready' in requested:events['support-ready']=True
        if events and (not requested or set(events)&(requested|{'session-change','arrived'})):break
        if time.monotonic()-start>=timeout:
            events={'recheck':True};break
        previous=now
    return {'event':'watch-ended','changes':events,'elapsedSeconds':round(time.monotonic()-start,2),'frame':now.get('frame')}


class GameVoice:
    def __init__(self, root):
        self.root=root
        self.jobs=queue.Queue()
        self.media=root/'现场配音'
        self.media.mkdir(exist_ok=True)
        threading.Thread(target=self.run,daemon=True).start()

    def submit(self, step, text, session, visible_ids):
        self.jobs.put(dict(step=step,text=text,session=session,whileVisible=visible_ids))

    def run(self):
        from live_pilot_chat import LiveChat
        voice=LiveChat(None,None)
        while True:
            job=self.jobs.get()
            try:
                response=asyncio.run(voice.render_text(job['text']))
                if not response.get('audio'):raise RuntimeError(response.get('warning','TTS failed'))
                audio=voice.audio.pop(Path(response['audio']).name)
                (self.media/f"{job['step']}.mp3").write_bytes(audio)
                job['audio']=True
            except Exception as exc:
                job.update(audio=False,error=str(exc))
            write_json(self.media/f"{job['step']}.json",job)

def production_batch(method, params):
    """Expand explicit quantities to one native sidebar click per order."""
    orders = [params] if method == 'act' else params.get('orders', [])
    expanded = []
    for order in orders:
        if order.get('action') == 'produce' and 'count' in order:
            count = order['count']
            if type(count) is not int or not 1 <= count <= 32:
                return None, {'error':'每批最多32条原生命令；数量须为正整数，本批未发送'}
            expanded.extend([{k:v for k,v in order.items() if k!='count'} for _ in range(count)])
        else:
            expanded.append(order)
    if expanded == orders:
        return method, params
    if len(expanded)>32:
        return None, {'error':'展开数量后超过原生单批32条限制，本批未发送'}
    return 'batch', {**(params if method=='batch' else {}),'orders':expanded}

# RA2 base-game factory types. Distinct categories have independent primary settings.
FACTORIES = {t:category for category,types in {
    'infantry':('NAHAND','GAPILE'), 'vehicle':('NAWEAP','GAWEAP'),
    'ship':('NAYARD','GAYARD'), 'building':('NACNST','GACNST'),
}.items() for t in types}


def factory_candidates(view):
    return {str(u['id']):u for u in view.get('owned',[]) if u.get('type') in FACTORIES}


def set_primary(game, view, target):
    factory=factory_candidates(view).get(str(target))
    if not factory:return {'error':'目标不在当前己方生产设施清单中'}
    if str(target) not in visible(view):
        game('look',{'cell':factory['cell']})
    fresh=game('observe')
    if fresh.get('session')!=view.get('session') or str(target) not in factory_candidates(fresh) or str(target) not in visible(fresh):
        return {'error':'切镜头后未确认该己方设施，未提交切换'}
    # Native object selection followed by a normal click on the selected object.
    # The generic action name is attack; the native resolver picks the actual cursor action.
    result=game('act',{'action':'attack','unit':str(target),'target':str(target)})
    return dict(result,requestedFactory=str(target),category=FACTORIES[factory['type']],verified=False)


class ExitEvidence:
    def __init__(self):
        self.seen=set()
        self.orders={}

    def update(self,view,choice,receipt,after):
        early=self.sample(view) if self.seen else []
        self.seen.update(roster(view))
        if after.get('session')!=view.get('session'):return []
        params=choice.get('params') or {}
        if choice.get('method')=='act' and receipt.get('state')=='submitted':
            orders=[params]
        elif choice.get('method')=='batch' and receipt.get('state')=='submitted':
            orders=params.get('orders',[])[:receipt.get('completed',0)]
        else:orders=[]
        for order in orders:
            if order.get('action')=='produce':
                self.orders[order['type']]=self.orders.get(order['type'],0)+int(order.get('count',1))
        return early+self.sample(after)

    def sample(self,after):
        candidates=factory_candidates(after)
        results=[]
        for id,u in roster(after).items():
            if id in self.seen or not self.orders.get(u['type'],0):continue
            if u['kind'] not in ('infantry','vehicle'):continue
            distances={}
            for k,f in candidates.items():
                if FACTORIES[f['type']]!=u['kind']:continue
                distances[k]=max(abs(u['cell'][c]-f['cell'][c]) for c in ('x','y'))
            near=[k for k,d in distances.items() if d<=4]
            if len(near)==1:
                self.orders[u['type']]-=1
            results.append(dict(unit=id,type=u['type'],cell=u['cell'],candidateDistances=distances,
                observedNear=near[0] if len(near)==1 else None,frame=after.get('frame')))
        self.seen.update(roster(after))
        return results

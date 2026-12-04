"""Play one connected RA2 campaign match, retaining receipts and its Codex thread."""
import argparse, json, re, subprocess, sys, time
from pathlib import Path
parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--skill',type=Path,required=True)
parser.add_argument('--persona',type=Path,required=True)
parser.add_argument('--output',type=Path,required=True)
parser.add_argument('--channel',required=True)
parser.add_argument('--brief',required=True,help='本关游戏简报目标')
parser.add_argument('--memory',type=Path,help='可选的以往对局 JSON，只读')
parser.add_argument('--guide',action='store_true',help='允许角色主动查游戏攻略')
args=parser.parse_args()
root=args.output.resolve();root.mkdir(parents=True,exist_ok=True)
skill=args.skill.resolve();persona=args.persona.read_text('utf-8-sig')
backend=Path(__file__).resolve().parent
sys.path.insert(0,str(backend.parent.parent/'dsh-live-studio/backend'))
from game_observation import review_sources,recall_audit
from game_planning import context as planning_context,PLAN_INSTRUCTION
from action_outcome import align_action
from action_receipt import action_receipt
from game_adapter import Ra2Adapter
from game_director import GameStore
from game_placement import Placement
adapter=Ra2Adapter(skill,args.channel)
expected_session = None
def game(op,params=None):
    if op in {"act", "look", "batch", "order-group", "place-building"}:
        if not expected_session:
            raise RuntimeError("Missing current game session")
        params = {**(params or {}), "sessionId": expected_session}
    code,rows=adapter.call(op,params)
    return rows[-1]
db=root/'战役经验.sqlite3'
store_runtime=GameStore(db)
cap=game('capabilities')
native=cap['actions']
methods=['act','batch','look','order-group','place-building','monitor']
tools_catalog=methods+['set-primary','speak','evacuate','garrison','observe','repair-bridge','check-placement','recall','camera-follow']
if args.guide:tools_catalog.append('guide')
def store(data):
    (root/'本局行动.json').write_text(json.dumps(data,ensure_ascii=False,indent=2),'utf8')
logpath=root/'本局回执.jsonl'
history=[json.loads(l) for l in logpath.read_text('utf8').splitlines() if l.strip()] if logpath.exists() else []
def entity(view,uid):
    t=view.get('entities',{})
    for row in t.get('rows',[]):
        v=dict(zip(t['columns'],row))
        if str(v.get('id'))==str(uid):return v
    return {}
def follow(view, ids):
    pts=[pos(view,k) for k in ids]; pts=[x for x in pts if x]
    if not pts:return
    mid={k:sum(x[k] for x in pts)/len(pts) for k in ('x','y')}
    anchor=min(pts,key=lambda x:sum((x[k]-mid[k])**2 for k in mid))
    return game('look',{'cell':anchor}).get('viewport')
def pos(view,unit):
    for table in ('owned','entities'):
        t=view.get(table) or {}
        if isinstance(t,list):
            for item in t:
                if isinstance(item,dict) and str(item.get('id'))==str(unit):return item.get('cell')
            continue
        for row in t.get('rows',[]):
            item=dict(zip(t['columns'],row))
            if str(item.get('id'))==str(unit):return item.get('cell')
def digest(x):
    a=x['choice']; z=a.get('params',{});u=z.get('unit') or next(iter(z.get('units',[])),None)
    return [x['step'],a['method'],z.get('action'),z.get('cell'),u,pos(x['before'],u) if u else None,pos(x['after'],u) if u else None,str(x['receipt'].get('error',''))[:120],a.get('reflection','')]
def decision_images(step):
    target=root/'决策画面';target.mkdir(exist_ok=True)
    from uuid import uuid4
    path=target/f'{step:04}-{uuid4().hex[:8]}.png'
    proc=subprocess.run([*adapter.argv,'screenshot','--output',str(path)],cwd=skill,capture_output=True,timeout=40)
    return ['-i',str(path)] if proc.returncode==0 and path.is_file() else []
from terra_task_session import TerraTask
from terra_game_events import GameVoice, changes, visible, watch, write_json, production_batch, set_primary, factory_candidates, ExitEvidence
if history and (not (root/'Terra会话.json').is_file() or json.loads((root/'Terra会话.json').read_text('utf8'))['key']!=game('observe').get('session')):
    raise RuntimeError('已有记录属于其他对局，请选择新的输出目录')
exit_watch=ExitEvidence()
for prior in history:
    exit_watch.update(prior['before'],prior['choice'],prior['receipt'],prior['after'])
voice=GameVoice(root)
task=None
while True:
    i=len(history)
    view=game('observe')
    if 'session' not in view:
        status=game('ui.status');result=status.get('runtime',{}).get('battleResult')
        if result:
            (root/'原生结算.json').write_text(json.dumps(result,ensure_ascii=False),'utf8');print(result,flush=True);break
        print('Waiting for battlefield',status.get('phase'),flush=True);time.sleep(3);continue
    expected_session = view['session']
    status=game('ui.status'); result=status.get('runtime',{}).get('battleResult');
    if result: print(result,flush=True); (root/'原生结算.json').write_text(json.dumps(result,ensure_ascii=False),'utf8');break
    write_json(root/'播放现场.json',dict(session=view['session'],visible=list(visible(view)),frame=view.get('frame')))
    state=dict(view)
    state['entities']={'columns':view['entities']['columns'],'rows':view['entities']['rows'][:160]}
    prompt=persona+'\n你现在亲自在玩电脑游戏《红色警戒2》战役。游戏内简报：'+args.brief+'。你的长期目标是打通这关，本次为连续战役。可选方法 guide（params.question 填想问的本关攻略问题）。想对观众说话可在 say 留原话，没想说的就省略。plan 是跨步骤持续或修订的目标。不调用电脑或网络工具。返回一个JSON对象，用method字段放工具名，params放参数，可选say放给观众的原话。reason为你自己这一步的简短理由，工具目录与原生动作由游戏上报：'+json.dumps([tools_catalog,native])+'。按需选择，参数放 params。recall 可查以往红警经验，camera-follow 可指定 units，batch 可用 orders。你的目标是本关通关。上几步：'+json.dumps([{'choice':x['choice'],'receipt':str(x['receipt'])[:1200]} for x in history[-4:]],ensure_ascii=False)+'\n现场：'+json.dumps(state,ensure_ascii=False)
    prompt+='\n第一张为本轮实际战场，第二张如有，为按旧到新排列的最近屏幕上部截图。任务文字、地图指示箭头和工具命令横幅来源不同。按需综合以前的行动、现实进展和镜头地貌决定是否重新规划，可选reflection留下一条给之后自己的判断。记录格式：步骤、操作、游戏命令、目标格、单位、行动前后位置、错误、反思。'+json.dumps([digest(x) for x in history[-16:]],ensure_ascii=False)
    if history and (history[-1]['receipt'].get('error') or sum(x['choice']['method']=='look' for x in history[-5:])>=3):
        prompt+='\n复查机会：上一阶段你想验证什么？预期和实际回执或画面是否相符？可以更新判断或换一种可验证的做法，由你决定，不必念给观众。'
    prompt+='\n你可写expectation留下预期；最近的预期与实际见：'+json.dumps([(x['choice'].get('expectation'),digest(x)) for x in history[-4:]],ensure_ascii=False)
    prompt+='\n原生act也支持capture(unit为己方工程师,target为当前建筑ID)。'
    notes=root/'搭档现场观察.txt'
    if notes.exists():prompt+='\n来源：场外监督反馈（独立于游戏事件），请与当前现场对照：'+notes.read_text('utf-8-sig')
    prompt+='\n战役工具：garrison(unit 或 units, target=当前可见建筑ID) 会将士兵对建筑作原生普通对象点击。move 到地格只会走到旁边。是否驻入另看建筑状态。order-group 支持同一视野内整队直接行动。repair-bridge 的 params 为 unit 和 target。它只接受现场可见的己方工程师和桥头小屋，调用游戏原生对象交互；是否修好需实际核验。look 可主动切镜头；单位操作后镜头自动跟随该队。guide 由你按需主动使用。'
    prompt+='\n驻军与撤出的工具成对：evacuate(building=当前可见的己方驻军楼ID) 用原生部署键尝试疏散；只对本局实际下过驻军命令的楼可用。目的是否达成看现场。已有计划未变时可省略plan、reflection、expectation，reason一句即可，保留你想说的话。look 的目标参数是 cell。'
    spoken=[{'type':'player_speech','channel':'audience','text':x['choice']['say'],'id':x['step']} for x in history if x['choice'].get('say')]
    plan=next((x['choice']['plan'] for x in reversed(history) if 'plan' in x['choice']),None)
    reads=recall_audit([dict(action=x['choice']['method'],reason=x['choice'].get('reason',''),observation={'results':x['receipt']}) for x in history if x['choice']['method'] in ('guide','recall')],automatic_recommendations=False,read_actions={'guide','recall'})
    previous=history[-1] if history else None
    evidence={}
    if previous:
        dec=previous['choice'];rec=previous['receipt']
        dispatch='not_sent' if rec.get('error') else 'sent' if rec.get('state')=='submitted' or rec.get('event')=='building-confirmed' else 'unknown'
        evidence=align_action(step=previous['step'],before={'frame':previous['before']['frame']},stated=dec.get('expectation'),words=dec.get('say'),receipt=action_receipt(dec['method'],dec['params'],dispatch=dispatch,executed=True if rec.get('event')=='building-confirmed' else None),outcome_clock=None,action_clock=None,next_state={'frame':view['frame'],'unitPositions':digest(previous)[4:7]})
    packet=dict(planning=planning_context(plan,{'frame':view['frame']},'本关游戏简报目标'),speech=review_sources(spoken,len(spoken)-1)[-5:],recent_read=reads['requested_reads'][-1:],last_action=evidence)
    (root/'本地机制回执.json').write_text(json.dumps(dict(sources={m:sys.modules[m].__file__ for m in ('game_adapter','game_director','game_learning','game_placement','game_planning','game_observation','action_receipt','action_outcome')},context=packet),ensure_ascii=False,indent=2),'utf8')
    prompt+='\n'+PLAN_INSTRUCTION+json.dumps(packet,ensure_ascii=False)
    out=root/'本轮选择.json'
    images=decision_images(i+1)
    if not images:
        print('等待完整战场截图',flush=True);time.sleep(.5);continue
    started=time.monotonic()
    if task is None:
        task=TerraTask(root,view['session'],root/'Terra会话.json',web_search=args.guide)
        memory=json.loads(args.memory.read_text('utf-8-sig')) if args.memory else []
        message=prompt+'以下为可选的过往记录，只代表过去；本局现场优先。'+json.dumps(memory,ensure_ascii=False)+' \n这是本局持续会话。已决定的同类单位一次编组，相互独立且已决定的命令可用batch；变化或拒绝后再决定。返回JSON。'
    elif task.key!=view['session']:
        raise RuntimeError('战场已切换，停止为旧对局发出操作')
    else:
        message='本局继续。当前可见游戏状态和图、上一步命令及真实回执如下。只返回下一次决策JSON，维持既有计划，能一次完成的编组或互相独立的订单可合并。'+json.dumps(dict(state=state,last=history[-1]['choice'] if history else None,receipt=history[-1]['receipt'] if history else None,feedback=notes.read_text('utf-8-sig') if notes.exists() else None),ensure_ascii=False)
    last_state=history[-1]['before'] if history else view
    message+='\n本轮可只操作、只说话、两者都做，或继续观察；say留给观众，reason只供自己。monitor 可由现场变化唤醒，可选 durationMs、stopOn 或 units 和目的地cell。只说话可省略method。仅当一句话必须在某个对象可见时才适合播，可在whileVisible列出它的ID。最近决定说给观众的话与实际播放状态、眼下变化：'+json.dumps(dict(speech=[(x['id'],x['text']) for x in spoken[-4:]],playback=(root/'播报状态.json').read_text('utf8') if (root/'播报状态.json').exists() else None,events=changes(last_state,view)),ensure_ascii=False)
    message+='\n可用set-primary，params.building指定己方生产设施ID。哪个设施主要、是否切换由你决定。兵种由兵营生产。请按新兵首次出现的坐标及候选设施核验，单凭提交不能确认切换效果。当前设施与最近出厂观察：'+json.dumps(dict(facilities=[(u['id'],u['type'],u['cell']) for u in factory_candidates(view).values()],exits=[e for row in history[-5:] for e in row.get('factoryExit',[])][-6:]),ensure_ascii=False)
    answer=task.decide(message,images[1::2])
    decision_seconds=round(time.monotonic()-started,2)
    out.write_text(answer,'utf8')
    raw=out.read_text('utf8').strip().removeprefix('```json').removesuffix('```').strip()
    a=json.loads(raw); op=a.get('method') or a.get('tool') or ('speak' if a.get('say') else 'monitor'); a['method']=op;p=a.get('params',{})
    if game('observe').get('session') != view['session']:raise RuntimeError('战场已切换，停止旧指令')
    if a.get('say') and isinstance(a['say'],str) and a['say'].strip():
        voice.submit(i+1,a['say'],view['session'],a.get('whileVisible') or [])
        line={'step':i+1,'at':time.time(),'text':a['say']}
        with (root/'现场原话.jsonl').open('a',encoding='utf8') as f:f.write(json.dumps(line,ensure_ascii=False)+'\n')
        with (root/'现场原话.txt').open('a',encoding='utf8') as f:f.write(f"第{i+1}步　{a['say']}\n")
    if op=='look' and 'cell' not in p and all(k in p for k in ('x','y')):p={'cell':{'x':p['x'],'y':p['y']}}
    if op=='act' and p.get('action')=='repair-bridge':op='repair-bridge';p.pop('action')
    if op not in tools_catalog or not isinstance(p,dict):
        print('Unknown game operation',op,flush=True);continue
    a['params'] = p
    p.pop('sessionId',None)
    if op=='guide' and re.search(r'接口|参数|当前.*工具|method|order-group|\bact\b',str(p.get('question','')),re.I):
        manual=(skill/'SKILL.md').read_text('utf8')
        control=(skill.parents[2]/'docs/AI_CONTROL.md').read_text('utf8')
        receipt={'source':'本机当前工具手册','guide':'\n'.join(line for line in manual.splitlines() if 'order-group --params' in line or 'Unit actions accept' in line or 'attack.target' in line)+'\n' + next((l for l in control.splitlines() if 'Attack uses the native target-action resolver' in l),'')+'\n结合原生点选语义，可尝试 act {"action":"attack","unit":"己方动员兵ID","target":"可见建筑ID"}。进入与否要用现场证据验证。'}
    elif op=='guide':
        g=root/'攻略查阅.txt'
        guide=task.decide('你刚决定查攻略。此轮只用网页搜索查红警2游戏攻略，返回简短答案和实际来源；不操作游戏。问题：'+str(p.get('question','')),[])
        g.write_text(guide,'utf8')
        receipt={'guide':guide,'thread':task.thread}
    elif op in ('act','batch') and ('count' in p or any('count' in o for o in p.get('orders',[]))):
        method,params=production_batch(op,p)
        receipt=game(method,params) if method else params
    elif op=='monitor':receipt=watch(lambda:game('observe'),view,p)
    elif op=='speak':receipt={'event':'speech-only'}
    elif op=='set-primary':receipt=set_primary(game,view,p.get('building') or p.get('unit'))
    elif op=='evacuate':
        target=p.get('building') or p.get('unit')
        building=entity(view,target)
        prior=any(x['choice']['method']=='garrison' and str(x['choice']['params'].get('target'))==str(target) and x['receipt'].get('state')=='submitted' for x in history)
        if prior and building.get('kind')=='building' and building.get('relation')=='self':
            receipt=game('act',dict(action='deploy',unit=str(target)))
        else:receipt={'error':'目标必须是当前可见且本局提交过驻军操作的己方建筑'}
    elif op=='garrison':
        ids=p.get('units') or ([p['unit']] if p.get('unit') else [])
        building=entity(view,p.get('target'))
        if building.get('kind')=='building' and ids and all(entity(view,k).get('kind')=='infantry' and entity(view,k).get('relation')=='self' for k in ids):
            receipt=game('order-group',dict(action='attack',units=ids,target=p['target']))
        else:receipt={'error':'需要当前可见的己方步兵和目标建筑'}
    elif op=='recall':receipt={'memories':store_runtime.recall(view)}
    elif op=='camera-follow':receipt={'viewport':follow(view,p.get('units',[]))}
    elif op=='repair-bridge':
        unit=entity(view,p.get('unit')); hut=entity(view,p.get('target'))
        if unit.get('owner')==view['player'] and unit.get('type') in ('ENGINEER','SENGINEER','YENGINEER') and hut.get('type')=='CABHUT':
            receipt=game('act',{'action':'attack','unit':p['unit'],'target':p['target']})
        else:receipt={'error':'Engineer and bridge hut must both be visible'}
    else: receipt=Placement(None).check(view,p['type'],p['cells']) if op=='check-placement' else game(op,None if op=='observe' else p)
    time.sleep(.35)
    after=game('observe')
    ids=p.get('units') or ([p['unit']] if p.get('unit') else [])
    if ids and op in ('act','order-group','repair-bridge') and not receipt.get('error') and 'session' in after:
        receipt['camera_viewport']=follow(after,ids)
        for _ in range(1):
            time.sleep(1); fresh=game('observe')
            if not fresh.get('session'):break
            if any(pos(fresh,k)!=pos(after,k) for k in ids):receipt['camera_viewport']=follow(fresh,ids)
            after=fresh
    history.append(dict(step=i+1,factoryExit=exit_watch.update(state,a,receipt,after),before=state,terra_thread=task.thread,terra_pid=task.proc.pid,decision_seconds=decision_seconds,choice=a,receipt=receipt,after={k:v for k,v in after.items() if k!='exploration'}))
    with (root/'本局回执.jsonl').open('a',encoding='utf8') as log:log.write(json.dumps(history[-1],ensure_ascii=False)+'\n')

    store_runtime.record('campaign-step',{'step':i+1,'choice':a,'receipt':str(receipt)[:1200]})
    print(i+1,a,flush=True)

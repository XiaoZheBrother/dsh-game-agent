import {test} from 'node:test';
import assert from 'node:assert/strict';
import {indicators,verifySelection} from '../adapters/ra2/player-bars.mjs';
import {preflight,playerOrder} from '../adapters/ra2/player-order.mjs';
import {checkedReply, retireInactiveLink} from '../adapters/ra2/player-link.mjs';
import {randomUUID} from 'node:crypto';
import {spawnSync} from 'node:child_process';
import {mkdtempSync,existsSync,readFileSync,writeFileSync,rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';

test('a stale player binding can be retired only after every owner has exited',async t=>{
  const root=mkdtempSync(join(tmpdir(),'game-link-'));
  t.after(()=>rmSync(root,{recursive:true,force:true}));
  const file=join(root,'.player-writer');
  const pid=spawnSync(process.execPath,['-e','']).pid;
  const writer='.writer-'+randomUUID().replaceAll('-','');
  for(const data of [{writer,pid,helper:process.pid},{writer,pid:process.pid,helper:pid},{writer,pid}]){
    writeFileSync(file,JSON.stringify(data));
    await assert.rejects(retireInactiveLink(root,'writer'));
    assert.deepEqual(JSON.parse(readFileSync(file,'utf8')),data);
  }
  writeFileSync(file,JSON.stringify({writer,pid,helper:pid}));
  await retireInactiveLink(root,'writer');
  assert.equal(existsSync(file),false);
  const ui=join(root,'.player-ui');
  const key=randomUUID();
  for(const data of [{key},{key,pid:process.pid}]){
    writeFileSync(ui,JSON.stringify(data));
    await assert.rejects(retireInactiveLink(root,'ui'));
    assert.ok(existsSync(ui));
  }
  writeFileSync(ui,JSON.stringify({key,pid}));
  await retireInactiveLink(root,'ui');
  assert.equal(existsSync(ui),false);
});

const bounds={x:0,y:0,width:1024,height:768};
const object=(id,x)=>({id,kind:'infantry',type:'sample',relation:'unknown',owner:12,
  screen:{x,y:325},cell:{x:5,y:9},position:{x:1408,y:2432}});
const party=[object('a',100),object('b',180)];
const view={entities:party,frame:10,sessionId:'here',player:0,perspective:'viewport',
  viewport:{width:856,height:736,x:-310,y:-200}};
const spec={frame:8,action:'move',subjects:party,player:0,cell:{x:7,y:13},pageId:8};
const shot=(entries=[])=>{
  const data=Buffer.alloc(bounds.width*bounds.height*3);
  for(const [entity,fill=15] of entries) {
    for(let y=0;y<4;y++)for(let x=0;x<17;x++){
      const c=!y || y===3 || !x || x===16 ? [255,255,255] : x<=fill?[170,20,3]:[14,14,14];
      data.set(c,((y+entity.screen.y-25)*bounds.width+entity.screen.x-8+x)*3);
    }
  }
  return {data,info:{...bounds,channels:3}};
};

test('empty, low-health extra and overlapping evidence cannot authorize a click',()=>{
  const extra=object('c',146),ids=['a','b'];
  assert.equal(verifySelection([],new Map()),false);
  for(const fill of [1,2,3,7]) {
    const marks=indicators(shot([[party[0]],[party[1]],[extra,fill]]),bounds,[...party,extra]);
    assert.equal(marks.size,3);
    assert.equal(verifySelection(ids,marks),false);
  }
  const mark={x:32,y:32,w:17,h:4};
  assert.equal(verifySelection(ids,new Map(ids.map(id=>[id,mark]))),false);
});

test('a changed session, missing member, changed identity or enemy never gains permission',()=>{
  for(const change of [{entities:[]},{sessionId:'new'},{frame:1},{player:9},{targetingPower:'other'},
    {entities:[party[0],{...party[1],type:'changed'}]}]){
    assert.throws(()=>preflight(spec,{...view,...change},'here'));
  }
  const enemy={...party[0],relation:'enemy'};
  assert.throws(()=>preflight({...spec,subjects:[enemy]},{...view,entities:[enemy]},'here'));
});

async function exercise({late=party,extra=false,approved=true,lose=false,withdraw=false,far=false,probe=false,
  cancelAfterClick=false}={}) {
  let count=0,clicks=0,enabled=true,panCount=0;
  const shots=[[],party,late].map(list=>shot(list.map(e=>[e])));
  const page={
    locator:()=>({boundingBox:async()=>bounds,evaluate:async()=>true}),
    mouse:{move:async()=>{},down:async()=>{},up:async()=>{},
      click:async(x,y,opts)=>{if(!opts.button){clicks++;if(cancelAfterClick)enabled=false}}},
    isClosed:()=>false,screenshot:async()=>shots[count++],
  };
  const read=async()=>({...view,entities:lose && panCount?[]:extra?
    [...party,{...object('c',147),kind:typeof extra==='string'?extra:'infantry'}]:party});
  const record=(phase)=>{if(withdraw && phase==='dispatch')enabled=false};
  const result=await playerOrder({page,read,record,live:()=>enabled,pan:async()=>panCount++,
    decode:async shot=>shot,approve:async()=>approved,session:'here'},
    {...spec,...(far?{cell:{x:20,y:25}}:{}),...(probe?{action:'check-control'}:{})});
  return {result,clicks,panCount};
}

test('selection attempt and target click have separate outcomes, with final revalidation',async()=>{
  const ok=await exercise();
  assert.equal(ok.clicks,1);
  assert.equal(ok.result.status,'submitted');
  assert.equal(ok.result.verified,false);
  const cancelled=await exercise({cancelAfterClick:true});
  assert.equal(cancelled.clicks,1);
  assert.equal(cancelled.result.status,'submitted');
  const probe=await exercise({probe:true});
  assert.equal(probe.clicks,0);
  assert.equal(probe.result.status,'observed');
  const bad=await Promise.all([{extra:true,probe:true},{extra:true},{extra:'ship'},{extra:'unknown'},
    {late:[]},{approved:false},
    {withdraw:true},{far:true,lose:true}].map(exercise));
  for(const row of bad) {
    assert.equal(row.clicks,0);
    assert.equal(row.result.status,'not-sent');
  }
  assert.equal(bad.at(-1).panCount,1);
});

test('crossed receipts cannot confirm another order',()=>{
  const req={id:'q',session:'here',params:spec};
  const result={status:'submitted',via:'player-ui',action:'move',requested:['a','b'],selected:['b','a'],
    selectionMatched:true,selectionFrame:11,clickFrame:12,cell:spec.cell};
  const packet={session:'here',pageId:8,id:'q',result};
  assert.equal(checkedReply(req,packet,true).request,'q');
  assert.throws(()=>checkedReply(req,packet,false));
  for(const bad of [{id:'wrong'},{pageId:3},{session:'old'},{result:{...result,clickFrame:5}},
    {result:{...result,cell:{x:1,y:2}}},{result:{...result,selected:['a','c']}}]){
    assert.throws(()=>checkedReply(req,{...packet,...bad},true));
  }
});

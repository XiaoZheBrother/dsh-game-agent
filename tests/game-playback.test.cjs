'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs=require('node:fs');
const os=require('node:os');
const path=require('node:path');
const {createPlayer,eligible}=require('../backend/game-playback.cjs');

function rig(t, hooks={}, overrides={}) {
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'feiyu-playback-'));
  t.after(()=>fs.rmSync(dir,{recursive:true,force:true}));
  const root=name=>path.join(dir,name);
  const state={
    version:2,run:'now',session:'one',frame:12,validUntil:100.55,terminal:false,
    offer:{step:2,session:'one',frame:10,text:'字幕',closing:false,audio:false},...overrides
  };
  const write=(entry=state)=>fs.writeFileSync(root('播放现场.json'),JSON.stringify(entry));
  write();
  const read=(file='播报状态.json')=>JSON.parse(fs.readFileSync(root(file),'utf8'));
  const calls=[];
  const device={
    async prepare(url){calls.push(['prepare',url]);},
    async play(text,began){calls.push(['play',text]);began(100.21);return {began:100.21,status:'subtitle-only'};},
    async discard(){calls.push(['discard']);},...hooks
  };
  const boot=()=>createPlayer(dir,device,()=>100.1);
  return {boot,calls,state,root,read,write};
}
test('cannot promote a different match, a finished scene or an expired lease',t=>{
  const {state}=rig(t);
  assert(eligible(state,100));
  assert(!eligible(state,100.55));
  for(const patch of [{frame:9},{terminal:true},{session:'other'},{run:''},{offer:null}])
    assert(!eligible({...state,...patch},100));
});
test('late decode revalidates new snapshot, discards silently if obsolete',async t=>{
  const r=rig(t,{async prepare(){r.write({...r.state,offer:null});}});
  await r.boot().tick();
  assert.deepEqual(r.calls,[['discard']]);
  assert(!fs.existsSync(r.root('播报状态.json')));
});
test('queue can veto even after decoding, before the DAC starts',async t=>{
  const r=rig(t,{}, {recheck:true});
  const tick=r.boot().tick();
  await new Promise(resolve=>setImmediate(resolve));
  const ticket=r.read('播报预检.json');
  assert.equal(ticket.step,2);
  r.write({...r.state,offer:null});
  await tick;
  assert.deepEqual(r.calls,[['prepare',null],['discard']]);
});
test('two overlapping polls plus reconnect consume a validated line exactly once',async t=>{
  const r=rig(t,{}, {recheck:true});
  const p=r.boot();
  const run=Promise.all([p.tick(),p.tick()]);
  await new Promise(resolve=>setImmediate(resolve));
  r.write({...r.state,ticket:r.read('播报预检.json').ticket,frame:13});
  await run;
  await r.boot().tick();
  assert.equal(r.read().status,'subtitle-only');
  assert.equal(r.read('播报回执.jsonl').started,100.21);
  assert.deepEqual(r.calls,[['prepare',null],['play','字幕'],['discard']]);
});
test('reconnect seals an incomplete claim, never retries the interrupted line',async t=>{
  const r=rig(t);
  fs.writeFileSync(r.root('播报状态.json'),JSON.stringify({...r.state.offer,run:r.state.run,status:'playing',started:99.86}));
  await r.boot().tick();
  await r.boot().tick();
  assert.equal(r.read().status,'interrupted');
  assert.equal(r.read('播报回执.jsonl').reason,'player-reconnected');
  assert.deepEqual(r.calls,[]);
  r.write({...r.state,offer:{...r.state.offer,step:3}});
  await r.boot().tick();
  assert.equal(r.read().step,3);
});
test('device failure never reports success and late playing callback cannot overwrite it',async t=>{
  let cb;
  const r=rig(t,{async play(text,began){cb=began;throw Error('speaker blocked');}});
  const player=r.boot();
  await assert.rejects(player.tick(),/speaker blocked/);
  cb(104);
  assert.equal(r.read().status,'interrupted');
  assert.equal(player.busy,false);
});
test('actual bytes, play and final receipts use one device clock',async t=>{
  let late;
  const r=rig(t,{async prepare(url){assert.equal(url,'data:audio/mpeg;base64,YQ==');},
    async play(text,start){late=start;assert.equal(r.read().status,'starting');start(100.20);
      assert.equal(r.read().status,'playing');return {status:'played',began:100.20};}});
  fs.mkdirSync(r.root('现场配音'));fs.writeFileSync(r.root('现场配音/2.mp3'),'a');
  r.write({...r.state,offer:{...r.state.offer,audio:true}});
  await r.boot().tick();
  late(200);
  assert.equal(r.read().started,100.20);
  assert.equal(r.read().status,'played');
});
test('a sharing violation after actual play is retried as a receipt, never another play',async t=>{
  const r=rig(t);
  const player=r.boot();
  const rename=fs.renameSync;
  let denied=9;
  t.mock.method(fs,'renameSync',(from,to)=>{
    if (to===r.root('播报状态.json') && JSON.parse(fs.readFileSync(from,'utf8')).status==='subtitle-only' && denied-->0)
      throw Object.assign(Error('lock'),{code:'EPERM'});
    return rename(from,to);
  });
  await assert.rejects(player.tick(),/lock/);
  assert.equal(player.busy,true);
  await player.tick();
  await player.tick();
  assert.equal(player.busy,false);
  assert.equal(r.read().status,'subtitle-only');
  assert.equal(r.read('播报回执.jsonl').status,'subtitle-only');
  assert.equal(r.calls.filter(([name])=>name==='play').length,1);
});
test('ambiguous final append is reconciled with exactly one journal entry',async t=>{
  const r=rig(t);
  const p=r.boot(),append=fs.appendFileSync;
  let lost=true;
  t.mock.method(fs,'appendFileSync',(dest,data)=>{
    append(dest,data);
    if(lost){lost=false;throw Error('post-write failure');}
  });
  await assert.rejects(p.tick(),/post-write/);
  await p.tick();
  assert.equal(r.read('播报回执.jsonl').step,2);
  assert.equal(r.read().status,'subtitle-only');
  assert.equal(r.calls.filter(([name])=>name==='play').length,1);
});
test('reconnect honors the terminal history even if the older state file still says playing',async t=>{
  const r=rig(t);
  const before={...r.state.offer,run:'now',status:'playing',started:100};
  fs.writeFileSync(r.root('播报状态.json'),JSON.stringify(before));
  fs.writeFileSync(r.root('播报回执.jsonl'),JSON.stringify({...before,status:'played'})+'\n');
  await r.boot().tick();
  assert.equal(r.read().status,'played');
  assert.equal(r.read('播报回执.jsonl').status,'played');
  assert.deepEqual(r.calls,[]);
});

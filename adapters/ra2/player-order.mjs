// Run only in a recorder which owns a single, dedicated game view.
// No guest memory, synthetic ownership, forced attacks or author-supplied pixel clicks.
import { setTimeout as wait } from 'node:timers/promises';
import { indicators, verifySelection } from './player-bars.mjs';

const visible=(v,id)=>v.entities.find(e=>e.id===id);
const same=(a,b)=>a && b && ['id','kind','owner','type','relation'].every(k=>
  (k==='relation'?(a[k]??'unknown'):a[k])===b[k]);
const camera=v=>JSON.stringify(v.viewport);
const near=(a,b,tol)=>Math.abs(a.x-b.x)<=tol && Math.abs(a.y-b.y)<=tol;
const mobile=e=>['infantry','vehicle','aircraft'].includes(e.kind);
const assert=(ok,reason)=>{if(!ok)throw Error(reason)};

export function preflight(spec,v,session) {
  assert(v.sessionId===session && v.perspective==='viewport' && Number.isInteger(v.player)
    && v.player===spec.player && v.frame>=spec.frame && !v.targetingPower, 'player view changed');
  const group=spec.subjects;
  assert(group.length>0 && group.length<=64 && new Set(group.map(e=>e.id)).size===group.length,
    'invalid group');
  assert(['attack','move','check-control'].includes(spec.action),'invalid action');
  if (spec.action==='attack') {
    assert(same(visible(v,spec.target.id),spec.target) && !group.some(e=>e.id===spec.target.id),
      'visible target changed');
  } else if (spec.action==='move') {
    assert([spec.cell.x,spec.cell.y].every(n=>Number.isInteger(n) && n>=0 && n<=511),'invalid cell');
  }
  for (const subject of group) {
    const e=visible(v,subject.id);
    assert(mobile(subject) && (subject.owner===v.player ? subject.relation==='self'
      : ['unknown','ally'].includes(subject.relation)), 'ineligible subject');
    assert(same(e,subject) && e.screen && !(e.health<=0),'subject no longer selectable in view');
  }
  return group.map(o=>visible(v,o.id)).filter(Boolean);
}

// Project a map cell from the nearest *observed* ground level in the current viewport.
export function project(v,cell,fallback) {
  const d=e=>Math.abs(e.cell.x-cell.x)+Math.abs(e.cell.y-cell.y);
  const close=v.entities.filter(e=>e.position && e.cell && e.screen && e.kind!=='aircraft')
    .sort((a,b)=>d(a)-d(b))[0];
  const elevation=close?Math.floor(15*(close.position.x+close.position.y)/256)
    -v.viewport.y-close.screen.y:fallback;
  assert(Number.isFinite(elevation),'no observed ground reference');
  return {x:30*(cell.x-cell.y)-v.viewport.x,y:15*(cell.x+cell.y+1)-v.viewport.y-elevation,
    elevation,reference:close?.id};
}

function rectangle(group) {
  const xs=group.map(e=>e.screen.x),ys=group.map(e=>e.screen.y);
  return [{x:Math.min(...xs)-9,y:Math.min(...ys)-10},{x:Math.max(...xs)+9,y:Math.max(...ys)+8}];
}
const inside=(p,v)=>p.x>=14 && p.x<=v.viewport.width-15 && p.y>=36 && p.y<=v.viewport.height-13;

export async function playerOrder({page,read,decode,session,pan,live,record,approve},spec) {
  const ids=spec.subjects.map(e=>e.id);
  const result={via:'player-ui',requested:ids,selected:[],verified:false,action:spec.action};
  let issued=false, held=false, last=spec.frame;
  const guard=()=>assert(live() && !page.isClosed(),'selection withdrawn or expired');
  const state=async()=>{
    guard();
    const v=await read();
    guard();
    assert(v.frame>=last,'stale UI observation');
    last=v.frame;
    return v;
  };
  try {
    const canvas=page.locator('#screen');
    const box=await canvas.boundingBox({timeout:1000});
    assert(box && box.width>0 && box.height>0,'missing game canvas');
    const coords=pt=>[box.x+pt.x*box.width/1024,box.y+pt.y*box.height/768];
    const mouse=page.mouse;
    const safe=async(points)=>{
      guard();
      const ok=await canvas.evaluate((el,{points,b})=>{
        const r=el.getBoundingClientRect();
        return !document.pointerLockElement && !el.dataset.shellPage
          && ['x','y','width','height'].every(k=>Math.abs(r[k]-b[k])<1)
          && points.every(([x,y])=>document.elementFromPoint(x,y)===el);
      },{points:points.map(coords),b:box},{timeout:1000});
      guard();
      assert(ok,'game surface changed or covered');
    };
    const park={x:490,y:237};
    const point=async pt=>{guard();await mouse.move(...coords(pt))};
    const up=async()=>{await mouse.up();held=false};
    const marks=async()=>{
      const before=await state();
      const png=await page.screenshot({type:'png',timeout:2600,scale:'css',
        style:'#fish-live-caption { visibility:hidden !important }'});
      const v=await state();
      const raster=await decode(png);
      const bars=indicators(raster,box,v.entities);
      const prior=indicators(raster,box,before.entities);
      preflight(spec,before,session);
      preflight(spec,v,session);
      assert(camera(before)===camera(v),'viewport changed around raster');
      return {before,v,bars,prior,png};
    };
    let v=await state();
    let group=preflight(spec,v,session);
    await safe([park]);
    const targetPoint=view=>{
      if(spec.action==='move')return project(view,spec.cell);
      const e=visible(view,spec.target.id);
      return {x:e.screen.x,y:e.screen.y-(e.kind==='building'?22:10)};
    };
    const hasGoal=spec.action!=='check-control';
    // First fit both the subjects and destination on one screen. A camera move
    // after selection can erase the only visible proof of which units are active.
    if (!rectangle(group).every(pt=>inside(pt,v)) || (hasGoal && !inside(targetPoint(v),v))) {
      const cells=group.map(e=>e.cell);
      if(hasGoal)cells.push(spec.cell ?? visible(v,spec.target.id).cell);
      const mid=k=>{
        const values=cells.map(c=>c[k]);
        return (Math.min(...values)+Math.max(...values))/2;
      };
      const x=mid('x'),y=mid('y');
      const center={x:Math.round(x),y:Math.round(y)};
      const px=cells.map(c=>30*(c.x-c.y)),py=cells.map(c=>15*(c.x+c.y));
      assert(Math.max(...px)-Math.min(...px)<=v.viewport.width-52 &&
        Math.max(...py)-Math.min(...py)<=v.viewport.height-68,'group and target too far for one verified view');
      await pan(center);
      result.panned=true;
      v=await state();preflight(spec,v,session);
    }
    if(hasGoal)assert(inside(targetPoint(v),v),'destination outside the shared view');
    // Clear prior selections. An old bar or hover tooltip is not a positive observation.
    await point(park);await wait(65);guard();
    await mouse.click(...coords(park),{button:'right',delay:58});
    await wait(135);
    const clean=await marks();
    v=clean.v;
    group=preflight(spec,v,session);
    assert(!clean.bars.size && !clean.prior.size,'selection not clear before drag');
    const [a,b]=rectangle(group);
    assert(inside(a,v) && inside(b,v),'selection outside playable viewport');
    // A weak, occluded or depleted bar from a bystander must not be mistaken for an empty tile.
    const clearOfOthers=view=>!view.entities.some(e=>e.kind!=='building' && e.screen && !ids.includes(e.id)
      && e.screen.x>=a.x-3 && e.screen.x<=b.x+3 && e.screen.y>=a.y-3 && e.screen.y<=b.y+3);
    const unambiguous=proof=>[v,proof.before,proof.v].every(clearOfOthers) &&
      verifySelection(ids,proof.bars) && verifySelection(ids,proof.prior);
    const clearAtStart=clearOfOthers(v);
    await safe([a,b]);
    await point(a);await wait(80);guard();
    await mouse.down();held=true;
    await wait(50);guard();
    await mouse.move(...coords(b),{steps:12});await wait(90);
    await up();
    await wait(115);await point(park);await wait(175);
    const proof=await marks();
    assert(camera(v)===camera(proof.v),'viewport moved during selection');
    v=proof.v;
    preflight(spec,v,session);
    result.selected=[...proof.bars.keys()];
    result.selectionFrame=v.frame;
    result.selectionMatched=clearAtStart && unambiguous(proof);
    result.cells=ids.map(id=>[id,visible(v,id).cell]);
    record('selection',result,proof.png);
    assert(result.selectionMatched,'missing, ambiguous or additional selection; no target click');
    if(!hasGoal) return {...result,status:'observed',frame:v.frame};
    const p=targetPoint(v);
    assert(inside(p,v),'destination outside playable viewport');
    await safe([p]);
    await point(p);await wait(60);
    const final=await marks();
    assert(camera(v)===camera(final.v) && unambiguous(final),'selection changed before click');
    assert(near(p,targetPoint(final.v),5),'target moved before click');
    assert(await approve(final.v.frame),'condition or selection no longer holds');
    await safe([p]);
    const commit=await state();
    preflight(spec,commit,session);
    assert(camera(v)===camera(commit) && near(p,targetPoint(commit),5),'scene changed before click');
    Object.assign(result,{click:p,clickFrame:commit.frame,frame:commit.frame,cell:spec.cell,target:spec.target?.id});
    record('dispatch',result);
    guard();
    issued=true;
    await mouse.click(...coords(p),{delay:65});
    await wait(80);
    // Cursor housekeeping cannot turn an acknowledged click into an unknown order.
    if(live())await point(park).catch(()=>{ result.cursorParked=false });
    return {...result,status:'submitted'};
  } catch(e) {
    return {...result,status:issued?'unknown':'not-sent',reason:e.message};
  } finally {
    if(held) await page.mouse.up().catch(()=>{});
  }
}

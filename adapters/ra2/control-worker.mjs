// One native client per match. The Python reader observes independently.
import { createInterface } from 'node:readline';
import { pathToFileURL } from 'node:url';
import { dirname, resolve } from 'node:path';
import { isDeepStrictEqual } from 'node:util';
import { appendFileSync, existsSync, readFileSync } from 'node:fs';
import { submitPlayerOrder, retireInactiveLink } from './player-link.mjs';

const [scripts, channel, port, journal, permit] = process.argv.slice(2);
const load = name => import(pathToFileURL(resolve(scripts, name + '.ts')).href);
const [{ ControlClient }, { orderGroup }, { batch }, { placeBuilding }] =
  await Promise.all(['client','orderGroup','batch','placeBuilding'].map(load));
const client = new ControlClient(Number(port), channel);
const send = client.request.bind(client);
let busy = null;
let refused = false;
let session = '';
let req = null;
let settled = [];
let reviewed = null;
let denied = false;
const parentPid = process.ppid;
let closed = false;
process.stdin.on('end', () => {closed=true});
function canWrite() {
  if (req?.id && existsSync(permit + '.' + req.id + '.cancel')) return false;
  if (req?.deadline != null && (!Number.isFinite(req.deadline) || Date.now() >= req.deadline)) return false;
  if (closed || process.ppid !== parentPid || process.stdin.readableEnded || !permit || !existsSync(permit)) return false;
  try {
    process.kill(parentPid, 0);
    return true;
  } catch {
    return false;
  }
}
const log = obj => appendFileSync(journal, JSON.stringify({at: Date.now()/1000, ...obj})+'\n', {flush:true});
const safe = item => {
  const { observation, ...data } = item;
  return data;
};
client.request = async function (method, params) {
  if (method === 'command') {
    if (!canWrite()) throw new Error(req.deadline != null && Date.now() >= req.deadline ? 'expired' : 'controller stopped');
    if (busy || params.sessionId !== session) throw new Error('Pending or foreign request');
    if (req.reviewOrder) {
      const { sessionId, observedFrame, commandId, ...actual } = params;
      if (reviewed === null || reviewed !== observedFrame || !commandId ||
          sessionId !== req.session || !isDeepStrictEqual(actual, req.params)) {
        denied = true;
        throw new Error('No matching reviewed order');
      }
      reviewed = null;
    }
    refused = false;
    log({phase:'send', request:req.id, params});
    if (!canWrite()) {
      log({phase:'settled', request:req.id, commandId:params.commandId, result:{state:'not-sent'}});
      throw new Error('controller stopped');
    }
    busy = params;
  }
  let result;
  try {
    const read = async () => {
      const value = await send(method, params);
      if (method === 'observe' && req.reviewOrder) {
        // Review every intermediate observation, including ControlClient.command's
        // last read. A transient loss of control cannot be reversed by a later read.
        if (req.method !== 'order-group' || !Number.isInteger(value?.frame) ||
            value.sessionId !== session || !(await approve(value))) {
          denied = true;
          throw new Error('Native observation failed delegation review');
        }
        reviewed = value.frame;
      }
      if (method === 'commandStatus' &&
          ((value?.commandId !== undefined && value.commandId !== params.commandId) ||
           (value?.sessionId !== undefined && value.sessionId !== params.sessionId))) {
        throw new Error('Foreign receipt');
      }
      return value;
    };
    result = await read();
    // Native control has a single pending slot. Poll *only its original ID*
    // within the client's 100 ms idle interval. Never re-send the command.
    // Slow or stopped games fall back to the normal client deadline.
    if (method === 'commandStatus' && busy?.commandId === params.commandId) {
      const until = performance.now() + 96;
      while (result?.state === 'pending' && performance.now() < until) {
        await new Promise(resolve => setTimeout(resolve, 8));
        result = await read();
      }
    }
  } catch (error) {
    if (method === 'command' && [200,422].includes(error.status)) refused=true;
    throw error;
  }
  if (method === 'commandStatus' && busy && busy.commandId === params.commandId &&
      refused && result.state==='unknown') {
    log({phase:'settled', request:req.id, commandId:params.commandId, result:{state:'rejected',nativeReceipt:'unknown',reply:'refused'}});
    settled.push({id:params.commandId,action:busy.action,state:'rejected'});
    busy=null;
  }
  if (method === 'commandStatus' && busy && busy.commandId === params.commandId &&
      ['submitted','rejected','queue-full'].includes(result.state)) {
    log({phase:'settled', request:req.id, commandId:params.commandId, result});
    settled.push({id:params.commandId,action:busy.action,state:result.state});
    busy = null;
  }
  return result;
};

async function perform(action, p, emit) {
  if (action === 'player-order') return submitPlayerOrder({req,channel,permit,client,canWrite,approve});
  const args = {...p, sessionId:session};
  if (action === 'pan') {
    const receipt = await client.command('camera', p, session);
    return {...receipt, status:'submitted', settledView:false};
  }
  if (action === 'look') {
    const result = await client.look(p, session);
    return {status:'confirmed', viewport:result.viewport, frame:result.frame};
  }
  if (action === 'order-group') {
    const receipt = await orderGroup(client, args, emit);
    return {status:'submitted', ...receipt};
  }
  if (action === 'batch') {
    const result = await batch(client,args);
    return {status:result.state === 'submitted' ? 'submitted':'partial', ...result};
  }
  if (action === 'place-building') {
    const events=[];
    await placeBuilding(client,args,e=>{events.push(e.event);emit(e)});
    return {status:events.includes('building-confirmed')?'confirmed':'rejected'};
  }
  if (action !== 'act') throw new Error('Unknown operation');
  const { action: name, ...other } = p;
  const receipt = await client.command(name,other,session);
  return {status:'submitted',...receipt};
}
const reply = value => process.stdout.write(JSON.stringify(value)+'\n');
const input=createInterface({input:process.stdin,crlfDelay:Infinity})[Symbol.asyncIterator]();
async function approve(reviewFrame) {
  if(!canWrite())return false;
  reply({id:req.id,reviewFrame});
  const line=await input.next();
  if(line.done)return false;
  const validation=JSON.parse(line.value);
  return validation.id===req.id && validation.approved===true && canWrite();
}
const route=resolve(dirname(permit),'.player-ui');
if(process.env.DSH_RA2_PLAYER_UI==='1' && existsSync(route) &&
    JSON.parse(readFileSync(route,'utf8')).channel===channel) {
  await retireInactiveLink(dirname(permit),'writer');
}
reply({ready:true});
for await (const line of input) {
  const events=[];
  settled=[];
  reviewed=null;
  denied=false;
  let result;
  try {
    req=JSON.parse(line);
    if (!req.session || (session && session !== req.session)) throw new Error('Foreign session');
    session = req.session;
    if (busy) throw new Error('Unresolved command');
    result = await perform(req.method,req.params,e=>events.push(safe(e)));
  } catch (err) {
    const partial=events.some(e=>e.event==='building-confirmed')||settled.some(c=>c.state==='submitted');
    const stopped = !busy && !settled.length && (denied || !canWrite());
    result={status:partial?'partial':stopped?'not-sent':'rejected', reason:String(err.message).slice(0,420)};
  }
  // If the transport failed at the write boundary only inspect its original ID.
  if (busy) {
    const id=busy.commandId;
    try {
      const r = await client.request('commandStatus', busy);
      if (!busy) result = {status:r.state==='submitted'?'partial':'rejected', recovered:r,commandId:id};
    } catch {}
    if (busy) result={status:'unknown',commandId:id,reason:'Inspect original receipt before any further action'};
  }
  if(result.status==='rejected' && settled.some(c=>c.state==='submitted')) result.status='partial';
  reply({id:req.id,result:{...result,events,settled}});
}

// One opt-in local IPC endpoint per *dedicated* game page. No public HTTP listener.
// A request can ask only for selection by ID, movement or a visible target.
// Only the existing single writer talks to the native command slot, including pans.
import { randomUUID } from 'node:crypto';
import { appendFileSync,existsSync,lstatSync,readFileSync,renameSync,unlinkSync,writeFileSync } from 'node:fs';
import { createServer,createConnection } from 'node:net';
import { tmpdir } from 'node:os';
import { join,basename,dirname } from 'node:path';
import { createInterface } from 'node:readline';
import { once } from 'node:events';
import { playerOrder } from './player-order.mjs';

const uuid=/^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/;
const endpoint=key=>process.platform==='win32' ? '\\\\.\\pipe\\player-'+key : join(tmpdir(),'player-'+key+'.sock');
const send=(s,value)=>s.write(JSON.stringify(value)+'\n');
const receive=async it=>{
  const line=await it.next();
  if(line.done || line.value.length>32768)throw Error('player UI closed');
  return JSON.parse(line.value);
};
const lines=s=>createInterface({input:s,crlfDelay:Infinity})[Symbol.asyncIterator]();
const pages=new WeakSet();

// A crash may leave an exclusive marker. Never take it from a live owner,
// an unidentifiable earlier build or a recorder whose endpoint still answers.
function gone(pid) {
  if(!Number.isInteger(pid) || pid<=0 || pid>0x7fffffff)return false;
  try { process.kill(pid,0); return false; }
  catch(e) { return e.code==='ESRCH'; }
}
async function unreachable(key) {
  const socket=createConnection(endpoint(key));
  try {
    return await new Promise(resolve=>{
      socket.setTimeout(1500,()=>resolve(false));
      socket.once('connect',()=>resolve(false));
      socket.once('error',e=>resolve(['ENOENT','ECONNREFUSED'].includes(e.code)));
    });
  } finally { socket.destroy(); }
}
export async function retireInactiveLink(root,kind) {
  if(!['ui','writer'].includes(kind))throw Error('Unknown player binding');
  const path=join(root,'.player-'+kind), guard=path+'.checking';
  if(!existsSync(path))return;
  writeFileSync(guard,String(process.pid),{flag:'wx',mode:0o600});
  try {
    if(!existsSync(path))return;
    const stat=lstatSync(path);
    if(!stat.isFile() || stat.size>4096)throw Error('Invalid player binding');
    const original=readFileSync(path,'utf8'), old=JSON.parse(original);
    if(!gone(old.pid) || (kind==='writer'
        ? !/^\.writer-[\da-f]{32}$/.test(old.writer) || !gone(old.helper)
        : !uuid.test(old.key) || !(await unreachable(old.key))) ||
        readFileSync(path,'utf8')!==original) {
      throw Error('Active or unverified player binding. Inspect the original session before resuming.');
    }
    renameSync(path,path+'.retired-'+randomUUID());
  } finally { unlinkSync(guard); }
}

export function checkedReply(req,message,reviewed) {
  const spec=req.params, value=message.result;
  const ids=spec.subjects.map(s=>s.id);
  const exact=list=>Array.isArray(list) && list.length===ids.length && ids.every(id=>list.includes(id));
  if(message.id!==req.id || message.session!==req.session || message.pageId!==spec.pageId ||
    value?.via!=='player-ui' || value.action!==spec.action || !exact(value.requested) ||
    !['submitted','observed','not-sent','unknown'].includes(value.status))throw Error('foreign UI receipt');
  if(value.status==='submitted' || value.status==='observed') {
    if(!exact(value.selected) || value.selectionMatched!==true ||
      !Number.isSafeInteger(value.selectionFrame) || value.selectionFrame<spec.frame)
      throw Error('selection evidence mismatch');
    const probe=spec.action==='check-control';
    if(probe ? value.status!=='observed' || value.clickFrame!=null :
      !reviewed || value.status!=='submitted' || !Number.isSafeInteger(value.clickFrame) ||
      value.clickFrame<value.selectionFrame || value.target!==spec.target?.id ||
      value.cell?.x!==spec.cell?.x || value.cell?.y!==spec.cell?.y)throw Error('order evidence mismatch');
  }
  return {...value,request:req.id};
}

export async function attachPlayerHost({page,channel,session,pageId,root,query,decode}) {
  if(!session || pageId==null || !channel || !page || page.isClosed() || pages.has(page))throw Error('missing dedicated page');
  const route=join(root,'.player-ui'), key=randomUUID();
  const handled=new Set(), connections=new Set();
  const address=page.url();
  const read=async()=>{
    const t=await query('ui.status');
    if(t.pageId!==pageId || !t.runtime?.battlefield?.ready ||
      t.runtime.battlefield.sessionId!==session || t.runtime.phase!=='running')throw Error('different player page');
    const v=await query('observe');
    if(v.sessionId!==session)throw Error('different game session');
    return v;
  };
  let active=false,stopped=false;
  async function serve(socket) {
    const it=lines(socket);
    const {token,id,writer,spec,deadline,match,room,pid,helper}=await receive(it);
    if(stopped || active || handled.has(id) || token!==key || !uuid.test(id) ||
      !/^\.writer-[\da-f]{32}$/.test(writer) || match!==session || room!==channel ||
      spec.pageId!==pageId || !Number.isFinite(deadline)) throw Error('unbound UI request');
    const permit=join(root,writer);
    const live=()=>{
      try {
        if(stopped || socket.destroyed || page.url()!==address || Date.now()>=deadline ||
          !existsSync(permit) || existsSync(permit+'.'+id+'.cancel'))return false;
        const key=JSON.parse(readFileSync(join(root,'.player-writer'),'utf8'));
        if(key.writer!==writer || key.pid!==pid || key.helper!==helper)return false;
        process.kill(pid,0);
        process.kill(helper,0);
        return true;
      } catch {return false}
    };
    if(!live())throw Error('inactive UI request');
    handled.add(id);
    active=true;
    const record=(phase,data,image)=>{
      const file=image ? 'selection-'+id+'.png' : undefined;
      if(file)writeFileSync(join(root,file),image,{flag:'wx'});
      appendFileSync(join(root,'player-ui.jsonl'),JSON.stringify({
        at:Date.now()/1000,phase,request:id,session,file,...data
      })+'\n',{flush:true});
    };
    try {
      const pan=async cell=>{
        if(!live())throw Error('withdrawn');
        send(socket,{id,pan:cell});
        const answer=await receive(it);
        if(answer.id!==id || !answer.ready)throw Error('camera not settled');
      };
      const approve=async reviewFrame=>{
        if(!live())return false;
        send(socket,{id,reviewFrame});
        const answer=await receive(it);
        return answer.id===id && answer.ready===true && live();
      };
      const result=await playerOrder({page,session,read,decode,live,pan,record,approve},spec);
      record('settled',result);
      send(socket,{id,session,pageId,result});
    } finally {active=false}
  }
  const server=createServer(socket=>{
    connections.add(socket);
    socket.once('close',()=>connections.delete(socket));
    socket.on('error',()=>socket.destroy());
    socket.setTimeout(19000,()=>socket.destroy());
    serve(socket).catch(()=>socket.destroy()).finally(()=>socket.end());
  });
  pages.add(page);
  try {
    server.listen(endpoint(key));
    await once(server,'listening');
    if(page.isClosed() || page.url()!==address)throw Error('recorder navigated');
    await read();
    await retireInactiveLink(root,'ui');
    if(page.isClosed() || page.url()!==address)throw Error('recorder navigated');
    writeFileSync(route,JSON.stringify({key,channel,session,pageId,pid:process.pid}),{flag:'wx',mode:0o600});
  } catch(e) {pages.delete(page);server.close();throw e}
  const close=()=>{
    if(stopped)return;
    stopped=true;
    pages.delete(page);
    for (const c of connections)c.destroy();
    server.close();
    if(existsSync(route) && JSON.parse(readFileSync(route,'utf8')).key===key)unlinkSync(route);
  };
  page.once('close',close);
  page.once('crash',close);
  page.on('framenavigated',frame=>{if(frame===page.mainFrame())close()});
  return close;
}

export async function submitPlayerOrder({req,channel,permit,canWrite,client,approve}) {
  const {key,session,pageId,channel:room}=JSON.parse(readFileSync(join(dirname(permit),'.player-ui'),'utf8'));
  if(process.env.DSH_RA2_PLAYER_UI!=='1' || !uuid.test(key) || !canWrite() ||
    req.session!==session || channel!==room || req.params.pageId!==pageId) throw Error('player UI unbound');
  const socket=createConnection(endpoint(key));
  socket.on('error',()=>socket.destroy());
  socket.setTimeout(18000,()=>socket.destroy());
  let started=false;
  try {
    await once(socket,'connect');
    if(!canWrite())throw Error('player selection cancelled');
    const it=lines(socket);
    const deadline=Math.min(req.deadline??Infinity,Date.now()+17000);
    started=true;
    send(socket,{token:key,id:req.id,match:session,room,writer:basename(permit),spec:req.params,deadline,
      pid:process.ppid,helper:process.pid});
    let reviewed=false,approved=false,focused=false;
    for (;;) {
      const message=await receive(it);
      if(message.id!==req.id)throw Error('foreign UI receipt');
      if(message.result)return checkedReply(req,message,approved);
      if(reviewed || !canWrite())throw Error('stale player request');
      if(Number.isSafeInteger(message.reviewFrame)) {
        reviewed=true;
        approved=await approve(message.reviewFrame);
        send(socket,{id:req.id,ready:approved});
        continue;
      }
      if(!message.pan || focused)throw Error('unexpected camera request');
      focused=true;
      await client.look({cell:message.pan},session);
      send(socket,{id:req.id,ready:canWrite()});
    }
  } catch(e) {
    // Never resubmit on a broken reply. The target click may already have happened.
    return {via:'player-ui',request:req.id,status:started?'unknown':'not-sent',reason:e.message};
  } finally {socket.destroy()}
}

// Entry point for other dedicated recorders. The owner supplies an already-bound
// page and a PNG decoder, never a second command client.
export async function connectPlayerPage({page,root,channel,session,pageId,port,decode}) {
  if(!/^[A-Za-z0-9_-]{1,40}$/.test(channel) || !Number.isInteger(port) || port<1 || port>65535)
    throw Error('invalid game channel');
  const endpoint='http://127.0.0.1:'+port+'/channels/'+channel+'/request';
  const query=async method=>{
    if(method!=='observe' && method!=='ui.status')throw Error('read-only host');
    const id=randomUUID();
    const response=await fetch(endpoint,{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({method,id,params:{}}),signal:AbortSignal.timeout(3500)});
    const answer=await response.json();
    if(!response.ok || answer.id!==id || answer.error || !answer.result)throw Error('recorder observation unavailable');
    return answer.result;
  };
  return attachPlayerHost({page,root,channel,session,pageId,decode,query});
}

// Local player for Narration v2. Decode first, then check the current offer
// again, as close to actual play() as possible. No access to game controls.
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const {randomUUID} = require('node:crypto');
const {setTimeout: delay} = require('node:timers/promises');

function eligible(state, now) {
  const offer = state?.offer;
  return state?.version === 2 && !!state.run && !!state.session &&
    Number.isFinite(state.validUntil) && now < state.validUntil &&
    Number.isSafeInteger(offer?.step) && offer.step > 0 &&
    typeof offer.text === 'string' && offer.session === state.session &&
    state.frame >= offer.frame && Boolean(offer.closing) === Boolean(state.terminal);
}

function createPlayer(root, device, now = () => Date.now()/1000) {
  const file = name => path.join(root,name);
  const latest = () => {
    try { return JSON.parse(fs.readFileSync(file('播放现场.json'),'utf8')); }
    catch { return null; }
  };
  const done = new Set();
  const ack = file('播报状态.json');
  const history = file('播报回执.jsonl');
  function atomicWrite(dest, data) {
    const tmp = file('.voice-' + randomUUID() + '.tmp');
    fs.writeFileSync(tmp, JSON.stringify(data));
    // On Windows a simultaneous reader can briefly deny rename. This is the
    // isolated recorder, never the game writer. Retry only the file replace.
    for (let attempt=0;;attempt++) {
      try {fs.renameSync(tmp,dest);return;}
      catch(e) {
        if (attempt>=6 || !['EPERM','EACCES','EBUSY'].includes(e.code)) throw e;
        Atomics.wait(new Int32Array(new SharedArrayBuffer(4)),0,0,5);
      }
    }
  }
  const journal=new Map();
  let pending=null;
  const identity=r=>r.run+'/'+r.step;
  function loadHistory() {
    if (!fs.existsSync(history)) return;
    const rows=fs.readFileSync(history,'utf8').split('\n');
    if (rows.at(-1)) fs.appendFileSync(history,'\n');
    for (const row of rows) {
      if (!row.trim()) continue;
      let parsed;
      try { parsed=JSON.parse(row); } catch { continue; }
      if (parsed?.run) {
        const id=identity(parsed);
        done.add(id);journal.set(id,parsed);
      }
    }
  }
  loadHistory();
  function flushFinal() {
    if (!pending) return;
    const {record}=pending,id=identity(record);
    // On an ambiguous append, inspect the existing ledger first. The next
    // tick retries only missing persistence, never a physical playback.
    if (pending.checkAppend) loadHistory();
    if (!journal.has(id)) {
      pending.checkAppend=true;
      fs.appendFileSync(history,JSON.stringify(record)+'\n');
      journal.set(id,record);
    }
    pending.checkAppend=false;
    atomicWrite(ack,journal.get(id));
    pending=null;
  }
  function receipt(record,final) {
    if (!final) {atomicWrite(ack,record);return;}
    pending={record,checkAppend:false};
    flushFinal();
  }
  // A reconnect after a claim cannot safely replay that line, even without an end event.
  if (fs.existsSync(ack)) {
    const previous = JSON.parse(fs.readFileSync(ack,'utf8'));
    if (previous.run) {
      const id=previous.run + '/' + previous.step;
      if (['starting','playing'].includes(previous.status)) {
        receipt(journal.get(id)??{...previous,status:'interrupted',reason:'player-reconnected',at:now()},true);
      }
      done.add(id);
    }
  }
  let busy = false;
  async function tick() {
    if (busy) return;
    flushFinal();
    const state = latest();
    if (!eligible(state, now())) return;
    const job = state.offer;
    const id = state.run + '/' + job.step;
    if (done.has(id)) return;
    let began = null;
    let claimed = false;
    busy = true;
    const report = (status, final = false) => {
      const record = {...job,run:state.run,started:began,status,at:now()};
      receipt(record,final);
    };
    const same = check => eligible(check,now()) && check.run === state.run &&
      check.session===state.session && check.offer.step===job.step &&
      check.offer.text===job.text && check.frame>=state.frame;
    try {
      const url = job.audio ? 'data:audio/mpeg;base64,' + fs.readFileSync(
        path.join(root,'现场配音',job.step+'.mp3')).toString('base64') : null;
      await device.prepare(url);
      let check = latest();
      if (!same(check)) return;
      if (check.recheck) {
        // Authorize the *decoded* take against a new observation/receipt snapshot.
        const ticket=randomUUID();
        atomicWrite(file('播报预检.json'),{run:state.run,session:state.session,step:job.step,ticket});
        for (let n=0;n<55;n++) {
          await delay(14);
          check=latest();
          if (!same(check)) return;
          if (check.ticket===ticket) break;
        }
        if (check.ticket!==ticket) return;
      }
      done.add(id);
      claimed = true;
      report('starting');
      const result = await device.play(job.text, started => {
        if (!claimed || began!==null || !Number.isFinite(started)) return;
        began = started;
        report('playing');
      });
      if (!Number.isFinite(result.began) || !['played','subtitle-only'].includes(result.status)) {
        throw Error('Unconfirmed playback');
      }
      began = result.began;
      claimed = false;
      report(result.status,true);
    } catch (e) {
      if (claimed || !done.has(id)) {
        claimed=false;
        done.add(id);
        report('interrupted',true);
      }
      throw e;
    } finally {
      try { await device.discard(); } finally { busy = false; }
    }
  }
  return {tick, get busy() { return busy || !!pending; }};
}

async function browserDevice(page) {
  let onStart;
  await page.exposeFunction('__gameVoiceStarted', (key,t) => {
    if (Number.isFinite(t) && onStart?.key===key) onStart.report(t);
  });
  return {
    prepare(url) {
      return page.evaluate(async src => {
        if (!src) return;
        const a = window.__gameVoice = new Audio();
        await new Promise((resolve,reject) => {
          const timer = setTimeout(() => reject(new Error('audio timeout')), 8000);
          a.oncanplay = () => {clearTimeout(timer);resolve();};
          a.onerror = () => {clearTimeout(timer);reject(new Error('audio unavailable'));};
          a.src=src;
          a.load();
        });
      },url);
    },
    async play(text, report) {
      const key=randomUUID();
      onStart = {key,report};
      try {
        return await page.evaluate(async ([line,id]) => {
          const el = document.querySelector('#fish-live-caption');
          const a = window.__gameVoice;
          let began;
          const show = () => {
            if (began) return;
            began = Date.now()/1000;
            el.textContent = '大肥鱼　' + line;
            el.style.display = 'block';
            window.__gameVoiceStarted(id,began).catch(()=>{});
          };
          try {
            if (!a) {
              show();
              await new Promise(resolve => setTimeout(resolve, Math.max(2400,line.length*200)));
              return {status:'subtitle-only',began};
            }
            a.onplaying = show;
            let timer;
            const ended = new Promise((resolve,reject) => {
              a.onended=resolve;
              a.onerror=() => reject(new Error('playback failed'));
              timer=setTimeout(()=>reject(new Error('playback stalled')),
                Number.isFinite(a.duration)?a.duration*1000+8000:90000);
            });
            try { await Promise.all([a.play(),ended]); } finally { clearTimeout(timer); }
            return {status:'played',began};
          } finally { el.style.display='none'; }
        },[text,key]);
      } finally { onStart=null; }
    },
    discard() {
      return page.evaluate(() => {
        window.__gameVoice?.pause();
        delete window.__gameVoice;
      });
    }
  };
}
module.exports={eligible,createPlayer,browserDevice};

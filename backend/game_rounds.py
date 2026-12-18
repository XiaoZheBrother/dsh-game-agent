"""Native-result-driven round lifecycle, with durable once-only restart claims."""
import json
import time


class GameRounds:
    def __init__(self, store, adapter, clock=time.time):
        self.store, self.adapter, self.clock = store, adapter, clock
        self.channel = str(getattr(adapter,"channel","1"))
        self.auto_key = 'auto_next' if self.channel == '1' else 'auto_next:'+self.channel
        with store.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS game_channel_rounds (
                channel TEXT NOT NULL, session TEXT NOT NULL, phase TEXT, result TEXT, due REAL, next_session TEXT,
                PRIMARY KEY(channel,session))''')
            # Unscoped rows belong to the original default channel. Retain the old
            # table intact, and never overwrite an already reconciled claim.
            if self.channel == '1' and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='game_rounds'").fetchone():
                db.execute("""INSERT OR IGNORE INTO game_channel_rounds
                              SELECT '1',session,phase,result,due,next_session FROM game_rounds""")
            db.execute('CREATE TABLE IF NOT EXISTS game_settings (key TEXT PRIMARY KEY, value TEXT)')

    def enabled(self):
        with self.store.connect() as db:
            row=db.execute("SELECT value FROM game_settings WHERE key=?", (self.auto_key,)).fetchone()
        return bool(row and row[0]=='true')

    def configure(self, enabled):
        if type(enabled) is not bool: raise ValueError('Boolean required')
        with self.store.connect() as db:
            db.execute("INSERT OR REPLACE INTO game_settings VALUES (?,?)", (self.auto_key,json.dumps(enabled)))

    def poll(self, director, *, status=None, epoch=None):
        if status is None:
            status=self.adapter.native_status()
        runtime=status.get('runtime') or {}
        battlefield=runtime.get('battlefield') or {}
        with self.store.connect() as db:
            pending=db.execute("SELECT session,phase,due FROM game_channel_rounds WHERE channel=? AND phase IN ('requested','failed') ORDER BY due LIMIT 1",(self.channel,)).fetchone()
        if pending and pending[1] in ('requested','failed'):
            session= battlefield.get('sessionId')
            if battlefield.get('ready') and session and session!=pending[0]:
                with self.store.connect() as db:
                    db.execute("UPDATE game_channel_rounds SET phase='running',next_session=? WHERE channel=? AND session=?",(session,self.channel,pending[0]))
                director.session=session; director.last_error=None
                self.store.record('next-round-ready',{'previous':pending[0],'session':session})
                return False
            if pending[1]=='failed':
                # A user may be importing resources or loading a manual replacement.
                # Keep observing readiness; never replay the old restart command.
                director.status='等待恢复后的新对局就绪（不会重复开局）'
                return True
            if status.get('failure') or self.clock()>pending[2]+180:
                detail=dict(session=pending[0],elapsedSeconds=round(self.clock()-pending[2],2),
                    failure=status.get('failure'),pageId=status.get('pageId'),phase=status.get('phase'),
                    starting=status.get('starting'),hasResources=status.get('hasResources'),
                    hasRuntime=status.get('hasRuntime'),runtimePhase=runtime.get('phase'),
                    runtimePage=runtime.get('page'),battlefield=battlefield)
                with self.store.connect() as db:
                    db.execute("UPDATE game_channel_rounds SET phase='failed' WHERE channel=? AND session=? AND phase='requested'",(self.channel,pending[0]))
                self.store.record('next-round-failed',detail)
                reason=str(status.get('failure') or '180 秒内未确认新战场')[:500]
                raise RuntimeError('下一局启动失败：'+reason+'；已保存诊断，不会重复开局')
            director.status='等待下一局载入'; return True
        result=runtime.get('battleResult') or {}
        if result.get('source')!='native-game-loop' or result.get('outcome') not in ('victory','defeat'):
            return False
        session=result.get('sessionId')
        if not session or battlefield.get('ready'): return False
        if director.session and director.session!=session:
            raise RuntimeError('结束结果不属于当前对局')
        director.session=session
        with self.store.connect() as db:
            inserted=db.execute("INSERT OR IGNORE INTO game_channel_rounds VALUES (?,?,'ended',?,?,NULL)",
                                (self.channel,session,json.dumps(result),self.clock()+15)).rowcount
            phase=db.execute('SELECT phase FROM game_channel_rounds WHERE channel=? AND session=?',(self.channel,session)).fetchone()[0]
        if inserted:
            prefix = '' if self.channel=='1' else self.channel+':'
            self.store.record('native-game-end',dict(result,channel=self.channel),event_id='native-end-'+prefix+session)
            with director.lock:
                for item in director.pending: director.reply(item,'这局已经结束，这条指令没有带到下一局。','cancelled')
                director.pending.clear()
            director.status='本局结束，整理经验'
            # Realtime reviews the native result in its own conversation.
            try:
                if not getattr(director, "realtime", None):
                    director._review_steps()
            except Exception as exc: self.store.record('review-failure',{'error':str(exc)[:240],'session':session})
            with self.store.connect() as db:
                db.execute("UPDATE game_channel_rounds SET phase='waiting',due=? WHERE channel=? AND session=?",(self.clock()+15,self.channel,session))
            return True
        if not self.enabled():
            director.set_enabled(False); director.status='本局结束（自动续局关闭）'; return True
        if phase not in ('ended','waiting'): return True
        if 'replay-native-settings-v1' not in status.get('features',[]):
            raise RuntimeError('当前游戏页面尚未支持保留速度的续局，请使用本地适配版')
        with self.store.connect() as db:
            due=db.execute('SELECT due FROM game_channel_rounds WHERE channel=? AND session=?',(self.channel,session)).fetchone()[0]
        if self.clock()<due:
            director.status='本局已结束，准备下一局'; return True
        with director.lock:
            if not director.enabled or not self.enabled() or director.stop_event.is_set(): return True
            if epoch is not None and director.epoch != epoch: return True
            if getattr(director, "realtime", None):
                director.realtime.verify_restart(session)
                if director.stop_event.is_set(): return True
            with self.store.connect() as db:
                # The operator may switch off auto-next while receipts are checked.
                # Read the switch and claim the replay in the same write transaction.
                claimed=db.execute("""UPDATE game_channel_rounds SET phase='requested',due=?
                    WHERE channel=? AND session=? AND phase IN ('ended','waiting')
                    AND EXISTS (SELECT 1 FROM game_settings WHERE key=? AND value='true')""",
                    (self.clock(),self.channel,session,self.auto_key)).rowcount
            if not claimed:
                director.status='本局已结束，未提交续局'
                return True
            # Persist BEFORE sending; ambiguous replies are observed, never blindly resent.
            self.store.record('next-round-requested',{'session':session})
            try:
                receipt=self.adapter.next_battle(status, session, 'next-'+session)
                self.store.record('next-round-submitted',dict(session=session,pageId=status.get('pageId'),receipt=receipt))
            except Exception as exc: self.store.record('next-round-uncertain',{'session':session,'error':str(exc)[:240]})
        director.status='等待下一局载入'; return True

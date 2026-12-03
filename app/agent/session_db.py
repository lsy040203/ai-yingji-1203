"""Single-process durable session/run authority. SQLite is not an ops DB fallback."""
from __future__ import annotations
from app.observability.runtime import traced, trace_health
import contextlib
import os
if os.name == 'nt':
    import msvcrt
else:
    import fcntl
import json
from pathlib import Path
import sqlite3
import threading
import time
import weakref
from .control import CancellationToken

class StorageError(RuntimeError):
    pass

class StorageOwnershipLost(StorageError):
    """Fatal to this store instance; the service supervisor must restart it."""
    pass

_instances = weakref.WeakValueDictionary()
_instances_lock = threading.Lock()

def database_path():
    return Path(os.environ.get('SESSION_DB_PATH', str(Path(__file__).resolve().parents[2] / 'data/runtime/session.sqlite3'))).resolve()

def open_storage():
    backend = os.getenv('SESSION_STORAGE_BACKEND', 'mysql').lower()
    if backend not in ('mysql', 'sqlite'): raise StorageError('未知会话存储后端')
    if backend == 'mysql':
        from .session_mysql import MySQLRuntimeStore, config
        cfg = config()
        path = ('mysql', cfg['host'], cfg['port'], cfg['database'], cfg['user'])
    else:
        path = str(database_path())
    with _instances_lock:
        existing = _instances.get(path)
        if existing is not None: return existing
        instance = MySQLRuntimeStore() if backend == 'mysql' else RuntimeStore(path)
        _instances[path] = instance
        return instance

class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try: return super().__exit__(*args)
        finally: self.close()

class RuntimeStore:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.tokens = {}
        self.pending_failures = {}
        self.session_locks = [threading.RLock() for _ in range(256)]
        self.session_days = float(os.getenv('SESSION_RETENTION_DAYS', '90'))
        self.run_days = float(os.getenv('RUN_RETENTION_DAYS', '30'))
        self.max_sessions = int(os.getenv('SESSION_MAX_COUNT', '10000'))
        self.max_runs = int(os.getenv('RUN_MAX_COUNT', '100000'))
        if min(self.session_days, self.run_days, self.max_sessions, self.max_runs) <= 0:
            raise StorageError('持久化保留期和容量必须为正数')
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).parent.chmod(0o700)
            self.owner = open(path + '.lock', 'a+')
            os.chmod(path + '.lock', 0o600)
            if os.name == 'nt':
                self.owner.seek(0, os.SEEK_END)
                if self.owner.tell() == 0:
                    self.owner.write('0')
                    self.owner.flush()
                self.owner.seek(0)
                msvcrt.locking(self.owner.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.connect() as db:
                version = db.execute('PRAGMA user_version').fetchone()[0]
                if version > 1: raise StorageError('会话库版本高于当前程序，请使用对应版本恢复')
                os.chmod(path, 0o600)
                db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS sessions(tenant TEXT, sid TEXT, updated REAL, pending TEXT, summary TEXT, PRIMARY KEY(tenant,sid));
                CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, tenant TEXT, sid TEXT, status TEXT, started REAL, ended REAL, result TEXT, question TEXT, trace_id TEXT);
                CREATE TABLE IF NOT EXISTS turns(tenant TEXT, sid TEXT, ordinal INTEGER, run_id TEXT UNIQUE, question TEXT, result TEXT, PRIMARY KEY(tenant,sid,ordinal));
                CREATE TABLE IF NOT EXISTS access_scope(kind TEXT, owner TEXT, scope TEXT, PRIMARY KEY(kind,owner));
                CREATE TABLE IF NOT EXISTS events(run_id TEXT, seq INTEGER, record TEXT, PRIMARY KEY(run_id,seq));
                CREATE TABLE IF NOT EXISTS diagnostic_jobs(id TEXT PRIMARY KEY, run_id TEXT, record TEXT);
                CREATE INDEX IF NOT EXISTS runs_session ON runs(tenant,sid,status);
                ''')
                columns = {r[1] for r in db.execute('PRAGMA table_info(runs)')}
                for column in ('question', 'trace_id'):
                    if column not in columns: db.execute(f'ALTER TABLE runs ADD COLUMN {column} TEXT')
                db.execute('PRAGMA user_version=1')
                self.recover_interrupted(db)
            from app.observability.diagnostic import register_retention_owner
            register_retention_owner(self)
        except (OSError, sqlite3.Error) as exc:
            raise StorageError('会话存储不可用或已有其他服务进程持有，请检查持久目录和单实例配置') from exc

    @traced("agent.session_db.recover_interrupted", "恢复中断运行")
    def recover_interrupted(self, db):
        """Record a real recovery action without inventing missing task completions."""
        now = time.time()
        for row in db.execute("SELECT * FROM runs WHERE status IN ('running','cancel_requested')").fetchall():
            result = json.loads(row['result']) if row['result'] else {}
            result.update(status='interrupted', phase='INTERRUPTED', record_incomplete=True,
                          interruption_reason='process_restart', recovery_action='user_retry_new_run')
            result['agent_run'] = {**(result.get('agent_run') or {}), 'status': 'interrupted',
                                   'phase': 'INTERRUPTED', 'ended_at': now}
            seq = db.execute('SELECT COALESCE(MAX(seq),0)+1 FROM events WHERE run_id=?',(row['id'],)).fetchone()[0]
            event = dict(run_id=row['id'], seq=seq, event='service.recovery.interrupted',
                         phase='INTERRUPTED', status='interrupted', reason='process_restart',
                         recovered_at=now, record_incomplete=True, recovery_action='user_retry_new_run')
            db.execute('INSERT INTO events VALUES(?,?,?)',(row['id'],seq,json.dumps(event,ensure_ascii=False)))
            if row['trace_id']:
                self.queue_diagnostic_job(db, {**event,'trace_id':row['trace_id'],'kind':'recovery','producer_kind':'explicit','timestamp_ns':time.time_ns()})
            db.execute("UPDATE runs SET status='interrupted', ended=?, result=? WHERE id=?",
                       (now,json.dumps(result,ensure_ascii=False),row['id']))

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10, factory=ClosingConnection)
        db.row_factory = sqlite3.Row
        return db

    @contextlib.contextmanager
    def transaction(self):
        with self.lock:
            db = self.connect()
            try:
                db.execute('BEGIN IMMEDIATE')
                pending_ids = list(self.pending_failures)
                for run_id in pending_ids:
                    self._write_failure(db, run_id, self.pending_failures[run_id])
                yield db
                db.commit()
                for run_id in pending_ids:
                    self.pending_failures.pop(run_id, None)
            except Exception:
                db.rollback()
                raise
            finally: db.close()

    def defer_failure(self, run_id):
        # At most max_runs entries: registration must flush these in a successful
        # transaction before it can admit another run. Nothing new is admitted offline.
        with self.lock:
            self.pending_failures[run_id] = time.time()

    def _write_failure(self, db, run_id, failed_at):
        row = db.execute("SELECT * FROM runs WHERE id=? AND status IN ('running','cancel_requested')", (run_id,)).fetchone()
        if not row: return
        result = json.loads(row['result']) if row['result'] else {}
        result.update(status='failed', phase='FAILED', record_incomplete=True,
                      answer='会话保存失败，请重新发送', recovery_action='user_retry_new_run')
        result['agent_run'] = {**(result.get('agent_run') or {}), 'status': 'failed', 'phase': 'FAILED', 'ended_at': failed_at}
        seq = db.execute('SELECT COALESCE(MAX(seq),0)+1 FROM events WHERE run_id=?', (run_id,)).fetchone()[0]
        event = dict(run_id=run_id, seq=seq, event='service.persistence.failed', status='failed',
                     phase='FAILED', failed_at=failed_at, recovered_at=time.time(), record_incomplete=True)
        db.execute('INSERT INTO events VALUES(?,?,?)', (run_id,seq,json.dumps(event,ensure_ascii=False)))
        db.execute("UPDATE runs SET status='failed', ended=?, result=? WHERE id=?", (failed_at,json.dumps(result,ensure_ascii=False),run_id))

    @traced("agent.session_db.cleanup", "清理过期会话与运行")
    def cleanup(self, db):
        now = time.time()
        cutoff = now-self.run_days*86400
        expired = db.execute("SELECT id,tenant,trace_id,status,ended FROM runs WHERE ended < ? AND status NOT IN ('running','cancel_requested')", (cutoff,)).fetchall()
        for run in expired:
            saved = db.execute("SELECT scope FROM access_scope WHERE kind='run' AND owner=?", (run['id'],)).fetchone()
            if run['trace_id']:
                self.queue_diagnostic_job(db, {'kind':'retention_request','run_id':run['id'],'trace_id':run['trace_id'],
                    'tenant_id':run['tenant'],'access_scope':json.loads(saved[0]) if saved else None,
                    'status':run['status'],'ended_at':run['ended'],'cutoff':cutoff})
        db.execute("DELETE FROM events WHERE run_id IN (SELECT id FROM runs WHERE ended < ? AND status NOT IN ('running','cancel_requested'))", (now-self.run_days*86400,))
        db.execute("DELETE FROM runs WHERE ended < ? AND status NOT IN ('running','cancel_requested')", (now-self.run_days*86400,))
        db.execute("DELETE FROM sessions WHERE updated < ? AND NOT EXISTS(SELECT 1 FROM runs WHERE runs.tenant=sessions.tenant AND runs.sid=sessions.sid AND status IN ('running','cancel_requested'))", (now-self.session_days*86400,))
        db.execute('DELETE FROM turns WHERE NOT EXISTS(SELECT 1 FROM sessions WHERE sessions.tenant=turns.tenant AND sessions.sid=turns.sid)')
        db.execute("DELETE FROM access_scope WHERE kind='run' AND NOT EXISTS(SELECT 1 FROM runs WHERE runs.id=access_scope.owner)")
        db.execute("DELETE FROM access_scope WHERE kind='session' AND NOT EXISTS(SELECT 1 FROM sessions WHERE sessions.tenant=json_extract(access_scope.owner,'$[0]') AND sessions.sid=json_extract(access_scope.owner,'$[1]'))")

    def queue_diagnostic_job(self, db, record):
        import hashlib
        job_id = hashlib.sha256(json.dumps([record['kind'],record['run_id'],record['trace_id']],ensure_ascii=False).encode()).hexdigest()
        record = {**record,'event_id':'diagnostic-job:' + job_id}
        db.execute('INSERT OR IGNORE INTO diagnostic_jobs VALUES(?,?,?)',(job_id,record['run_id'],json.dumps(record,ensure_ascii=False)))

    def pending_diagnostic_jobs(self, limit=16):
        with self.transaction() as db:
            return [(row['id'],json.loads(row['record'])) for row in db.execute('SELECT id,record FROM diagnostic_jobs LIMIT ?', (limit,))]

    def diagnostic_history_state(self, run_id):
        with self.transaction() as db:
            pending = db.execute('SELECT 1 FROM diagnostic_jobs WHERE run_id=? LIMIT 1',(run_id,)).fetchone()
            scope = db.execute("SELECT scope FROM access_scope WHERE kind='run' AND owner=?",(run_id,)).fetchone()
            return {'pending':bool(pending),'access_scope':json.loads(scope[0]) if scope else None}

    def ack_diagnostic_job(self, job_id):
        with self.transaction() as db: db.execute('DELETE FROM diagnostic_jobs WHERE id=?',(job_id,))

    @staticmethod
    def scope_allows(saved, current):
        if current is None or current.get('unrestricted'):
            return True
        if not saved or saved.get('unrestricted'):
            return False
        old = set(saved.get('counties') or saved.get('values') or [])
        new = set(current.get('counties') or current.get('values') or [])
        return bool(old and new and old <= new)

    @traced("agent.session_db.authorize_session", "校验会话历史数据范围")
    def authorize_session(self, tenant, sid, scope, create=False):
        if not sid: return
        owner = json.dumps([tenant,sid])
        with self.transaction() as db:
            saved = db.execute("SELECT scope FROM access_scope WHERE kind='session' AND owner=?",(owner,)).fetchone()
            exists = db.execute('SELECT 1 FROM sessions WHERE tenant=? AND sid=?',(tenant,sid)).fetchone()
            if (saved or exists) and not self.scope_allows(json.loads(saved[0]) if saved else None, scope):
                raise PermissionError('历史会话的数据范围超出当前授权')
            if create:
                db.execute("INSERT OR REPLACE INTO access_scope VALUES('session',?,?)",(owner,json.dumps(scope)))

    def authorize_run(self, run_id, scope):
        with self.transaction() as db:
            saved = db.execute("SELECT scope FROM access_scope WHERE kind='run' AND owner=?",(run_id,)).fetchone()
        if not self.scope_allows(json.loads(saved[0]) if saved else None, scope):
            raise PermissionError('历史运行的数据范围超出当前授权')

    @traced("agent.session_db.register", "登记持久运行")
    def register(self, run_id, tenant_id, session_id=None, *, question=None, trace_id=None, access_scope=None):
        from .service import RunIdInUse
        with self.transaction() as db:
            self.cleanup(db)
            if db.execute('SELECT 1 FROM runs WHERE id=?', (run_id,)).fetchone(): raise RunIdInUse(run_id)
            if db.execute('SELECT COUNT(*) FROM runs').fetchone()[0] >= self.max_runs: raise StorageError('运行存储容量已满，请清理过期数据后重试')
            if session_id and not db.execute('SELECT 1 FROM sessions WHERE tenant=? AND sid=?',(tenant_id,session_id)).fetchone():
                if db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0] >= self.max_sessions: raise StorageError('会话存储容量已满，请清理过期数据后重试')
                db.execute('INSERT INTO sessions VALUES(?,?,?,?,?)',(tenant_id,session_id,time.time(),None,None))
            db.execute('INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?)',(run_id,tenant_id,session_id,'running',time.time(),None,None,question,trace_id))
            db.execute("INSERT INTO access_scope VALUES('run',?,?)",(run_id,json.dumps(access_scope)))
            if session_id:
                db.execute("INSERT OR REPLACE INTO access_scope VALUES('session',?,?)",(json.dumps([tenant_id,session_id]),json.dumps(access_scope)))
        token = CancellationToken()
        with self.lock: self.tokens[run_id] = token
        return token

    @traced("agent.session_db.get", "读取持久运行与事件")
    def get(self, run_id, tenant_id=None):
        with self.transaction() as db:
            row = db.execute('SELECT * FROM runs WHERE id=?',(run_id,)).fetchone()
        if row is None or tenant_id is not None and row['tenant'] != tenant_id: return None
        with self.connect() as db:
            events = [json.loads(r[0]) for r in db.execute('SELECT record FROM events WHERE run_id=? ORDER BY seq',(run_id,))]
        return dict(run_id=run_id,tenant_id=row['tenant'],started=row['started'],ended=row['ended'],status=row['status'],result=json.loads(row['result']) if row['result'] else None,question=row['question'],trace_id=row['trace_id'],events=events)

    @traced("agent.session_db.latest", "读取租户最近运行")
    def latest(self, tenant_id):
        with self.connect() as db:
            row = db.execute('SELECT id FROM runs WHERE tenant=? ORDER BY started DESC LIMIT 1',(tenant_id,)).fetchone()
        return self.get(row[0], tenant_id) if row else None

    def trace_payload(self, record):
        if not record: return None
        return {**(record.get('result') or {}), 'run_id':record['run_id'], 'tenant_id':record['tenant_id'],
                'status':record['status'], 'trace_id':record['trace_id'], 'question':record['question'],
                'trace':record['events'], 'observability':{'business_events':'sqlite',
                'backend_spans':trace_health(record['trace_id']), 'frontend':'not_collected_or_merged'}}

    def __contains__(self, run_id): return self.get(run_id) is not None

    @traced("agent.session_db.cancel", "记录取消请求")
    def cancel(self, run_id, reason='user_requested', tenant_id=None):
        with self.transaction() as db:
            row = db.execute('SELECT * FROM runs WHERE id=?',(run_id,)).fetchone()
            if row is None or tenant_id is not None and row['tenant'] != tenant_id: return None
            if row['status'] not in ('running','cancel_requested'): return dict(status='already_finished',run_id=run_id,run_status=row['status'])
            token = self.tokens.get(run_id)
            if token: token.cancel(reason)
            db.execute("UPDATE runs SET status='cancel_requested' WHERE id=?",(run_id,))
            return dict(status='cancel_requested',run_id=run_id,reason=reason)

    @traced("agent.session_db.complete", "确认运行终态")
    def complete(self, run_id, result):
        with self.transaction() as db:
            db.execute("UPDATE runs SET status=?, result=?, ended=? WHERE id=? AND status IN ('running','cancel_requested')", (result.get('status','failed'),json.dumps(result,ensure_ascii=False),time.time(),run_id))
        with self.lock: self.tokens.pop(run_id,None)

    @traced("agent.session_db.event", "保存运行事件")
    def event(self, record, snapshot=None):
        with self.transaction() as db:
            row = db.execute('SELECT status FROM runs WHERE id=?',(record['run_id'],)).fetchone()
            if row:
                db.execute('INSERT OR IGNORE INTO events VALUES(?,?,?)',(record['run_id'],record['seq'],json.dumps(record,ensure_ascii=False,default=str)))
                if snapshot is not None and row[0] in ('running','cancel_requested'):
                    db.execute('UPDATE runs SET result=? WHERE id=?',(json.dumps(snapshot,ensure_ascii=False,default=str),record['run_id']))

    @traced("agent.session_db.finish", "原子保存会话与运行")
    def finish(self, run_id, sid, tenant, question, result, summary, terminal_events=()):
        with self.transaction() as db:
            row = db.execute('SELECT status FROM runs WHERE id=?',(run_id,)).fetchone()
            if not row or row[0] not in ('running','cancel_requested'): raise StorageError('运行已结束，拒绝迟到结果')
            if row[0] == 'cancel_requested':
                result.update(status='cancelled', phase='CANCELLED', answer='运行已取消。', evidence=[])
                if isinstance(result.get('agent_run'), dict): result['agent_run'].update(status='cancelled', phase='CANCELLED')
                summary = None
                for event in list(terminal_events) + list(result.get('trace') or []):
                    if event.get('event') == 'answer.completed': event.update(status='cancelled', phase='CANCELLED', reason='cancel_requested before commit')
                    elif event.get('event') == 'answer.text': event.update(answer=result['answer'], phase='CANCELLED')
            raw = json.dumps(result,ensure_ascii=False)
            if sid:
                previous = db.execute('SELECT pending FROM sessions WHERE tenant=? AND sid=?',(tenant,sid)).fetchone()
                pending = previous[0] if previous and result.get('status') not in ('succeeded', 'partial', 'clarify') else None
                if result.get('status') == 'clarify' and (result.get('frontdoor') or {}).get('mode') != 'unsupported':
                    # 已接纳的改写包含历次补充；新话题则用当前原句，不能无条件沿用旧待澄清问题。
                    pending = json.dumps(dict(original_question=result.get('effective_question') or question,
                        clarification=result['answer'],run_id=run_id,at=time.time()),ensure_ascii=False)
                ordinal = db.execute('SELECT COALESCE(MAX(ordinal),0)+1 FROM turns WHERE tenant=? AND sid=?',(tenant,sid)).fetchone()[0]
                chat = {key: result.get(key) for key in ('run_id','trace_id','status','answer','question','clarification')}
                db.execute('INSERT INTO turns VALUES(?,?,?,?,?,?)',(tenant,sid,ordinal,run_id,question,json.dumps(chat,ensure_ascii=False)))
                db.execute('UPDATE sessions SET updated=?, pending=?, summary=COALESCE(?,summary) WHERE tenant=? AND sid=?',(time.time(),pending,json.dumps(summary,ensure_ascii=False) if summary else None,tenant,sid))
            for record in terminal_events:
                db.execute('INSERT OR IGNORE INTO events VALUES(?,?,?)',(run_id,record['seq'],json.dumps(record,ensure_ascii=False,default=str)))
            db.execute('UPDATE runs SET status=?, result=?, ended=? WHERE id=?',(result.get('status','failed'),raw,time.time(),run_id))
        with self.lock: self.tokens.pop(run_id,None)

    @traced("agent.session_db.interrupted_runs", "读取会话中断标记")
    def interrupted_runs(self, sid, tenant):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT id AS run_id, question, trace_id, started FROM runs WHERE sid=? AND tenant=? AND status='interrupted' ORDER BY started", (sid,tenant))]

    def interrupted_run(self, sid, tenant):
        if not sid: return None
        with self.connect() as db:
            row = db.execute("SELECT id FROM runs WHERE sid=? AND tenant=? AND status='interrupted' ORDER BY started DESC LIMIT 1",(sid,tenant)).fetchone()
        return row[0] if row else None

    def _memory(self, sid, tenant, column):
        if not sid: return None
        with self.transaction() as db:
            self.cleanup(db)
            row = db.execute(f'SELECT {column} FROM sessions WHERE tenant=? AND sid=?',(tenant,sid)).fetchone()
        return json.loads(row[0]) if row and row[0] else None
    @traced("agent.session_db.pending", "读取待澄清会话")
    def pending(self, session_id, tenant_id='default'): return self._memory(session_id,tenant_id,'pending')
    @traced("agent.session_db.last_turn", "读取会话摘要")
    def last_turn(self, session_id, tenant_id='default'): return self._memory(session_id,tenant_id,'summary')
    @traced("agent.session_db.history", "读取持久会话历史")
    def history(self, session_id, tenant_id='default'):
        with self.transaction() as db:
            self.cleanup(db)
            rows = db.execute('SELECT * FROM turns WHERE tenant=? AND sid=? ORDER BY ordinal',(tenant_id,session_id)).fetchall()
        return [dict(ordinal=r['ordinal'],run_id=r['run_id'],question=r['question'],result=json.loads(r['result'])) for r in rows]

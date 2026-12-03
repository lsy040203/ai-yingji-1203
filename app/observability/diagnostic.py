"""Pre-write sanitized diagnostic storage; never owns business run state.

Explicitly constructed with a MySQL connection factory. No implicit connection,
network, raw-object serialization, or business callbacks occur on import.
"""
from __future__ import annotations
import hashlib
import hmac
import json
import os
import queue
import re
import threading
import weakref
import time
from functools import partial
from .collector_core import Redactor, BatchWriter, DiagnosticSession, NativeConsumer, RecordTransport, EVENT_NAMES_ZH, connect_mysql







class MySQLDiagnosticStore(RecordTransport):
    """Separate diagnostic tables; caller supplies existing database configuration.

    Rows are append-only. Event identity, producer snapshot identity and reconcile
    identity are supplied by the caller and reused unchanged on write retries.
    """
    def __init__(self, connect):
        self.connect = connect

    def initialize(self):
        self.initialization = {'status':'started','schema_version':1,'tombstone_trace_index_added':False}
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                cur.execute('CREATE TABLE IF NOT EXISTS diagnostic_records (record_id VARCHAR(191) PRIMARY KEY, trace_id VARCHAR(128) NOT NULL, kind VARCHAR(32) NOT NULL, source_id VARCHAR(128), sequence_no BIGINT, metadata LONGTEXT NOT NULL, INDEX diagnostic_trace(trace_id,kind), INDEX diagnostic_source(source_id,sequence_no)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4')
                cur.execute('CREATE TABLE IF NOT EXISTS diagnostic_tombstones (run_id VARCHAR(128) NOT NULL, trace_id VARCHAR(128) NOT NULL, tenant_id VARCHAR(512), access_scope LONGTEXT, expired_at DOUBLE NOT NULL, audit LONGTEXT NOT NULL, PRIMARY KEY(run_id,trace_id), INDEX diagnostic_expired_trace(trace_id)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4')
                cur.execute("SHOW INDEX FROM diagnostic_tombstones WHERE Key_name='diagnostic_expired_trace'")
                if not cur.fetchone():
                    cur.execute('ALTER TABLE diagnostic_tombstones ADD INDEX diagnostic_expired_trace(trace_id)')
                    self.initialization['tombstone_trace_index_added']=True
                cur.execute('CREATE TABLE IF NOT EXISTS diagnostic_trace_owners (trace_id VARCHAR(128) PRIMARY KEY, run_id VARCHAR(128) NOT NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4')
                cur.execute('CREATE TABLE IF NOT EXISTS diagnostic_event_traces (record_id VARCHAR(191) NOT NULL, trace_id VARCHAR(128) NOT NULL, PRIMARY KEY(record_id,trace_id), INDEX diagnostic_trace_relation(trace_id)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4')
                cur.execute('CREATE TABLE IF NOT EXISTS diagnostic_bodies (record_id VARCHAR(191) PRIMARY KEY, body LONGTEXT NOT NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4')
            conn.commit()
            self.initialization['status']='succeeded'
            return dict(self.initialization)
        except Exception as exc:
            self.initialization.update(status='failed',error_type=type(exc).__name__)
            raise
        finally: conn.close()


    def _expire_run(self, cur, request):
        run_id, trace_id = request['run_id'], request['trace_id']
        if request.get('status') in {'running','cancel_requested'} or not request.get('ended_at') or request['ended_at'] >= request['cutoff']:
            raise ValueError('retention_requires_expired_terminal_run')
        cur.execute('SELECT run_id FROM diagnostic_trace_owners WHERE trace_id=%s FOR UPDATE', (trace_id,))
        owner = cur.fetchone()
        owned = bool(owner and owner[0] == run_id)
        cur.execute("SELECT record_id FROM diagnostic_records WHERE (trace_id=%s OR record_id IN (SELECT record_id FROM diagnostic_event_traces WHERE trace_id=%s)) AND (JSON_UNQUOTE(JSON_EXTRACT(metadata,'$.run_id'))=%s OR JSON_UNQUOTE(JSON_EXTRACT(metadata,'$.linked_context.run_id'))=%s OR (%s AND (JSON_EXTRACT(metadata,'$.run_id') IS NULL OR JSON_TYPE(JSON_EXTRACT(metadata,'$.run_id'))='NULL')))", (trace_id,trace_id,run_id,run_id,owned))
        ids = [row[0] for row in cur.fetchall()]
        removed = 0
        for record_id in ids:
            cur.execute('DELETE FROM diagnostic_event_traces WHERE record_id=%s AND trace_id=%s', (record_id,trace_id))
            cur.execute('SELECT 1 FROM diagnostic_event_traces WHERE record_id=%s LIMIT 1', (record_id,))
            if cur.fetchone(): continue  # A causal relation still belongs to another trace.
            cur.execute('DELETE FROM diagnostic_bodies WHERE record_id=%s', (record_id,))
            cur.execute('DELETE FROM diagnostic_records WHERE record_id=%s', (record_id,))
            removed += 1
        audit = {'reason':'runtime_retention', 'matched_records':len(ids), 'deleted_records':removed,
                 'shared_records_retained':len(ids)-removed, 'policy':'follow-runtime-run-retention-v1'}
        cur.execute('INSERT INTO diagnostic_tombstones (run_id,trace_id,tenant_id,access_scope,expired_at,audit) VALUES (%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE run_id=run_id',
                    (run_id,trace_id,request.get('tenant_id'),json.dumps(request.get('access_scope')),time.time(),json.dumps(audit)))

    def has_run_owner(self, run_id):
        conn=self.connect()
        try:
            with conn.cursor() as cur:
                cur.execute('SELECT 1 FROM diagnostic_trace_owners WHERE run_id=%s LIMIT 1',(run_id,))
                return cur.fetchone() is not None
        finally: conn.close()

    def expired_run(self, run_id):
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                cur.execute('SELECT trace_id,tenant_id,access_scope,expired_at,audit FROM diagnostic_tombstones WHERE run_id=%s ORDER BY expired_at DESC', (run_id,))
                return [{'run_id':run_id,'trace_id':row[0],'tenant_id':row[1], 'access_scope':json.loads(row[2]),
                         'expired_at':row[3],'cleanup':json.loads(row[4])} for row in cur.fetchall()]
        finally: conn.close()

    def read_trace(self, trace_id, *, run_id=None, bodies=False):
        # Access must first be checked against RuntimeStore authorize_run by API.
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                cur.execute('SELECT 1 FROM diagnostic_tombstones WHERE trace_id=%s LIMIT 1', (trace_id,))
                if cur.fetchone(): return []
                scope_sql = (" AND EXISTS (SELECT 1 FROM diagnostic_trace_owners owner WHERE owner.trace_id=%s AND owner.run_id=%s)"
                    " AND (JSON_UNQUOTE(JSON_EXTRACT(r.metadata,'$.run_id'))=%s OR JSON_UNQUOTE(JSON_EXTRACT(r.metadata,'$.linked_context.run_id'))=%s"
                    " OR ((JSON_EXTRACT(r.metadata,'$.run_id') IS NULL OR JSON_TYPE(JSON_EXTRACT(r.metadata,'$.run_id'))='NULL') AND JSON_UNQUOTE(JSON_EXTRACT(r.metadata,'$.record_type')) IN ('native','context_link') AND (JSON_EXTRACT(r.metadata,'$.linked_context.run_id') IS NULL OR JSON_TYPE(JSON_EXTRACT(r.metadata,'$.linked_context.run_id'))='NULL' OR JSON_UNQUOTE(JSON_EXTRACT(r.metadata,'$.linked_context.run_id'))=%s)))" ) if run_id is not None else ''
                params = (trace_id, trace_id, trace_id, run_id, run_id, run_id, run_id) if run_id is not None else (trace_id, trace_id)
                cur.execute('SELECT r.metadata' + (', b.body' if bodies else '') + ' FROM diagnostic_records r' + (' LEFT JOIN diagnostic_bodies b ON b.record_id=r.record_id' if bodies else '') + ' WHERE (r.trace_id=%s OR EXISTS (SELECT 1 FROM diagnostic_event_traces t WHERE t.record_id=r.record_id AND t.trace_id=%s))' + scope_sql + ' ORDER BY r.source_id,r.sequence_no,r.record_id', params)
                result = []
                for row in cur.fetchall():
                    item = json.loads(row[0])
                    if bodies and row[1]: item['body'] = json.loads(row[1])
                    result.append(item)
                return result
        finally: conn.close()








# Trusted process configuration and context; HTTP JSON never controls these.
from contextvars import ContextVar
from contextlib import contextmanager
_full_capture = ContextVar('diagnostic_full_capture', default=False)
_writer = None
_store = None
_writer_lock = threading.Lock()
_startup_errors = 0
_retention_owners = weakref.WeakSet()
_retention_errors = 0


@contextmanager
def trusted_full_capture():
    marker = _full_capture.set(True)
    try: yield
    finally: _full_capture.reset(marker)


def configured_store():
    """Reader creation never starts producers, migrates schema, or enables capture."""
    global _store
    if _store is None:
        import pymysql
        from app.agent.session_mysql import config
        cfg = config()
        _store = MySQLDiagnosticStore(partial(connect_mysql,cfg))
    return _store


def configured_writer():
    global _writer, _startup_errors
    if os.getenv('YINGJI_DIAGNOSTIC_MYSQL', '0' if os.getenv('SESSION_STORAGE_BACKEND') == 'sqlite' else '1') != '1': return None
    with _writer_lock:
        if _writer is None:
            try:
                store = configured_store()
                initialized=store.initialize()
                _writer = BatchWriter(store)
                import uuid
                _writer.submit({'event_id':'schema:'+uuid.uuid4().hex,'trace_id':'','kind':'maintenance',
                                'event':'diagnostic.schema.checked','name_zh':'核验诊断存储结构',
                                'timestamp_ns':time.time_ns(),'result':initialized})
                import atexit
                consumer = NativeConsumer(_writer)
                _writer.native_consumer = consumer
                atexit.register(consumer.close)
            except Exception:
                _startup_errors += 1
        return _writer


def new_session(trace_id, run_id):
    writer = configured_writer()
    return DiagnosticSession(trace_id, run_id, writer, full=_full_capture.get()) if writer else None


def health():
    return {'enabled': _writer is not None, 'startup_errors': _startup_errors, 'retention_errors':_retention_errors,
            'schema_initialization':getattr(_store,'initialization',None),
            **(_writer.health() if _writer else {}), 'ready_for_acceptance': False}




_PRIVATE_FIELDS = {'events', 'diagnostic_view', 'trace', 'observability', 'llm_calls', 'diagnostics', 'rawsql', 'raw_sql',
                   'sql', 'generated_sql', 'executed_sql', '_diagnostic_body', 'node_trace'}


def public_payload(value, *, _schema='envelope'):
    """Project only known API envelopes; rows/evidence/arbitrary JSON are opaque."""
    if isinstance(value, (list, tuple)):
        return [public_payload(item, _schema=_schema) for item in value]
    if not isinstance(value, dict): return value
    children = {
        'envelope': {'result':'envelope', 'results':'task', 'tasks':'task', 'turns':'turn',
                     'interrupted_runs':'envelope', 'run':'envelope', 'history':'turn', 'plan':'plan'},
        'turn': {'result':'envelope'},
        'task': {'observation':'observation', 'result':'envelope', 'inputs':'task_inputs'},
        'task_inputs': {},
        'plan': {'candidate_solution':'candidate_solution'},
        'candidate_solution': {'tasks':'task'},
        'observation': {'data':'observation_data'},
        'observation_data': {'query':'query'},
        'query': {},
    }[_schema]
    result = {}
    for key, item in value.items():
        if key.lower() in _PRIVATE_FIELDS or (_schema == 'query' and key == 'params'): continue
        result[key] = public_payload(item, _schema=children[key]) if key in children else item
    return result


def can_read_diagnostics(auth):
    return getattr(getattr(auth, 'role', None), 'value', None) in {'admin', 'developer'}


def read_diagnostics(trace_id, run_id):
    from app.observability.reconcile import reconcile
    import uuid
    if _writer is None and os.getenv('YINGJI_DIAGNOSTIC_READ', '1') == '0':
        return {'collection_status':'disabled', 'records':[], 'ready_for_acceptance':False}
    try:
        store = _writer.store if _writer is not None else configured_store()
        records = store.read_trace(trace_id, run_id=run_id, bodies=True)
    except Exception as exc:
        return {'collection_status':'unavailable', 'records':[], 'error_type':type(exc).__name__,
                'reason':'诊断历史存储当前不可读取', 'ready_for_acceptance':False}
    local = _writer.health(trace_id) if _writer else {'current_pending':0}
    if _writer is not None:
        from app.observability.bootstrap import _installer
        local['source_alive'] = trace_id in _writer.sessions and _installer.monitor is not None
    history = [row for row in records if row.get('kind') == 'reconcile']
    for key in ('wait_timeout_total','permanent_drop_total','write_error_total'):
        local[key] = max([local.get(key,0)] + [row.get(key,0) for row in history])
    report = reconcile(records, health=local)
    version = uuid.uuid4().hex
    snapshot = {'event_id':'reconcile:' + version, 'kind':'reconcile', 'trace_id':trace_id,
                'run_id':run_id, 'version':version, 'timestamp_ns':time.time_ns(), **report}
    try:
        if _writer is not None: saved = _writer.submit(snapshot)
        else:
            store.write_batch([snapshot])
            saved = True
    except Exception: saved = False
    if not saved:
        report['warnings'].append('reconcile_snapshot_not_saved')
        if report['collection_status'] == 'complete': report['collection_status'] = 'complete_with_warnings'
    return {**report, 'records':records, 'version':version, 'snapshot_enqueued':saved,
            'service_health':health()}


def audit_diagnostic_action(trace_id, run_id, action, actor):
    if os.getenv('YINGJI_DIAGNOSTIC_READ', '1') == '0': return False
    import uuid
    row = {'event_id':'audit:' + uuid.uuid4().hex, 'kind':'audit', 'trace_id':trace_id,
           'run_id':run_id,'action':action,'actor_key_id':actor,'timestamp_ns':time.time_ns()}
    try:
        if _writer is not None: return _writer.submit(row)
        configured_store().write_batch([row])
        return True
    except Exception: return False


def trusted_model_entry(kind):
    """Give trusted local model scripts the same Trace/producer pipeline."""
    from functools import wraps
    def decorate(fn):
        @wraps(fn)
        def run(*args, **kwargs):
            from app.infra.model_policy import model_event_emit
            if model_event_emit.get() is not None: return fn(*args, **kwargs)
            import uuid
            from app.observability.runtime import request_context
            from app.observability.integration import execution_scope
            from app.agent.trace import Trace
            run_id = kind + '-' + uuid.uuid4().hex
            with request_context() as context, execution_scope(run_id=run_id), trusted_full_capture():
                trace = Trace(context.trace_id, run_id)
                marker = model_event_emit.set(trace.emit)
                status = 'success'
                try:
                    trace.emit('evaluation.case.started', case_id=kwargs.get('case_id'), metric=kwargs.get('metric'), entry_kind=kind)
                    return fn(*args, **kwargs)
                except BaseException:
                    status = 'failed'
                    raise
                finally:
                    trace.emit('answer.completed', status=status)
                    model_event_emit.reset(marker)
        return run
    return decorate


def register_retention_owner(runtime_store):
    _retention_owners.add(runtime_store)


def deliver_diagnostic_jobs(store, writer=None):
    """Bounded durable outbox delivery; acknowledgement follows diagnostic commit."""
    global _retention_errors
    for owner in list(_retention_owners):
        try:
            for job_id, record in owner.pending_diagnostic_jobs(16):
                if record.get('kind') == 'retention_request' and writer is not None:
                    with writer.condition: session = writer.sessions.get(record['trace_id'])
                    if session and (session.pending_models or session.pending_tasks or session.pending_transactions): continue
                    from app.observability.bootstrap import _installer
                    if _installer.monitor and _installer.monitor.trace_window(record['trace_id'])['active_calls']: continue
                store.write_batch([record])
                owner.ack_diagnostic_job(job_id)
        except Exception: _retention_errors += 1


def expired_diagnostic_run(run_id, auth):
    if not can_read_diagnostics(auth): return None
    if os.getenv('YINGJI_DIAGNOSTIC_READ', '1') == '0':
        return {'collection_status':'unavailable','reason':'diagnostic_history_read_disabled'}
    from app.agent.session_db import RuntimeStore
    try: records = configured_store().expired_run(run_id)
    except Exception:
        return {'collection_status':'unavailable','reason':'diagnostic_history_store_unavailable'}
    for record in records:
        if auth.can_access_tenant(record['tenant_id']) and RuntimeStore.scope_allows(record['access_scope'], auth.data_scope()):
            return {'run_id':run_id,'trace_id':record['trace_id'],'collection_status':'expired',
                    'message':'记录已过期','expired_at':record['expired_at'],'cleanup':record['cleanup']}
    return None


def legacy_diagnostic_trace(run_id, auth, runtime, repository):
    """Bounded compatibility read; modern lifecycle evidence always wins."""
    missing={'collection_status':'unknown','message':'没有可授权的历史记录'}
    unavailable={'collection_status':'unavailable','message':'历史记录状态当前不可确认'}
    if not can_read_diagnostics(auth): return 403,missing
    if os.getenv('YINGJI_DIAGNOSTIC_READ','1')=='0': return 503,unavailable
    try:
        state=runtime.diagnostic_history_state(run_id)
        if state['pending']: return 503,unavailable
        store=configured_store()
        expired=store.expired_run(run_id)
        for record in expired:
            if auth.can_access_tenant(record['tenant_id']) and runtime.scope_allows(record['access_scope'],auth.data_scope()):
                return 410,{'run_id':run_id,'trace_id':record['trace_id'],'collection_status':'expired','message':'记录已过期','expired_at':record['expired_at']}
        if expired or store.has_run_owner(run_id): return 404,missing
        header=repository.get_run_header(run_id)
        if header is None or not auth.can_access_tenant(header['tenant_id']): return 404,missing
        if not runtime.scope_allows(state['access_scope'],auth.data_scope()): return 403,missing
        timestamp=header.get('completed_at') or header.get('started_at')
        if not isinstance(timestamp,(int,float)) or not 0 <= time.time()-timestamp <= runtime.run_days*86400:
            return 410,{'collection_status':'expired','message':'历史记录已过期或保留时间不可确认'}
        payload=repository.get_full_trace(run_id)
        if not payload or (payload.get('run') or {}).get('tenant_id')!=header['tenant_id']:
            return 503,unavailable
        payload=Redactor(header.get('trace_id') or run_id).clean(payload)
        payload['diagnostics']={'collection_status':'unknown','collection_scope':'legacy_version',
                                'ready_for_acceptance':False,'message':'历史版本未采集新字段'}
        return 200,payload
    except Exception: return 503,unavailable

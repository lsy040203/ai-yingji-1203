"""MySQL authority, sharing the tested RuntimeStore business transaction semantics.

One non-reconnecting connection owns both GET_LOCK and every transaction. Losing
it fails closed until service restart; no second connection can outlive its owner.
"""
from __future__ import annotations
import hashlib
import os
import re
import threading
import pymysql
from app.observability.runtime import traced
from .session_db import RuntimeStore, StorageError, StorageOwnershipLost

TABLES = ('sessions', 'runs', 'turns', 'access_scope', 'events', 'diagnostic_jobs')
DDL = {
 'diagnostic_jobs': 'id CHAR(64) PRIMARY KEY, run_id VARBINARY(1024), record LONGTEXT NOT NULL',
 'sessions': 'tenant VARBINARY(1024), sid VARBINARY(1024), updated DOUBLE, pending LONGTEXT, summary LONGTEXT, PRIMARY KEY(tenant,sid)',
 'runs': 'id VARBINARY(1024) PRIMARY KEY, tenant VARBINARY(1024), sid VARBINARY(1024), status VARCHAR(32), started DOUBLE, ended DOUBLE, result LONGTEXT, question LONGTEXT, trace_id TEXT, INDEX runs_session(tenant(255),sid(255),status)',
 'turns': 'tenant VARBINARY(1024), sid VARBINARY(1024), ordinal BIGINT, run_id VARBINARY(1024) UNIQUE, question LONGTEXT, result LONGTEXT, PRIMARY KEY(tenant,sid,ordinal)',
 'access_scope': 'kind VARBINARY(32), owner VARBINARY(2048), scope LONGTEXT, PRIMARY KEY(kind,owner)',
 'events': 'run_id VARBINARY(1024), seq BIGINT, record LONGTEXT, PRIMARY KEY(run_id,seq)',
}

def config():
    return dict(host=os.getenv('OPS_MYSQL_HOST','127.0.0.1'), port=int(os.getenv('OPS_MYSQL_PORT','3306')),
                database=os.getenv('OPS_MYSQL_DATABASE','yingji_ops'), user=os.getenv('OPS_MYSQL_USER','yingji_ops_rw'),
                password=os.getenv('OPS_MYSQL_PASSWORD',''))

def translate(sql):
    # Only trusted, fixed RuntimeStore SQL is accepted. Quoted literals are kept.
    parts = re.split("('(?:''|[^'])*')", sql)
    for i in range(0, len(parts), 2):
        parts[i] = re.sub(r'\b(' + '|'.join(TABLES) + r')\b', lambda m: 'runtime_' + m[0], parts[i]).replace('?', '%s')
    sql = ''.join(parts).replace('BEGIN IMMEDIATE', 'START TRANSACTION')
    sql = sql.replace('INSERT OR REPLACE', 'REPLACE')
    if 'INSERT OR IGNORE' in sql:
        sql = sql.replace('INSERT OR IGNORE', 'INSERT') + ' ON DUPLICATE KEY UPDATE run_id=run_id'
    sql = re.sub(r"json_extract\(([^,]+),('\$\[\d+\]')\)", r'JSON_UNQUOTE(JSON_EXTRACT(CONVERT(\1 USING utf8mb4),\2))', sql)
    return sql

class Row(dict):
    def __getitem__(self, key):
        return list(self.values())[key] if isinstance(key, int) else super().__getitem__(key)

class Result:
    def __init__(self, cursor):
        self.rowcount = cursor.rowcount
        names = [c[0] for c in cursor.description] if cursor.description else []
        self.rows = [Row(zip(names, [v.decode('utf-8') if isinstance(v, bytes) else v for v in row])) for row in cursor.fetchall()] if names else []
        self.position = 0
    def fetchone(self):
        if self.position >= len(self.rows): return None
        row = self.rows[self.position]; self.position += 1
        return row
    def fetchall(self):
        rows = self.rows[self.position:]; self.position = len(self.rows); return rows
    def __iter__(self): return iter(self.fetchall())

class Connection:
    def __init__(self, store): self.store = store
    def execute(self, sql, args=()):
        try:
            self.store.check_owner()
            with self.store.owner.cursor() as cursor:
                cursor.execute(translate(sql), args)
                return Result(cursor)
        except pymysql.MySQLError as exc:
            if not self.store.owner or not self.store.owner.open or (exc.args and exc.args[0] in (0, 2006, 2013, 2055)):
                self.store.lose_owner(exc)
            raise StorageError('会话MySQL存储不可用，请检查连接；连接丢失后需重启服务') from exc
    def commit(self):
        try: self.store.owner.commit()
        except pymysql.MySQLError as exc:
            self.store.lose_owner(exc)
    def rollback(self):
        if self.store.owner and self.store.owner.open:
            try: self.store.owner.rollback()
            except pymysql.MySQLError as exc: self.store.lose_owner(exc)
    def close(self): pass  # Lifetime belongs to the store, never a transaction.
    def __enter__(self): self.store.lock.acquire(); return self
    def __exit__(self, kind, value, tb):
        try:
            if kind: self.rollback()
            else: self.commit()
        finally: self.store.lock.release()

class MySQLRuntimeStore(RuntimeStore):
    @traced("agent.session_mysql.initialize", "装配MySQL会话存储")
    def __init__(self, *, recover=True):
        self.lock = threading.RLock()
        self.tokens = {}; self.pending_failures = {}
        self.session_locks = [threading.RLock() for _ in range(256)]
        self.session_days = float(os.getenv('SESSION_RETENTION_DAYS','90'))
        self.run_days = float(os.getenv('RUN_RETENTION_DAYS','30'))
        self.max_sessions = int(os.getenv('SESSION_MAX_COUNT','10000'))
        self.max_runs = int(os.getenv('RUN_MAX_COUNT','100000'))
        if min(self.session_days,self.run_days,self.max_sessions,self.max_runs) <= 0:
            raise StorageError('持久化保留期和容量必须为正数')
        cfg = config()
        self.lock_name = 'yingji-runtime-' + hashlib.sha256(cfg['database'].encode()).hexdigest()[:40]
        self.owner = None
        self.ownership_lost = False
        try:
            self.owner = pymysql.connect(**cfg, charset='utf8mb4', autocommit=False, connect_timeout=5, read_timeout=10, write_timeout=10)
            self.acquire_owner()
            with self.owner.cursor() as cur:
                # Never silently truncate identity keys on a permissive server.
                cur.execute("SET SESSION sql_mode=CONCAT_WS(',', @@sql_mode, 'STRICT_ALL_TABLES')")
                # Future schema refusal MUST precede all CREATE/ALTER statements.
                cur.execute("SHOW TABLES LIKE 'runtime_schema'")
                if cur.fetchone():
                    cur.execute('SELECT version FROM runtime_schema WHERE id=1')
                    row = cur.fetchone()
                    if row and row[0] != 1: raise StorageError('会话库版本不兼容，请使用对应版本恢复')
                cur.execute('CREATE TABLE IF NOT EXISTS runtime_schema(id INT PRIMARY KEY, version INT NOT NULL) ENGINE=InnoDB')
                for table, definition in DDL.items():
                    cur.execute(f'CREATE TABLE IF NOT EXISTS runtime_{table} ({definition}) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4')
                cur.execute('CREATE TABLE IF NOT EXISTS runtime_migrations(digest CHAR(64) PRIMARY KEY, counts LONGTEXT NOT NULL) ENGINE=InnoDB')
                cur.execute('INSERT INTO runtime_schema VALUES(1,1) ON DUPLICATE KEY UPDATE id=id')
            self.owner.commit()
            if recover:
                with self.transaction() as db: self.recover_interrupted(db)
            from app.observability.diagnostic import register_retention_owner
            register_retention_owner(self)
        except Exception as exc:
            self.close()
            if isinstance(exc, StorageError): raise
            raise StorageError('会话MySQL初始化失败，请检查配置、权限和单实例状态') from exc

    @traced("agent.session_mysql.acquire_owner", "获取MySQL会话独占所有权")
    def acquire_owner(self):
        with self.owner.cursor() as cur:
            cur.execute('SELECT GET_LOCK(%s,0)', (self.lock_name,))
            if cur.fetchone()[0] != 1:
                raise StorageError('会话MySQL已有其他服务进程持有，请保持单实例')

    @traced("agent.session_mysql.lose_owner", "终止失去所有权的会话存储")
    def lose_owner(self, cause=None):
        self.ownership_lost = True
        for token in list(self.tokens.values()): token.cancel('storage_owner_lost')
        self.close()
        raise StorageOwnershipLost('会话MySQL所有权丢失，服务需要重启恢复；本次运行请重新发送') from cause

    @traced("agent.session_mysql.check_owner", "校验MySQL会话所有权")
    def check_owner(self):
        if self.ownership_lost or self.owner is None or not self.owner.open:
            self.lose_owner()
        try:
            with self.owner.cursor() as cur:
                cur.execute('SELECT IS_USED_LOCK(%s)=CONNECTION_ID()', (self.lock_name,))
                if cur.fetchone()[0] != 1: self.lose_owner()
        except pymysql.MySQLError as exc:
            self.lose_owner(exc)

    def connect(self): return Connection(self)

    def close(self):
        if self.owner is not None:
            self.owner.close()
            self.owner = None

    def trace_payload(self, record):
        payload = super().trace_payload(record)
        if payload: payload['observability']['business_events'] = 'mysql'
        return payload

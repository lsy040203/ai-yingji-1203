"""SQLite 平台存储与幂等迁移。

数据库路径取 EVAL_WEB_DB（相对 evals/ 解析，默认 evals/var/platform.db）。
平台库包含三张业务表 environments / batches / jobs 与 schema_version 表；
当前不含账号、会话与审计表。

迁移：按 schema_version 表逐版执行，可重复调用且幂等；启动时由 server.py 调用 init_db()。
v2 在 v1 的表结构上追加（不修改 v1 定义）：jobs 增加进度、取消标记与结果三列，供持久化任务队列使用。
v3 在 v1/v2 的表结构上追加：batches 增加可空的 environment_id 与索引，供被测环境管理
判断哪些环境被排队/执行中的批次引用；不修改既有列，也不加外键（删除环境后历史批次保留快照）。
v4 在 v1/v2/v3 的表结构上追加：batches 增加可空的 dataset_version（发起时冻结评测集版本）、
check_result（前置检查结构化结果 JSON，含逐条原因）与 config_fingerprint（前置检查读取的被测系统
配置指纹开始值），供批次发起与执行监控；只追加列，不改变既有列与约束。
连接：SQLite 连接不跨线程共享，connect() 每次新建连接（ThreadingHTTPServer 的请求各自使用）；
      需要多条语句原子写入时用 transaction()。

用法：
    from evalweb import store
    store.init_db()
    rows = store.query('SELECT name FROM environments ORDER BY name')
    with store.transaction() as conn:
        conn.execute('UPDATE batches SET status = ? WHERE name = ?', ('running', name))
"""
from __future__ import annotations

import contextlib
import logging
import sqlite3
from pathlib import Path

from evalkit import common

LOG = logging.getLogger('evalweb.store')

SCHEMA_VERSION = 4
DEFAULT_DB = 'var/platform.db'
BUSINESS_TABLES = ('environments', 'batches', 'jobs')

_BUSY_TIMEOUT_S = 5.0

_SCHEMA_VERSION_DDL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version    INTEGER PRIMARY KEY,
    applied_at TEXT    NOT NULL
)
"""

# JSON 字段以 TEXT 存放（JSON 字符串），时间字段为 ISO 8601 文本。
_MIGRATION_1 = (
    """CREATE TABLE environments (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        name         TEXT    NOT NULL UNIQUE,
        base_url     TEXT    NOT NULL,
        api_key      TEXT    NOT NULL DEFAULT '',
        rate_per_min INTEGER NOT NULL DEFAULT 10 CHECK (rate_per_min >= 0),
        note         TEXT    NOT NULL DEFAULT '',
        last_check   TEXT,
        created_at   TEXT    NOT NULL,
        updated_at   TEXT    NOT NULL
    )""",
    """CREATE TABLE batches (
        name                 TEXT PRIMARY KEY,
        environment_snapshot TEXT NOT NULL DEFAULT '{}',
        mode                 TEXT NOT NULL CHECK (mode IN ('formal', 'debug')),
        selected_cases       TEXT,
        repeat               INTEGER NOT NULL DEFAULT 1 CHECK (repeat >= 1),
        case_timeout_s       REAL    NOT NULL DEFAULT 180.0,
        review_random        INTEGER NOT NULL DEFAULT 10 CHECK (review_random >= 0),
        status               TEXT    NOT NULL DEFAULT 'queued',
        progress_done        INTEGER NOT NULL DEFAULT 0,
        progress_total       INTEGER NOT NULL DEFAULT 0,
        message              TEXT    NOT NULL DEFAULT '',
        created_by           TEXT,
        created_at           TEXT    NOT NULL,
        started_at           TEXT,
        ended_at             TEXT
    )""",
    """CREATE TABLE jobs (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        kind       TEXT NOT NULL CHECK (kind IN ('run', 'score', 'freeze')),
        target     TEXT,
        params     TEXT NOT NULL DEFAULT '{}',
        status     TEXT NOT NULL DEFAULT 'queued',
        created_by TEXT,
        created_at TEXT NOT NULL,
        started_at TEXT,
        ended_at   TEXT,
        message    TEXT NOT NULL DEFAULT ''
    )""",
    'CREATE INDEX idx_batches_status ON batches (status)',
    'CREATE INDEX idx_batches_created_at ON batches (created_at)',
    'CREATE INDEX idx_jobs_status ON jobs (status)',
    'CREATE INDEX idx_jobs_created_at ON jobs (created_at)',
)

# v2：任务队列所需字段。progress 存最新一步进度 JSON；cancel_requested 为取消标记（0/1）；
# result 存任务结束时的结果摘要 JSON。只追加列，不改变 v1 的既有列与约束。
_MIGRATION_2 = (
    "ALTER TABLE jobs ADD COLUMN progress TEXT NOT NULL DEFAULT '{}'",
    'ALTER TABLE jobs ADD COLUMN cancel_requested INTEGER NOT NULL DEFAULT 0',
    'ALTER TABLE jobs ADD COLUMN result TEXT',
)

# v3：被测环境管理所需字段。batches 只追加可空的 environment_id 与索引，供 ENV-03 判断
# “该环境是否有排队/执行中的批次”；不加外键，删除环境后历史批次仍保留 environment_snapshot。
_MIGRATION_3 = (
    'ALTER TABLE batches ADD COLUMN environment_id INTEGER',
    'CREATE INDEX idx_batches_environment_id ON batches (environment_id)',
)

# v4：批次发起与执行监控所需字段。dataset_version 记录批次执行时的冻结评测集版本；
# check_result 保存前置检查的逐项结构化结果（拒绝执行时也保留原因）；config_fingerprint 为
# 前置检查读取的被测系统配置指纹（批次开始值），结束值随 batch.json 落盘。
_MIGRATION_4 = (
    'ALTER TABLE batches ADD COLUMN dataset_version TEXT',
    "ALTER TABLE batches ADD COLUMN check_result TEXT NOT NULL DEFAULT '{}'",
    'ALTER TABLE batches ADD COLUMN config_fingerprint TEXT',
)

MIGRATIONS = (
    (1, '初始表：environments / batches / jobs', _MIGRATION_1),
    (2, '任务队列：jobs 增加 progress / cancel_requested / result', _MIGRATION_2),
    (3, '被测环境：batches 增加 environment_id 与索引', _MIGRATION_3),
    (4, '批次执行：batches 增加 dataset_version / check_result / config_fingerprint', _MIGRATION_4),
)


class StoreError(RuntimeError):
    """平台存储不可用（版本不匹配、迁移失败等）。"""


# ------------------------------------------------------------------ paths and connections
def db_path() -> Path:
    """平台数据库路径：EVAL_WEB_DB 相对 evals/ 解析，默认 evals/var/platform.db。"""
    raw = (common.setting('EVAL_WEB_DB', DEFAULT_DB) or '').strip()
    path = Path(raw or DEFAULT_DB).expanduser()
    return path if path.is_absolute() else (common.EVAL_ROOT / path).resolve()


def db_path_label() -> str:
    """数据库位置的展示文本（相对 evals/，便于日志与页面展示）。"""
    path = db_path()
    try:
        return f'evals/{path.relative_to(common.EVAL_ROOT)}'
    except ValueError:
        return str(path)


@contextlib.contextmanager
def connect():
    """打开一个 SQLite 连接（自动提交模式；with 结束时关闭）。"""
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=_BUSY_TIMEOUT_S, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA busy_timeout = %d' % int(_BUSY_TIMEOUT_S * 1000))
        conn.execute('PRAGMA foreign_keys = ON')
        yield conn
    finally:
        conn.close()


@contextlib.contextmanager
def transaction():
    """写事务：正常结束提交，异常回滚。"""
    with connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            yield conn
        except BaseException:
            conn.execute('ROLLBACK')
            raise
        else:
            conn.execute('COMMIT')


def now_iso() -> str:
    """平台统一时间戳（本地时区 ISO 8601）。"""
    return common.now_iso()


# ------------------------------------------------------------------ migrations
def _current_version(conn) -> int:
    row = conn.execute('SELECT MAX(version) AS version FROM schema_version').fetchone()
    return int(row['version']) if row is not None and row['version'] is not None else 0


def _apply_migration(conn, version, label, statements):
    LOG.info('应用数据库迁移 v%d：%s', version, label)
    conn.execute('BEGIN IMMEDIATE')
    try:
        for statement in statements:
            conn.execute(statement)
        conn.execute('INSERT INTO schema_version (version, applied_at) VALUES (?, ?)', (version, now_iso()))
        conn.execute('COMMIT')
    except BaseException:
        conn.execute('ROLLBACK')
        raise


def _prepare_directory(path: Path):
    """平台存储目录：不存在则创建（权限 700）；既有目录不改权限，避免影响用户自带目录。"""
    created = not path.exists()
    path.mkdir(parents=True, exist_ok=True)
    if not created:
        return
    try:
        path.chmod(0o700)
    except OSError:
        LOG.warning('无法收紧目录权限：%s', path)


def _secure_files(path: Path):
    """数据库文件含被测环境 Key，权限收紧到 600。"""
    for candidate in (path, path.with_name(path.name + '-wal'), path.with_name(path.name + '-shm')):
        try:
            if candidate.exists():
                candidate.chmod(0o600)
        except OSError:
            LOG.warning('无法收紧文件权限：%s', candidate)


def init_db() -> dict:
    """初始化 / 迁移平台数据库；幂等，可重复调用。返回本次启动的摘要。"""
    path = db_path()
    _prepare_directory(path.parent)
    with connect() as conn:
        conn.execute('PRAGMA journal_mode = WAL')
        conn.execute('PRAGMA synchronous = NORMAL')
        conn.execute(_SCHEMA_VERSION_DDL)
        current = _current_version(conn)
        if current > SCHEMA_VERSION:
            raise StoreError(
                f'平台数据库 schema v{current} 高于本版支持的 v{SCHEMA_VERSION}：{path}，请升级平台代码或改用其他 EVAL_WEB_DB')
        applied = []
        for version, label, statements in MIGRATIONS:
            if version <= current:
                continue
            _apply_migration(conn, version, label, statements)
            applied.append({'version': version, 'label': label})
        conn.execute('PRAGMA user_version = %d' % SCHEMA_VERSION)
    _secure_files(path)
    version = schema_version()
    if applied:
        LOG.info('平台数据库已初始化：%s（schema v%d，已应用迁移 %s）',
                 path, version, '、'.join(f"v{item['version']}" for item in applied))
    else:
        LOG.info('平台数据库已就绪：%s（schema v%d，无待执行迁移）', path, version)
    return {'path': path, 'schema_version': version, 'applied': applied, 'previous_version': current}


def schema_version() -> int:
    """当前数据库 schema 版本；空库 / 未初始化时返回 0。"""
    with connect() as conn:
        return _current_version(conn)


def table_names() -> list[str]:
    """数据库中的业务表名（不含 sqlite_ 内部表）。"""
    rows = query("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
    return [row['name'] for row in rows]


def health() -> dict:
    """数据库健康检查：可连接、三张业务表与 schema_version 齐全、版本符合。"""
    result = {'ok': False, 'state': 'error', 'schema_version': None, 'detail': ''}
    try:
        with connect() as conn:
            tables = {row['name'] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").fetchall()}
            row = conn.execute('SELECT MAX(version) AS version FROM schema_version').fetchone()
    except (sqlite3.Error, OSError) as exc:
        result['detail'] = f'{type(exc).__name__}: {exc}'
        return result
    version = int(row['version']) if row is not None and row['version'] is not None else 0
    missing = [name for name in BUSINESS_TABLES + ('schema_version',) if name not in tables]
    if missing:
        result.update(schema_version=version or None, detail='缺少表：' + '、'.join(missing))
        return result
    if version != SCHEMA_VERSION:
        result.update(schema_version=version, detail=f'schema v{version}，期望 v{SCHEMA_VERSION}')
        return result
    result.update(ok=True, state='ok', schema_version=version)
    return result


# ------------------------------------------------------------------ query helpers
def query(sql, params=()) -> list[dict]:
    """查询多行，返回字典列表（JSON 可序列化）。"""
    with connect() as conn:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]


def query_one(sql, params=()) -> dict | None:
    """查询单行，返回字典或 None。"""
    with connect() as conn:
        row = conn.execute(sql, params).fetchone()
        return dict(row) if row is not None else None


def scalar(sql, params=(), default=None):
    """查询单个值（第一行第一列），空结果返回 default。"""
    with connect() as conn:
        row = conn.execute(sql, params).fetchone()
        if row is None or row[0] is None:
            return default
        return row[0]


def execute(sql, params=()) -> dict:
    """执行单条写入（自动提交），返回 {'rowcount': ..., 'lastrowid': ...}。"""
    with connect() as conn:
        cursor = conn.execute(sql, params)
        return {'rowcount': cursor.rowcount, 'lastrowid': cursor.lastrowid}

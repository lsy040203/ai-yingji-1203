"""MySQL operations store (`yingji_ops`).

API keys, traces, audit events and the ops tables behind them live in a
separate MySQL database written by the runtime account `yingji_ops_rw`; the business
database keeps its SELECT-only account.

Design notes
------------
* Dependency-light: only `pymysql`; a missing driver is reported as `OpsStoreError`
  (`driver_missing`) instead of an `ImportError`.
* Thread-safe: no connection is shared between calls or threads. Every operation opens
  its own short-lived connection (`connect_timeout=3`, `charset=utf8mb4`,
  `autocommit=True`) and closes it again, so the threaded HTTP API can call the store
  freely.
* Every failure is surfaced as :class:`OpsStoreError`; raw `pymysql` exceptions never
  leak. Callers (e.g. `app.trace_repository`) decide whether to degrade.
* `available` reports *configuration* (host/database/user set); `health()["available"]`
  reports *reachability* (a `SELECT 1` actually succeeded).

Usage:
    store = OpsStore()
    store.ensure_schema()
    store.execute("SELECT 1", fetch=True)
"""
from __future__ import annotations

import os
import queue
import re
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "db" / "ops_schema.sql"
CONNECT_TIMEOUT = 3
#: Idle connections kept per store and reused across threads; 0 opens a new connection per call.
DEFAULT_POOL_SIZE = 4

try:  # pragma: no cover - environment dependent
    import pymysql
    from pymysql.cursors import DictCursor
except Exception:  # pragma: no cover - dependency missing
    pymysql = None  # type: ignore[assignment]
    DictCursor = None  # type: ignore[assignment]

#: Environment defaults, mirrored by `app.infra.settings.Settings`.
_ENV_DEFAULTS = {
    "host": ("OPS_MYSQL_HOST", "127.0.0.1"),
    "port": ("OPS_MYSQL_PORT", "3306"),
    "database": ("OPS_MYSQL_DATABASE", "yingji_ops"),
    "user": ("OPS_MYSQL_USER", "yingji_ops_rw"),
    "password": ("OPS_MYSQL_PASSWORD", ""),
}

_TABLE_RE = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?([A-Za-z0-9_]+)`?", re.IGNORECASE)

#: 增量迁移。`db/ops_schema.sql` 里只有
#: `CREATE TABLE IF NOT EXISTS`，对已经存在的库不会补列；MySQL 8 又没有
#: `ADD COLUMN IF NOT EXISTS`，所以这类改动在这里按 information_schema 判断后
#: 再执行，保证 `ensure_schema()` 反复调用是幂等的。
#: 结构：表名 -> [(列名, 列定义, 注释说明)]
COLUMN_MIGRATIONS: dict[str, list[tuple[str, str, str]]] = {
    "trace_runs": [
        ("intent", "VARCHAR(32) NULL", "意图"),
        ("intent_source", "VARCHAR(16) NULL", "意图来源 model/rule"),
        ("route_type", "VARCHAR(32) NULL", "路由类型"),
        ("task_count", "INT NULL", "任务数"),
        ("insufficient", "TINYINT NULL", "法规任务证据不足（拒答）"),
        ("clarify", "TINYINT NULL", "是否以澄清结束"),
        ("fallback_count", "INT NULL", "规则兜底次数"),
        ("prompt_tokens", "INT NULL", "输入 token 合计"),
        ("completion_tokens", "INT NULL", "输出 token 合计"),
        ("answer", "TEXT NULL", "回答原文（截断 4000 字）"),
    ],
}

#: 索引迁移：表名 -> [(索引名, 索引定义)]
INDEX_MIGRATIONS: dict[str, list[tuple[str, str]]] = {
    "trace_runs": [
        ("idx_runs_tenant_started", "(tenant_id, started_at)"),
        ("idx_runs_intent", "(intent)"),
    ],
}


from app.observability.runtime import traced

@dataclass
class OpsStoreError(RuntimeError):
    """Structured failure from the operations store.

    Attributes:
        code: stable machine-readable reason, e.g. ``not_configured``,
            ``driver_missing``, ``connect_failed``, ``query_failed``, ``schema_failed``.
        message: human-readable detail (never contains the password).
    """

    code: str
    message: str

    def __post_init__(self) -> None:
        RuntimeError.__init__(self, f"[{self.code}] {self.message}")


def split_statements(sql: str) -> list[str]:
    """Split a DDL script into single statements, dropping `--` line comments.

    The ops schema is plain DDL (no stored routines, no `DELIMITER`), so splitting on
    `;` is enough. Comments are removed first because they may contain `;`.
    """
    without_comments = "\n".join(line.split("--", 1)[0] for line in sql.splitlines())
    return [chunk.strip() for chunk in without_comments.split(";") if chunk.strip()]


def schema_tables(path: Path | str = SCHEMA_PATH) -> list[str]:
    """Table names declared in the schema file (used for summaries and checks)."""
    text = Path(path).read_text(encoding="utf-8")
    seen: list[str] = []
    for statement in split_statements(text):  # comments are stripped by the splitter
        for name in _TABLE_RE.findall(statement):
            if name not in seen:
                seen.append(name)
    return seen


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


class OpsStore:
    """Small MySQL client for the operations database. Never raises from `__init__`."""

    def __init__(self, settings: Any | None = None) -> None:
        """Read connection settings from `app.infra.settings`; fall back to the env.

        Any failure while resolving settings leaves the store unconfigured instead of
        raising, so a broken ops configuration cannot take the API down at import time.
        """
        config: Any | None = None
        if settings is not None:
            config = settings
        else:
            try:
                from .infra.settings import get_settings

                config = get_settings()
            except Exception:
                config = None

        def value(field: str) -> str:
            env_name, default = _ENV_DEFAULTS[field]
            if config is not None:
                raw = getattr(config, f"ops_mysql_{field}", None)
                if raw is not None:  # explicitly injected settings win, even if empty
                    return _text(raw)
            raw = os.getenv(env_name)
            return _text(raw) if raw not in (None, "") else default

        self._host = value("host")
        self._database = value("database")
        self._user = value("user")
        self._password = value("password")
        try:
            self._port = int(value("port") or _ENV_DEFAULTS["port"][1])
        except (TypeError, ValueError):
            self._port = int(_ENV_DEFAULTS["port"][1])
        try:
            pool_size = max(0, int(os.getenv("OPS_MYSQL_POOL_SIZE", DEFAULT_POOL_SIZE)))
        except ValueError:
            pool_size = DEFAULT_POOL_SIZE
        # Shared across threads (the HTTP server starts a thread per request); pymysql
        # connections are not thread-safe, so a connection is owned by one caller at a time.
        self._idle: queue.LifoQueue = queue.LifoQueue(maxsize=pool_size) if pool_size else None

    # ------------------------------------------------------------------ config

    @property
    def available(self) -> bool:
        """True when host/database/user are configured (not a connectivity check)."""
        return bool(self._host and self._database and self._user)

    @property
    def database(self) -> str:
        return self._database

    @property
    def connect_kwargs(self) -> dict[str, Any]:
        """Connection parameters without the password (safe to log)."""
        return {
            "host": self._host,
            "port": self._port,
            "user": self._user,
            "database": self._database,
            "charset": "utf8mb4",
            "connect_timeout": CONNECT_TIMEOUT,
        }

    # ------------------------------------------------------------- connections

    @traced('app.ops_store.opsstore.connect', '连接运维数据库')
    def connect(self):
        """Open a new `pymysql` connection (utf8mb4, autocommit, 3s connect timeout)."""
        if not self.available:
            raise OpsStoreError(
                "not_configured",
                "OPS_MYSQL_HOST / OPS_MYSQL_DATABASE / OPS_MYSQL_USER 未配置",
            )
        if pymysql is None:  # pragma: no cover - dependency missing
            raise OpsStoreError("driver_missing", "pymysql 不可用，请先安装依赖")
        try:
            return pymysql.connect(
                host=self._host,
                port=self._port,
                user=self._user,
                password=self._password,
                database=self._database,
                charset="utf8mb4",
                autocommit=True,
                connect_timeout=CONNECT_TIMEOUT,
            )
        except Exception as exc:  # pymysql raises several unrelated error types
            raise OpsStoreError(
                "connect_failed",
                f"连接 {self._host}:{self._port}/{self._database} (user={self._user}) 失败: "
                f"{type(exc).__name__}: {exc}",
            ) from exc

    @contextmanager
    def _connection(self) -> Iterator[Any]:
        """Borrow a pooled connection (autocommit, so no transaction spans two borrowers).

        A pooled connection is pinged before reuse and replaced when the server has
        dropped it. A connection that raised while borrowed is closed, never returned.
        """
        conn = self._checkout()
        healthy = False
        try:
            yield conn
            healthy = True
        finally:
            if healthy and self._idle is not None:
                try:
                    self._idle.put_nowait(conn)
                    conn = None
                except queue.Full:
                    pass
            if conn is not None:
                self._close_quietly(conn)

    def _checkout(self):
        while self._idle is not None:
            try:
                conn = self._idle.get_nowait()
            except queue.Empty:
                break
            try:
                conn.ping(reconnect=False)
                return conn
            except Exception:  # dropped by the server (wait_timeout, restart, network)
                self._close_quietly(conn)
        return self.connect()

    @staticmethod
    def _close_quietly(conn) -> None:
        try:
            conn.close()
        except Exception:  # pragma: no cover - closing must never mask the error
            pass

    def close(self) -> None:
        """Close every idle pooled connection; later calls open new ones on demand."""
        while self._idle is not None:
            try:
                self._close_quietly(self._idle.get_nowait())
            except queue.Empty:
                return

    # ------------------------------------------------------------------ queries

    @traced('app.ops_store.opsstore.execute', '执行运维数据库语句')
    def execute(self, sql: str, params: Iterable[Any] = (), *, fetch: bool = False):
        """Run one statement.

        Args:
            sql: statement with `%s` placeholders (DB-API style). A literal percent sign
                must be passed as a parameter or escaped as `%%`.
            params: positional parameters.
            fetch: return `list[dict]` (one dict per row) instead of the row count.

        Returns:
            `list[dict]` when `fetch=True`, otherwise the affected row count.

        Raises:
            OpsStoreError: on any connection or execution failure.
        """
        with self._connection() as conn:
            try:
                cursor = conn.cursor(DictCursor) if fetch else conn.cursor()
                with cursor:
                    cursor.execute(sql, tuple(params or ()))
                    if fetch:
                        return [dict(row) for row in cursor.fetchall()]
                    return cursor.rowcount
            except OpsStoreError:
                raise
            except Exception as exc:
                raise OpsStoreError(
                    "query_failed",
                    f"{type(exc).__name__}: {exc} | sql={_one_line(sql)}",
                ) from exc

    @traced('app.ops_store.opsstore.executemany', '批量执行运维数据库语句')
    def executemany(self, sql: str, rows: Iterable[Iterable[Any]]) -> int:
        """Bulk-insert `rows`; returns the affected row count (0 for an empty input)."""
        batch = [tuple(row) for row in rows or ()]
        if not batch:
            return 0
        with self._connection() as conn:
            try:
                with conn.cursor() as cursor:
                    cursor.executemany(sql, batch)
                    return cursor.rowcount
            except Exception as exc:
                raise OpsStoreError(
                    "query_failed",
                    f"{type(exc).__name__}: {exc} | sql={_one_line(sql)} | rows={len(batch)}",
                ) from exc

    # ------------------------------------------------------------------- schema

    @traced('app.ops_store.opsstore.ensure_schema', '确保运维表结构')
    def ensure_schema(self, path: Path | str = SCHEMA_PATH) -> int:
        """Apply `db/ops_schema.sql` (idempotent) and run the incremental migrations.

        Returns the number of DDL statements applied (schema statements + migrations).

        The script only contains `CREATE TABLE IF NOT EXISTS`, so it is safe to call on
        every start; `migrate()` then adds the columns/indexes that older databases are
        missing. It never creates the database or the account.
        """
        schema_file = Path(path)
        if not schema_file.is_file():
            raise OpsStoreError("schema_missing", f"未找到 schema 文件: {schema_file}")
        statements = split_statements(schema_file.read_text(encoding="utf-8"))
        if not statements:
            raise OpsStoreError("schema_missing", f"schema 文件为空: {schema_file}")
        with self._connection() as conn:
            for statement in statements:
                try:
                    with conn.cursor() as cursor:
                        cursor.execute(statement)
                except Exception as exc:
                    raise OpsStoreError(
                        "schema_failed",
                        f"{type(exc).__name__}: {exc} | sql={_one_line(statement)}",
                    ) from exc
        return len(statements) + len(self.migrate())

    # --------------------------------------------------------------- migrations

    @traced('app.ops_store.opsstore.migrate', '迁移运维表结构')
    def migrate(self) -> list[str]:
        """给已存在的库补上 `COLUMN_MIGRATIONS` / `INDEX_MIGRATIONS` 里的列和索引。

        幂等：先查 information_schema，缺什么补什么；判断不了（比如 information_schema
        不可读）时直接执行 ALTER，并把 MySQL 的“重复列/重复索引”错误当成已存在忽略。
        返回本次真正执行的 DDL 列表，便于启动日志说明“补了什么”。
        """
        applied: list[str] = []
        for table, columns in COLUMN_MIGRATIONS.items():
            for name, ddl, note in columns:
                if self.column_exists(table, name):
                    continue
                self._ddl_ignore_duplicate(f"ALTER TABLE `{table}` ADD COLUMN `{name}` {ddl}",
                                           "duplicate_column", f"{table}.{name}（{note}）")
                applied.append(f"{table}.{name}")
        for table, indexes in INDEX_MIGRATIONS.items():
            for name, definition in indexes:
                if self.index_exists(table, name):
                    continue
                self._ddl_ignore_duplicate(f"ALTER TABLE `{table}` ADD KEY `{name}` {definition}",
                                           "duplicate_index", f"{table}.{name}")
                applied.append(f"{table}:{name}")
        return applied

    def _ddl_ignore_duplicate(self, statement: str, kind: str, what: str) -> None:
        """执行一条 ALTER；重复列/重复索引说明并发的另一个进程已经加过，直接接受。"""
        try:
            self.execute(statement)
        except OpsStoreError as exc:
            message = str(exc)
            if "1060" in message or "1061" in message or "Duplicate" in message:
                return
            raise OpsStoreError(kind, f"迁移失败 [{what}]: {message}") from exc

    def column_exists(self, table: str, column: str) -> bool:
        try:
            return bool(self.execute(
                "SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s "
                "AND TABLE_NAME = %s AND COLUMN_NAME = %s LIMIT 1",
                (self._database, table, column), fetch=True))
        except OpsStoreError:
            return False        # 判断不了就让 ALTER 去试，重复列错误会被忽略

    def index_exists(self, table: str, index: str) -> bool:
        try:
            return bool(self.execute(
                "SELECT 1 FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = %s "
                "AND TABLE_NAME = %s AND INDEX_NAME = %s LIMIT 1",
                (self._database, table, index), fetch=True))
        except OpsStoreError:
            return False

    @traced('app.ops_store.opsstore.health', '检查运维数据库连通性')
    def health(self) -> dict[str, Any]:
        """Connection health; never raises.

        Returns:
            ``{"available": bool, "database": str, "error": str | None}`` where
            `available` means a `SELECT 1` succeeded on this call.
        """
        info: dict[str, Any] = {"available": False, "database": self._database, "error": None}
        if not self.available:
            info["error"] = "OPS_MYSQL_HOST / OPS_MYSQL_DATABASE / OPS_MYSQL_USER 未配置"
            return info
        try:
            with self._connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT 1")
                    cursor.fetchone()
        except OpsStoreError as exc:
            info["error"] = str(exc)
            return info
        except Exception as exc:  # defensive: health() must never raise
            info["error"] = f"{type(exc).__name__}: {exc}"
            return info
        info["available"] = True
        return info


def _one_line(sql: str, limit: int = 200) -> str:
    flat = " ".join(str(sql).split())
    return flat if len(flat) <= limit else flat[:limit] + "…"

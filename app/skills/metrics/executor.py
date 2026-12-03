"""Read-only SQL executors.

MySQLExecutor is the runtime data source. LocalMirrorExecutor
runs the same generated SQL against a SQLite copy of the exports and exists
only to verify SQL offline (scripts/build_local_mirror.py); it is never chosen
unless SQL_EXECUTOR=local_mirror is set explicitly.
"""
from __future__ import annotations

from app.observability.runtime import traced

import datetime as dt
import decimal
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Protocol

from ...infra.settings import ROOT, Settings, get_settings

MIRROR_PATH = ROOT / "data/cache/local_mirror.sqlite"
# PyMySQL 用 `sql % params` 绑定参数；SQL 里的 DATE_FORMAT('%Y-%m') 会被当成格式符。
_LITERAL_PERCENT = re.compile(r"(?<!%)%(?!s)")


def _escape_percent(sql: str) -> str:
    """Keep literal percent signs (DATE_FORMAT) away from PyMySQL's parameter formatter."""
    return _LITERAL_PERCENT.sub("%%", sql)


class ExecutorError(Exception):
    def __init__(self, code: str, message: str, retryable: bool):
        self.code, self.retryable = code, retryable
        super().__init__(message)


class SQLExecutor(Protocol):
    name: str

    def execute(self, sql: str, params: list[Any], timeout_ms: int) -> list[dict[str, Any]]: ...


def _deadline(timeout_ms):
    from ...infra.model_policy import model_deadline
    return min(time.monotonic() + timeout_ms / 1000, model_deadline.get() or float('inf'))


def _remaining(deadline):
    from ...infra.model_policy import check_cancel
    check_cancel()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ExecutorError("SQL_TIMEOUT", "SQL budget exhausted", True)
    return remaining


def _assert_read_only(sql: str) -> None:
    stripped = sql.strip()
    if not stripped.upper().startswith("SELECT") or ";" in stripped:
        raise ExecutorError("SQL_REJECTED", "only single SELECT statements are allowed", False)


def _jsonable(value: Any) -> Any:
    if isinstance(value, decimal.Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat(sep=" ") if isinstance(value, dt.datetime) else value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


class MySQLExecutor:
    name = "mysql"

    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self._pool = None
        self._lock = threading.Lock()

    def _get_pool(self):
        with self._lock:
            if self._pool is None:
                import pymysql
                from dbutils.pooled_db import PooledDB
                s = self.settings
                self._pool = PooledDB(
                    creator=pymysql, maxconnections=s.mysql_pool_size, mincached=0, blocking=True, ping=1,
                    host=s.mysql_host, port=s.mysql_port, user=s.mysql_user, password=s.mysql_password,
                    database=s.mysql_database, charset="utf8mb4", connect_timeout=3,
                    read_timeout=max(1, s.sql_timeout_ms // 1000 + 2), cursorclass=pymysql.cursors.DictCursor,
                    init_command="SET SESSION TRANSACTION READ ONLY",
                )
            return self._pool

    @traced('skills.metrics.executor.MySQLExecutor.execute', '执行真实业务只读查询')
    def execute(self, sql: str, params: list[Any], timeout_ms: int) -> list[dict[str, Any]]:
        import pymysql
        _assert_read_only(sql)
        deadline = _deadline(timeout_ms)
        _remaining(deadline)
        try:
            conn = self._get_pool().connection()
        except pymysql.err.OperationalError as exc:
            raise ExecutorError("DB_UNAVAILABLE", f"cannot connect to MySQL: {exc}", True) from exc
        try:
            remaining = _remaining(deadline)
            with conn.cursor() as cur:
                cur.execute(f"SET SESSION MAX_EXECUTION_TIME = {max(1, int(min(_remaining(deadline) * 1000, self.settings.sql_timeout_ms)))}")
                _remaining(deadline)
                cur.execute(_escape_percent(sql), params)
                return [{k: _jsonable(v) for k, v in row.items()} for row in cur.fetchall()]
        except pymysql.err.OperationalError as exc:
            code = exc.args[0] if exc.args else 0
            if code == 3024:
                raise ExecutorError("SQL_TIMEOUT", "query exceeded MAX_EXECUTION_TIME", True) from exc
            raise ExecutorError("DB_UNAVAILABLE" if code in (2003, 2006, 2013) else "SQL_ERROR", str(exc), code in (2003, 2006, 2013)) from exc
        except pymysql.err.MySQLError as exc:
            raise ExecutorError("SQL_ERROR", str(exc), False) from exc
        finally:
            conn.close()


class LocalMirrorExecutor:
    """Dev-only: run generated MySQL SQL on a SQLite mirror of the exports."""

    name = "local_mirror"
    DATE_FORMAT_RE = re.compile(r"DATE_FORMAT\(([^,]+),\s*'([^']*)'\)")

    def __init__(self, path: Path = MIRROR_PATH):
        if not path.is_file():
            raise ExecutorError("DB_UNAVAILABLE", f"local mirror {path} missing; run scripts/build_local_mirror.py", False)
        self.path = path

    def _translate(self, sql: str) -> str:
        sql = self.DATE_FORMAT_RE.sub(lambda m: f"strftime('{m.group(2)}', {m.group(1)})", sql)
        return sql.replace("%s", "?")

    @traced('skills.metrics.executor.LocalMirrorExecutor.execute', '执行本地镜像只读查询')
    def execute(self, sql: str, params: list[Any], timeout_ms: int) -> list[dict[str, Any]]:
        _assert_read_only(sql)
        deadline = _deadline(timeout_ms)
        _remaining(deadline)
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=timeout_ms / 1000)
        conn.row_factory = sqlite3.Row
        from ...infra.model_policy import model_cancel_token, check_cancel
        cancel_token = model_cancel_token.get()
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline or bool(cancel_token and cancel_token.cancelled)), 1000)
        try:
            _remaining(deadline)
            result = [dict(row) for row in conn.execute(self._translate(sql), params).fetchall()]
            _remaining(deadline)
            return result
        except sqlite3.Error as exc:
            check_cancel()
            if time.monotonic() >= deadline:
                raise ExecutorError("SQL_TIMEOUT", "SQL budget exhausted", True) from exc
            raise ExecutorError("SQL_ERROR", str(exc), False) from exc
        finally:
            conn.close()


@traced('skills.metrics.executor.default_executor', '选择数据库执行器')
def default_executor(settings=None) -> SQLExecutor:
    if os.getenv("SQL_EXECUTOR", "mysql").lower() == "local_mirror":
        return LocalMirrorExecutor()
    return MySQLExecutor(settings)

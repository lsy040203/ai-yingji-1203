"""
Trace 持久化
记录 Agent 运行的完整轨迹，支持审计和回溯。

存储从 SQLite 改为 MySQL 运维库 `yingji_ops`（`app/ops_store.OpsStore`），
要求：进程重启后仍可按 `run_id` / `trace_id` / `tenant_id` 查询。

写失败不影响回答：`save_*` 捕获 `OpsStoreError`（以及其他异常），
用 `logging.getLogger(__name__).warning(...)` 记录告警并返回 `False`；
`True` 表示已写入，`False` 表示降级未持久化。读失败返回 `[]` / `None`，
不向上抛异常。

公共 API 与 dataclass 保持与旧实现完全一致（`save_run`、`save_task`、
`save_tool_call`、`save_observation`、`get_run`、`get_runs_by_trace`、
`get_runs_by_tenant`、`get_tasks_by_run`、`get_tool_calls_by_task`、
`get_observations_by_task`、`get_full_trace`、`search_runs`、`get_statistics`）；
`save_*` 的返回值从 `None` 变为 `bool`。
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, asdict
from typing import Any, Callable

from .ops_store import OpsStore, OpsStoreError

LOGGER = logging.getLogger(__name__)

#: MySQL TEXT holds 65,535 bytes; keep summaries safely below that (utf8mb4-aware).
_TEXT_LIMIT = 60_000

_RUN_COLUMNS = (
    "run_id", "trace_id", "tenant_id", "caller", "question", "status",
    "result_summary", "started_at", "completed_at", "duration_ms", "error",
    # 试运行周报的统计字段（见 db/ops_schema.sql 与 app/ops_store.py 的迁移）
    "intent", "intent_source", "route_type", "task_count", "insufficient", "clarify",
    "fallback_count", "prompt_tokens", "completion_tokens", "answer",
)
_TASK_COLUMNS = (
    "task_id", "run_id", "trace_id", "task_type", "status",
    "started_at", "completed_at", "duration_ms", "dependencies", "error",
)
_CALL_COLUMNS = (
    "call_id", "task_id", "run_id", "trace_id", "tool_name", "input_summary",
    "output_summary", "started_at", "completed_at", "duration_ms", "success", "error",
)
_OBSERVATION_COLUMNS = (
    "observation_id", "task_id", "run_id", "trace_id",
    "observation_type", "content_summary", "timestamp",
)

_INSERT_RUN = """
    INSERT INTO trace_runs (run_id, trace_id, tenant_id, caller, question, status,
                            result_summary, started_at, completed_at, duration_ms, error,
                            intent, intent_source, route_type, task_count, insufficient, clarify,
                            fallback_count, prompt_tokens, completion_tokens, answer)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    -- `VALUES(col)` upsert keeps compatibility with MySQL 5.7 / MariaDB; MySQL 8.0.20+
    -- only reports deprecation warning 1287 (verified on 8.0.46), it is not an error.
    -- tenant_id / caller are deliberately not updated: a run belongs to the tenant that
    -- created it; save_run() refuses writes from another tenant before reaching here.
    ON DUPLICATE KEY UPDATE
        trace_id = VALUES(trace_id),
        question = VALUES(question), status = VALUES(status),
        result_summary = VALUES(result_summary), started_at = VALUES(started_at),
        completed_at = VALUES(completed_at), duration_ms = VALUES(duration_ms),
        error = VALUES(error),
        intent = VALUES(intent), intent_source = VALUES(intent_source),
        route_type = VALUES(route_type), task_count = VALUES(task_count),
        insufficient = VALUES(insufficient), clarify = VALUES(clarify),
        fallback_count = VALUES(fallback_count),
        prompt_tokens = VALUES(prompt_tokens), completion_tokens = VALUES(completion_tokens),
        answer = COALESCE(VALUES(answer), answer)
"""

_INSERT_TASK = """
    INSERT INTO trace_tasks (task_id, run_id, trace_id, task_type, status, started_at,
                             completed_at, duration_ms, dependencies, error)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON DUPLICATE KEY UPDATE
        run_id = VALUES(run_id), trace_id = VALUES(trace_id), task_type = VALUES(task_type),
        status = VALUES(status), started_at = VALUES(started_at),
        completed_at = VALUES(completed_at), duration_ms = VALUES(duration_ms),
        dependencies = VALUES(dependencies), error = VALUES(error)
"""

_INSERT_TOOL_CALL = """
    INSERT INTO trace_tool_calls (call_id, task_id, run_id, trace_id, tool_name,
                                  input_summary, output_summary, started_at, completed_at,
                                  duration_ms, success, error)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON DUPLICATE KEY UPDATE
        task_id = VALUES(task_id), run_id = VALUES(run_id), trace_id = VALUES(trace_id),
        tool_name = VALUES(tool_name), input_summary = VALUES(input_summary),
        output_summary = VALUES(output_summary), started_at = VALUES(started_at),
        completed_at = VALUES(completed_at), duration_ms = VALUES(duration_ms),
        success = VALUES(success), error = VALUES(error)
"""

_INSERT_OBSERVATION = """
    INSERT INTO trace_observations (observation_id, task_id, run_id, trace_id,
                                    observation_type, content_summary, timestamp)
    VALUES (%s, %s, %s, %s, %s, %s, %s)
    ON DUPLICATE KEY UPDATE
        task_id = VALUES(task_id), run_id = VALUES(run_id), trace_id = VALUES(trace_id),
        observation_type = VALUES(observation_type),
        content_summary = VALUES(content_summary), timestamp = VALUES(timestamp)
"""


from app.observability.runtime import traced

@dataclass
class TraceRun:
    """Agent Run 记录

    `intent` 到 `answer` 这 10 个字段是试运行
    周报的统计口径，由 `app/agent/trace_sink.py` 从已有 Trace 事件汇总，全部可空——
    ops 库升级前写入的行仍然是合法的 TraceRun。
    """
    run_id: str
    trace_id: str          # 可用于关联多个 run
    tenant_id: str | None
    caller: str | None     # 调用方（API Key ID 或其他标识）
    question: str
    status: str            # running, succeeded, failed, cancelled, etc.
    result_summary: str | None  # 结果摘要
    started_at: float
    completed_at: float | None
    duration_ms: float | None
    error: str | None
    # ---- 统计字段
    intent: str | None = None
    intent_source: str | None = None      # model | rule
    route_type: str | None = None
    task_count: int | None = None
    insufficient: int | None = None       # 法规任务证据不足（拒答）>0 -> 1
    clarify: int | None = None            # 本次运行是否以澄清结束
    fallback_count: int | None = None     # skill.fallback 次数
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    answer: str | None = None             # 回答原文，截断 4000 字

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items()}


@dataclass
class TraceTask:
    """Task 记录"""
    task_id: str
    run_id: str
    trace_id: str
    task_type: str         # intent, routing, sql, rag, etc.
    status: str            # pending, running, completed, failed, skipped
    started_at: float | None
    completed_at: float | None
    duration_ms: float | None
    dependencies: str | None  # JSON 数组
    error: str | None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items()}


@dataclass
class TraceToolCall:
    """Tool Call 记录"""
    call_id: str
    task_id: str
    run_id: str
    trace_id: str
    tool_name: str
    input_summary: str     # 输入摘要（避免存储大量数据）
    output_summary: str | None
    started_at: float
    completed_at: float | None
    duration_ms: float | None
    success: bool
    error: str | None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items()}


@dataclass
class TraceObservation:
    """Observation 记录"""
    observation_id: str
    task_id: str
    run_id: str
    trace_id: str
    observation_type: str  # result, error, dependency_update, etc.
    content_summary: str
    timestamp: float

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items()}


def _clip(value: Any, limit: int = _TEXT_LIMIT) -> str:
    """Coerce to `str` and keep it inside a MySQL TEXT column (byte-aware)."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", errors="ignore")


def _optional(value: Any) -> str | None:
    return None if value is None else _clip(value)


def _as_float(value: Any) -> float | None:
    return None if value is None else float(value)


def _as_int(value: Any) -> int | None:
    return None if value is None else int(value)


class TraceRepository:
    """
    Trace 持久化仓库（MySQL 运维库）

    写入 `yingji_ops.trace_runs` / `trace_tasks` / `trace_tool_calls` /
    `trace_observations`。构造时若运维库可用，会幂等地确保表结构存在；
    确保失败只记告警，后续读写按降级路径处理。

    线程安全：底层的 `OpsStore` 每次调用独占一条短连接；仓库自身只保留写成功/失败
    计数（`status()`，加锁更新），没有跨线程共享的连接或缓存。
    """

    def __init__(self, store: OpsStore | None = None):
        """
        Args:
            store: 运维库存储；缺省时用 `OpsStore()`（读取 `OPS_MYSQL_*`）。
        """
        self.store = store if store is not None else OpsStore()
        self._stats_lock = threading.Lock()
        self._writes_ok = 0
        self._writes_failed = 0
        self._last_error: str | None = None
        self._ensure_schema()

    # -------------------------------------------------------------- internal

    def _ensure_schema(self) -> None:
        ensure: Callable[[], Any] | None = getattr(self.store, "ensure_schema", None)
        if not callable(ensure) or not getattr(self.store, "available", True):
            return
        try:
            ensure()
        except OpsStoreError as exc:
            LOGGER.warning("运维库表结构不可用，Trace 持久化降级（不写入）: %s", exc)
        except Exception as exc:  # a stub/injected store must not break construction
            LOGGER.warning(
                "运维库初始化异常，Trace 持久化降级（不写入）: %s: %s", type(exc).__name__, exc
            )

    @traced('app.trace_repository.tracerepository._write', '写入追踪记录')
    def _write(self, sql: str, params: tuple, what: str) -> bool:
        """Write one row; degrade to a warning instead of failing the answer."""
        try:
            self.store.execute(sql, params)
        except OpsStoreError as exc:
            self._note_failure(f"Trace 写入失败（降级，不影响回答）[{what}]: {exc}")
            return False
        except Exception as exc:
            self._note_failure(
                f"Trace 写入异常（降级，不影响回答）[{what}]: {type(exc).__name__}: {exc}"
            )
            return False
        with self._stats_lock:
            self._writes_ok += 1
        return True

    def _note_failure(self, message: str) -> None:
        LOGGER.warning("%s", message)
        with self._stats_lock:
            self._writes_failed += 1
            self._last_error = message

    def status(self) -> dict[str, Any]:
        """Cheap, non-connecting diagnostics (used by the trace sink / status endpoint)."""
        with self._stats_lock:
            failed, last_error = self._writes_failed, self._last_error
            written = self._writes_ok
        return {
            "available": bool(getattr(self.store, "available", False)),
            "database": getattr(self.store, "database", ""),
            "writes_ok": written,
            "writes_failed": failed,
            "degraded": failed > 0,
            "last_error": last_error,
        }

    @traced('app.trace_repository.tracerepository._fetch', '读取追踪记录')
    def _fetch(self, sql: str, params: tuple = ()) -> list[dict[str, Any]] | None:
        """Read rows; return `None` (logged) when the ops store is unavailable."""
        try:
            rows = self.store.execute(sql, params, fetch=True)
        except OpsStoreError as exc:
            LOGGER.warning("Trace 读取失败（降级为空结果）: %s", exc)
            return None
        except Exception as exc:
            LOGGER.warning(
                "Trace 读取异常（降级为空结果）: %s: %s", type(exc).__name__, exc
            )
            return None
        return [dict(row) for row in rows or ()]

    # ----------------------------------------------------------------- writes

    @traced('app.trace_repository.tracerepository.save_run', '保存运行追踪')
    def save_run(self, run: TraceRun) -> bool:
        """保存 Run 记录（按 `run_id` upsert）。返回是否写入成功。

        同一 run_id 已属于另一个租户时拒绝写入并告警（租户隔离）。
        """
        owner = self.run_owner(run.run_id)
        if owner is not None and owner != (run.tenant_id or ""):
            self._note_failure(f"Trace 写入被拒绝：run {run.run_id} 属于其他租户")
            return False
        params = (
            _clip(run.run_id), _clip(run.trace_id), _optional(run.tenant_id),
            _optional(run.caller), _clip(run.question), _clip(run.status),
            _optional(run.result_summary), run.started_at, run.completed_at,
            run.duration_ms, _optional(run.error),
            _optional(run.intent), _optional(run.intent_source), _optional(run.route_type),
            _as_int(run.task_count), _as_int(run.insufficient), _as_int(run.clarify),
            _as_int(run.fallback_count), _as_int(run.prompt_tokens), _as_int(run.completion_tokens),
            _optional(run.answer),
        )
        return self._write(_INSERT_RUN, params, f"run {run.run_id}")

    @traced('app.trace_repository.tracerepository.save_task', '保存任务追踪')
    def save_task(self, task: TraceTask) -> bool:
        """保存 Task 记录（按 `task_id` upsert）。返回是否写入成功。"""
        params = (
            _clip(task.task_id), _clip(task.run_id), _clip(task.trace_id),
            _clip(task.task_type), _clip(task.status), task.started_at,
            task.completed_at, task.duration_ms, _optional(task.dependencies),
            _optional(task.error),
        )
        return self._write(_INSERT_TASK, params, f"task {task.task_id}")

    @traced('app.trace_repository.tracerepository.save_tool_call', '保存工具调用追踪')
    def save_tool_call(self, call: TraceToolCall) -> bool:
        """保存 Tool Call 记录（按 `call_id` upsert）。返回是否写入成功。"""
        params = (
            _clip(call.call_id), _clip(call.task_id), _clip(call.run_id),
            _clip(call.trace_id), _clip(call.tool_name), _clip(call.input_summary),
            _optional(call.output_summary), call.started_at, call.completed_at,
            call.duration_ms, 1 if call.success else 0, _optional(call.error),
        )
        return self._write(_INSERT_TOOL_CALL, params, f"tool call {call.call_id}")

    @traced('app.trace_repository.tracerepository.save_observation', '保存观察结果追踪')
    def save_observation(self, observation: TraceObservation) -> bool:
        """保存 Observation 记录（按 `observation_id` upsert）。返回是否写入成功。"""
        params = (
            _clip(observation.observation_id), _clip(observation.task_id),
            _clip(observation.run_id), _clip(observation.trace_id),
            _clip(observation.observation_type), _clip(observation.content_summary),
            observation.timestamp,
        )
        return self._write(_INSERT_OBSERVATION, params, f"observation {observation.observation_id}")

    # ------------------------------------------------------------------ reads

    @traced('app.trace_repository.tracerepository.run_owner', '查询运行归属')
    def run_owner(self, run_id: str) -> str | None:
        """已持久化 run 的租户；不存在或运维库不可读时返回 `None`。"""
        rows = self._fetch("SELECT tenant_id FROM trace_runs WHERE run_id = %s", (_clip(run_id),))
        return str(rows[0].get("tenant_id") or "") if rows else None

    def get_run_header(self, run_id):
        """Minimal legacy access/retention metadata, before any answer/task body."""
        rows=self._fetch('SELECT run_id,trace_id,tenant_id,started_at,completed_at FROM trace_runs WHERE run_id=%s',(_clip(run_id),))
        if rows is None: raise RuntimeError('legacy_trace_history_unavailable')
        return rows[0] if rows else None

    @traced('app.trace_repository.tracerepository.get_run', '读取运行追踪')
    def get_run(self, run_id: str) -> TraceRun | None:
        """获取 Run 记录；不存在或读取失败返回 `None`。"""
        rows = self._fetch(
            f"SELECT {', '.join(_RUN_COLUMNS)} FROM trace_runs WHERE run_id = %s",
            (_clip(run_id),),
        )
        return _to_run(rows[0]) if rows else None

    @traced('app.trace_repository.tracerepository.get_runs_by_trace', '按链路读取运行')
    def get_runs_by_trace(self, trace_id: str) -> list[TraceRun]:
        """按 trace_id 获取所有 Run；读取失败返回 `[]`。"""
        rows = self._fetch(
            f"SELECT {', '.join(_RUN_COLUMNS)} FROM trace_runs WHERE trace_id = %s "
            "ORDER BY started_at, run_id",
            (_clip(trace_id),),
        )
        return [_to_run(row) for row in rows or ()]

    @traced('app.trace_repository.tracerepository.get_runs_by_tenant', '按租户读取运行')
    def get_runs_by_tenant(
        self,
        tenant_id: str,
        limit: int = 100,
        offset: int = 0
    ) -> list[TraceRun]:
        """按租户获取 Runs（started_at 倒序）；读取失败返回 `[]`。"""
        rows = self._fetch(
            f"SELECT {', '.join(_RUN_COLUMNS)} FROM trace_runs WHERE tenant_id = %s "
            "ORDER BY started_at DESC, run_id DESC LIMIT %s OFFSET %s",
            (_clip(tenant_id), _limit(limit), _offset(offset)),
        )
        return [_to_run(row) for row in rows or ()]

    @traced('app.trace_repository.tracerepository.get_runs_between', '按时间窗读取运行')
    def get_runs_between(self, start_time: float, end_time: float, tenant_id: str | None = None,
                         limit: int = 5000, offset: int = 0) -> list[TraceRun]:
        """按 `[start_time, end_time)` 时间窗取运行（试运行周报）。

        与 `search_runs` 的区别：不做状态过滤，按时间正序返回，便于分页统计；
        上限通过 `limit` + `offset` 控制，读取失败仍返回 `[]`（不上抛）。
        """
        query = (f"SELECT {', '.join(_RUN_COLUMNS)} FROM trace_runs "
                 "WHERE started_at >= %s AND started_at < %s")
        params: list[Any] = [start_time, end_time]
        if tenant_id:
            query += " AND tenant_id = %s"
            params.append(_clip(tenant_id))
        query += " ORDER BY started_at, run_id LIMIT %s OFFSET %s"
        params += [_limit(limit), _offset(offset)]
        rows = self._fetch(query, tuple(params))
        return [_to_run(row) for row in rows or ()]

    @traced('app.trace_repository.tracerepository.get_tasks_by_run', '读取运行任务')
    def get_tasks_by_run(self, run_id: str) -> list[TraceTask]:
        """获取 Run 的所有 Task；读取失败返回 `[]`。"""
        rows = self._fetch(
            f"SELECT {', '.join(_TASK_COLUMNS)} FROM trace_tasks WHERE run_id = %s "
            "ORDER BY started_at, task_id",
            (_clip(run_id),),
        )
        return [_to_task(row) for row in rows or ()]

    @traced('app.trace_repository.tracerepository.get_tool_calls_by_task', '读取任务工具调用')
    def get_tool_calls_by_task(self, task_id: str) -> list[TraceToolCall]:
        """获取 Task 的所有 Tool Call；`success` 为真正的 `bool`；失败返回 `[]`。"""
        rows = self._fetch(
            f"SELECT {', '.join(_CALL_COLUMNS)} FROM trace_tool_calls WHERE task_id = %s "
            "ORDER BY started_at, call_id",
            (_clip(task_id),),
        )
        return [_to_tool_call(row) for row in rows or ()]

    @traced('app.trace_repository.tracerepository.get_observations_by_task', '读取任务观察结果')
    def get_observations_by_task(self, task_id: str) -> list[TraceObservation]:
        """获取 Task 的所有 Observation；读取失败返回 `[]`。"""
        rows = self._fetch(
            f"SELECT {', '.join(_OBSERVATION_COLUMNS)} FROM trace_observations "
            "WHERE task_id = %s ORDER BY timestamp, observation_id",
            (_clip(task_id),),
        )
        return [_to_observation(row) for row in rows or ()]

    @traced('app.trace_repository.tracerepository.get_full_trace', '读取完整追踪')
    def get_full_trace(self, run_id: str) -> dict[str, Any]:
        """获取完整的 Trace（包含所有相关数据）；Run 不存在时返回 `{}`。"""
        run = self.get_run(run_id)
        if not run:
            return {}

        tasks = self.get_tasks_by_run(run_id)

        tasks_with_details = []
        for task in tasks:
            tool_calls = self.get_tool_calls_by_task(task.task_id)
            observations = self.get_observations_by_task(task.task_id)

            tasks_with_details.append({
                **task.to_dict(),
                "tool_calls": [call.to_dict() for call in tool_calls],
                "observations": [obs.to_dict() for obs in observations],
            })

        return {
            "run": run.to_dict(),
            "tasks": tasks_with_details,
        }

    @traced('app.trace_repository.tracerepository.search_runs', '检索运行追踪')
    def search_runs(
        self,
        tenant_id: str | None = None,
        status: str | None = None,
        start_time: float | None = None,
        end_time: float | None = None,
        limit: int = 100
    ) -> list[TraceRun]:
        """搜索 Runs；读取失败返回 `[]`。"""
        query = f"SELECT {', '.join(_RUN_COLUMNS)} FROM trace_runs WHERE 1=1"
        params: list[Any] = []

        if tenant_id:
            query += " AND tenant_id = %s"
            params.append(_clip(tenant_id))

        if status:
            query += " AND status = %s"
            params.append(_clip(status))

        if start_time:
            query += " AND started_at >= %s"
            params.append(start_time)

        if end_time:
            query += " AND started_at <= %s"
            params.append(end_time)

        query += " ORDER BY started_at DESC, run_id DESC LIMIT %s"
        params.append(_limit(limit))

        rows = self._fetch(query, tuple(params))
        return [_to_run(row) for row in rows or ()]

    @traced('app.trace_repository.tracerepository.get_statistics', '汇总运行追踪')
    def get_statistics(self, tenant_id: str | None = None) -> dict[str, Any]:
        """获取统计信息；读取失败返回全零统计（不抛异常）。"""
        where_clause = "WHERE tenant_id = %s" if tenant_id else "WHERE 1=1"
        params: tuple = (_clip(tenant_id),) if tenant_id else ()

        empty = {"total_runs": 0, "status_counts": {}, "avg_duration_ms": None}

        totals = self._fetch(
            f"SELECT COUNT(*) AS total_runs FROM trace_runs {where_clause}", params
        )
        if totals is None:
            return empty

        statuses = self._fetch(
            f"SELECT status, COUNT(*) AS count FROM trace_runs {where_clause} GROUP BY status",
            params,
        )
        if statuses is None:
            return empty

        averages = self._fetch(
            f"SELECT AVG(duration_ms) AS avg_duration_ms FROM trace_runs "
            f"{where_clause} AND duration_ms IS NOT NULL",
            params,
        )
        if averages is None:
            return empty

        avg_duration = averages[0].get("avg_duration_ms") if averages else None

        return {
            "total_runs": int(totals[0].get("total_runs") or 0),
            "status_counts": {row["status"]: int(row["count"]) for row in statuses},
            "avg_duration_ms": None if avg_duration is None else float(avg_duration),
        }


# --------------------------------------------------------------- row mapping


def _to_run(row: dict[str, Any]) -> TraceRun:
    return TraceRun(
        run_id=row["run_id"],
        trace_id=row["trace_id"],
        tenant_id=row["tenant_id"],
        caller=row["caller"],
        question=row["question"],
        status=row["status"],
        result_summary=row["result_summary"],
        started_at=float(row["started_at"]),
        completed_at=_as_float(row["completed_at"]),
        duration_ms=_as_float(row["duration_ms"]),
        error=row["error"],
        # 统计字段：升级前写入的行这些列是 NULL，用 .get 兼容只 SELECT 老列的调用方
        intent=row.get("intent"),
        intent_source=row.get("intent_source"),
        route_type=row.get("route_type"),
        task_count=_as_int(row.get("task_count")),
        insufficient=_as_int(row.get("insufficient")),
        clarify=_as_int(row.get("clarify")),
        fallback_count=_as_int(row.get("fallback_count")),
        prompt_tokens=_as_int(row.get("prompt_tokens")),
        completion_tokens=_as_int(row.get("completion_tokens")),
        answer=row.get("answer"),
    )


def _to_task(row: dict[str, Any]) -> TraceTask:
    return TraceTask(
        task_id=row["task_id"],
        run_id=row["run_id"],
        trace_id=row["trace_id"],
        task_type=row["task_type"],
        status=row["status"],
        started_at=_as_float(row["started_at"]),
        completed_at=_as_float(row["completed_at"]),
        duration_ms=_as_float(row["duration_ms"]),
        dependencies=row["dependencies"],
        error=row["error"],
    )


def _to_tool_call(row: dict[str, Any]) -> TraceToolCall:
    return TraceToolCall(
        call_id=row["call_id"],
        task_id=row["task_id"],
        run_id=row["run_id"],
        trace_id=row["trace_id"],
        tool_name=row["tool_name"],
        input_summary=row["input_summary"],
        output_summary=row["output_summary"],
        started_at=float(row["started_at"]),
        completed_at=_as_float(row["completed_at"]),
        duration_ms=_as_float(row["duration_ms"]),
        success=bool(row["success"]),
        error=row["error"],
    )


def _to_observation(row: dict[str, Any]) -> TraceObservation:
    return TraceObservation(
        observation_id=row["observation_id"],
        task_id=row["task_id"],
        run_id=row["run_id"],
        trace_id=row["trace_id"],
        observation_type=row["observation_type"],
        content_summary=row["content_summary"],
        timestamp=float(row["timestamp"]),
    )


def _limit(value: Any, default: int = 100) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _offset(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0

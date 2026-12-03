"""Persist Agent Loop trace events into the ops database.

The Loop owns exactly one sink, so it cannot carry per-run context. Instead the
sink derives the run context from the `agent.loop.started` event (the Loop
already emits run_id / trace_id / tenant_id / caller / question there) and maps
later events onto the `trace_runs` / `trace_tasks` / `trace_tool_calls` /
`trace_observations` tables.

同一次汇总同时算出试运行周报需要的
`intent` / `intent_source` / `route_type` / `task_count` / `insufficient` / `clarify` /
`fallback_count` / `prompt_tokens` / `completion_tokens` / `answer`，在
`answer.completed` 时一次写回 `trace_runs`。字段全部来自 Loop 已经发出的事件，
没有新增对外契约：`answer` 取自 sink-only 事件 `answer.text`（该事件不进 HTTP
响应的 trace 数组，避免把回答原文重复塞进响应）。

Every write is best-effort: a failing ops database logs a warning through
`app.trace_repository` and never breaks the answer.
"""
from __future__ import annotations

from app.observability.runtime import traced

import json
import logging
import threading
import time
from collections import OrderedDict
from typing import Any

from ..trace_repository import TraceObservation, TraceRepository, TraceRun, TraceTask, TraceToolCall

log = logging.getLogger(__name__)

TOOL_EVENTS = {"llm.called", "llm.budget.exhausted", "sql.executed", "sql.execution.failed", "sql.validation.failed",
               "rag.domain.called", "rag.domain.completed", "rag.answer.failed", "skill.fallback", "skill.failed", "compose.rejected"}
#: 事件名本身即表示失败；这些事件不一定带 status 字段，不能按 status 判成功。
FAILURE_EVENTS = {"llm.budget.exhausted", "sql.execution.failed", "sql.validation.failed", "rag.answer.failed", "skill.failed"}
MAX_CONTEXTS = 200
#: 回答原文落库前的截断长度（4000 字）。
ANSWER_LIMIT = 4000


def _summary(value: Any, limit: int = 400) -> str | None:
    if value in (None, "", [], {}):
        return None
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:max(0,limit-8)] + "…[已截断]"


class PersistentTraceSink:
    """`Sink` implementation: trace event -> ops database rows."""

    def __init__(self, repository: TraceRepository | None = None, enabled: bool = True):
        self.repository = repository or TraceRepository()
        self.enabled = enabled and bool(getattr(self.repository.store, "available", False))
        self._contexts: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        self._lock = threading.Lock()
        self.written = 0
        self.skipped = 0

    # ------------------------------------------------------------------ sink
    @traced('agent.trace_sink.PersistentTraceSink.__call__', '持久化业务追踪事件')
    def __call__(self, event: dict[str, Any]) -> None:
        if not self.enabled:
            self.skipped += 1
            return False
        try:
            before = getattr(self.repository, "_writes_failed", 0)
            self._handle(event)
            return getattr(self.repository, "_writes_failed", 0) == before
        except Exception as exc:  # noqa: BLE001 - a trace write must never fail a run
            self.skipped += 1
            log.warning("trace sink dropped event %s: %s", event.get("event"), type(exc).__name__)
            return False

    # ------------------------------------------------------------------ mapping
    def _handle(self, event: dict[str, Any]) -> None:
        name = str(event.get("event") or "")
        run_id = str(event.get("run_id") or "")
        if not run_id:
            return
        if name == "agent.loop.started":
            self._start(event, run_id)
            return
        ctx = self._context(run_id)
        if ctx is None:
            return
        if name == "intent.completed":
            ctx["intent"] = event.get("intent")
            ctx["intent_source"] = event.get("decision_source")
        elif name == "routing.completed":
            ctx["dependencies"] = {d["task_id"]: d.get("depends_on") or [] for d in
                                   ((event.get("payload") or {}).get("candidate_solution") or {}).get("dependencies") or []}
            ctx["route_type"] = (event.get("payload") or {}).get("route_type") or event.get("route_type")
            if event.get("task_count") is not None:
                ctx["task_count"] = event.get("task_count")
        elif name == "answer.text":
            ctx["answer"] = _summary(str(event.get("answer") or ""), ANSWER_LIMIT)
        elif name == "agent.action.selected":
            ctx["task_id"] = event.get("task_id")
        elif name == "agent.observation.received":
            if (event.get("summary") or {}).get("insufficient"):
                ctx["insufficient"] = int(ctx.get("insufficient") or 0) + 1
            self._observation(event, ctx)
        elif name in TOOL_EVENTS:
            if name == "skill.fallback":
                ctx["fallback_count"] = int(ctx.get("fallback_count") or 0) + 1
            elif name == "llm.called":
                usage = event.get("usage") or {}
                unknown = False
                for key in ('prompt_tokens','completion_tokens'):
                    value = usage.get(key)
                    if value is None:
                        ctx[key] = None
                        unknown = True
                    else:
                        ctx['known_'+key] = ctx.get('known_'+key,0) + int(value)
                        if ctx.get(key) is not None: ctx[key] += int(value)
                if unknown: ctx['unknown_usage_calls'] = ctx.get('unknown_usage_calls',0)+1
            self._tool_call(event, ctx)
        elif name == "answer.completed":
            self._finish(event, ctx, run_id)

    def _start(self, event: dict[str, Any], run_id: str) -> None:
        ctx = {"run_id": run_id, "trace_id": str(event.get("trace_id") or run_id),
               "tenant_id": event.get("tenant_id"), "caller": event.get("caller"),
               "question": str(event.get("question") or ""), "request_id": event.get("request_id"),
               "started_at": time.time(), "task_id": None, "dependencies": {},
               # 统计字段的初值：整段运行里逐个累加，answer.completed 时一次写回
               "intent": None, "intent_source": None, "route_type": None, "task_count": None,
               "insufficient": 0, "fallback_count": 0, "prompt_tokens": 0, "completion_tokens": 0,
               "answer": None}
        with self._lock:
            self._contexts[run_id] = ctx
            while len(self._contexts) > MAX_CONTEXTS:
                self._contexts.popitem(last=False)
        self._save_run(ctx, status="running", completed_at=None, duration_ms=None, error=None)

    def _observation(self, event: dict[str, Any], ctx: dict[str, Any]) -> None:
        task_id = str(event.get("task_id") or "")
        if not task_id:
            return
        task = TraceTask(task_id=task_id, run_id=ctx["run_id"], trace_id=ctx["trace_id"],
                         task_type=str(event.get("capability") or ""), status=str(event.get("task_status") or
                                                                               event.get("status") or ""),
                         started_at=ctx["started_at"], completed_at=time.time(),
                         duration_ms=event.get("latency_ms"), dependencies=json.dumps(
                             ctx["dependencies"].get(task_id, []), ensure_ascii=False),
                         error=_summary(event.get("error")))
        self.repository.save_task(task)
        self.repository.save_observation(TraceObservation(
            observation_id=f"{task_id}-obs", task_id=task_id, run_id=ctx["run_id"], trace_id=ctx["trace_id"],
            observation_type=str(event.get("status") or "result"),
            content_summary=_summary(event.get("summary")) or _summary(event.get("error")) or "ok",
            timestamp=time.time()))
        self.written += 2

    def _tool_call(self, event: dict[str, Any], ctx: dict[str, Any]) -> None:
        name = str(event["event"])
        ok = name not in FAILURE_EVENTS and event.get("status") not in ("failed", "error") and event.get("error") in (None, "")
        now = time.time()
        self.repository.save_tool_call(TraceToolCall(
            call_id=f"{ctx['run_id']}-{event.get('seq')}",
            task_id=str(event.get("task_id") or "run"),
            run_id=ctx["run_id"], trace_id=ctx["trace_id"], tool_name=name,
            input_summary=_summary({k: v for k, v in event.items() if k in ("route", "model", "tool_name", "capability",
                                                                           "metric_name", "skill")}) or "{}",
            # usage 也进摘要：按环节（route）汇总 token 时要用到，而 trace_runs.prompt_tokens 是运行级
            # 总数，只有把每次调用的用量留在工具调用行上才算得出来（老行没有这个键，周报会把
            # 它们排除在“按环节 token”之外，而不是当成 0）。
            output_summary=_summary({k: v for k, v in event.items() if k in ("status", "row_count", "retrieval_mode",
                                                                            "generate_backend", "reason", "fallback_reason",
                                                                            "decision", "usage", "attempt_id", "task_attempt_id", "adopted", "retry", "budget_s")}),
            started_at=now - (event.get("latency_ms") or 0) / 1000.0, completed_at=now,
            duration_ms=event.get("latency_ms"), success=bool(ok), error=_summary(event.get("error"))))
        self.written += 1

    def _finish(self, event: dict[str, Any], ctx: dict[str, Any], run_id: str) -> None:
        duration = int((time.time() - ctx["started_at"]) * 1000)
        summary = " | ".join(str(v) for v in (
            event.get("status"), f"compose={event.get('compose_backend')}" if event.get("compose_backend") else None,
            f"evidence={event.get('evidence_count')}" if event.get("evidence_count") is not None else None,
            event.get("fallback_reason")) if v)
        if ctx.get("unknown_usage_calls"):
            summary += f" | usage_unknown_calls={ctx['unknown_usage_calls']} known_prompt_tokens={ctx.get('known_prompt_tokens',0)} known_completion_tokens={ctx.get('known_completion_tokens',0)}"
        status = str(event.get("status") or "unknown")
        self._save_run(ctx, status=status, completed_at=time.time(),
                       duration_ms=duration, error=_summary(event.get("fallback_reason")), result_summary=summary,
                       clarify=1 if status == "clarify" else 0)
        with self._lock:
            ctx["terminal"] = True

    def _save_run(self, ctx: dict[str, Any], *, status: str, completed_at: float | None,
                  duration_ms: float | None, error: str | None, result_summary: str | None = None,
                  clarify: int | None = None) -> None:
        self.repository.save_run(TraceRun(
            run_id=ctx["run_id"], trace_id=ctx["trace_id"], tenant_id=ctx.get("tenant_id"),
            caller=ctx.get("caller"), question=ctx.get("question") or "", status=status,
            result_summary=result_summary, started_at=ctx["started_at"], completed_at=completed_at,
            duration_ms=duration_ms, error=error,
            # 试运行周报的统计字段（此前的行这些列为 NULL，写回时按已有值补齐）
            intent=ctx.get("intent"), intent_source=ctx.get("intent_source"),
            route_type=ctx.get("route_type"), task_count=ctx.get("task_count"),
            insufficient=ctx.get("insufficient"), clarify=clarify,
            fallback_count=ctx.get("fallback_count"),
            prompt_tokens=ctx.get("prompt_tokens"), completion_tokens=ctx.get("completion_tokens"),
            answer=ctx.get("answer")))
        self.written += 1

    def _context(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._contexts.get(run_id)

    def stats(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "written": self.written, "skipped": self.skipped,
                "active_runs": len(self._contexts), "repository": getattr(self.repository, "status", lambda: {})()}


@traced('agent.trace_sink.build_trace_sink', '装配业务追踪存储')
def build_trace_sink() -> PersistentTraceSink:
    return PersistentTraceSink()

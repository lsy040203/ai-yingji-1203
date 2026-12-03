"""Run handles and session continuation around the single Agent.

RuntimeStore: durable cancellation/status and full conversation history.
RuntimeStore: pending clarification and the last completed summary are assembled
alongside the unchanged current input. The front-door model decides whether it
is a clarification reply, a follow-up, or a new request. After a run
finishes it also keeps the last completed turn of the session (question,
intent, route type and per-task metric/conditions/topics), so the next question
can be recognised as an elliptical follow-up.

Tenant isolation: every record carries the tenant that created it.
Lookups take the caller's tenant; `tenant_id=None` means a trusted caller that may
see every tenant (the API passes None only for admin). A record of another tenant
is reported exactly like a missing one, so callers cannot probe foreign run ids.
Sessions are keyed by (tenant, session_id), and run ids are never reused.

Historical access_scope metadata only gates reads of saved results; current
`data_scope`/`tenant_scope` always come from the authenticated API key on every run. A follow-up inherits *query conditions*
(区县、时间、作业类型…), never the caller's permission scope.
"""
from __future__ import annotations

from app.observability.runtime import traced
from app.observability.collector_core import EVENT_NAMES_ZH
from ..infra.model_policy import pinned_policy

import inspect
import os
import threading
import time
from typing import Any

from .loop import AgentLoop
from .state import RunRequest, new_id

# 换一个会话继续问时不能再看到这些键：调用方伪造 previous_turn 等于伪造上一轮的查询条件。
SESSION_CONTEXT_KEYS = ("previous_turn", "follow_up", "clarification", "pending_clarification")
REGULATION_TOPIC_LIMIT = 5


def _regulation_topics(observation: dict[str, Any]) -> list[str]:
    """法规任务的检索主题：证据的标题，缺失时退回 doc_id，去重后最多 5 条。"""
    topics: list[str] = []
    for item in observation.get("evidence") or []:
        topic = str(item.get("title") or item.get("doc_id") or "").strip()
        if topic and topic not in topics:
            topics.append(topic)
    return topics[:REGULATION_TOPIC_LIMIT]


@traced('agent.service.summarize_turn', '生成轮次摘要')
def summarize_turn(result: dict[str, Any]) -> dict[str, Any]:
    """把一次运行的结果压成追问可用的上一轮摘要。

    只挑结构化字段搬运，**不复制上下文本身**：`data_scope`/`tenant_scope`/`caller` 都不进摘要，
    否则追问会把上一条 API Key 的区县范围带给下一次运行（同类要求）。
    SQL 任务的槽位中文值取自 `follow_up_hints.display`（槽位键），不是 `filters_display`——
    后者是给人看的标签键，且混有“数据范围”这一行，按标签取会把认证范围带进来。
    """
    plan = result.get("plan") or {}
    planned = {t.get("task_id"): t for t in ((plan.get("candidate_solution") or {}).get("tasks") or [])}
    tasks: list[dict[str, Any]] = []
    for item in result.get("results") or []:
        if item.get("status") != "succeeded":
            continue
        observation = item.get("observation") or {}
        data = observation.get("data") or {}
        spec = data.get("query_spec") or {}
        hints = data.get("follow_up_hints") or {}
        # depends_on 只在计划里（结果条目没有这个键）；追问要按上一轮的任务列表与依赖重建计划
        planned_task = planned.get(item.get("task_id")) or {}
        tasks.append({
            "task_id": item.get("task_id"), "capability": item.get("capability"),
            "task_question": item.get("task_question"), "status": item.get("status"),
            "depends_on": list(planned_task.get("depends_on") or []),
            "metric_name": (data.get("metric") or {}).get("name"),
            "filters": dict(spec.get("filters") or {}),
            "display": dict(hints.get("display") or {}),
            "terms": list(hints.get("terms") or []),
            "dimensions": list(spec.get("dimensions") or []),
            "time_range": spec.get("time_range"), "limit": spec.get("limit"), "order": spec.get("order"),
            "topics": _regulation_topics(observation),
        })
    return {
        "at": time.time(), "run_id": result.get("run_id"),
        "question": result.get("effective_question") or result.get("question"),
        "status": result.get("status"), "intent": (result.get("intent") or {}).get("intent"),
        "route_type": plan.get("route_type"),
        "follow_up": "follow_up" in ((result.get("intent") or {}).get("reason_codes") or []),
        "tasks": tasks,
    }


class RunIdInUse(Exception):
    """A run id is never reused: re-registering would overwrite an earlier run (any tenant's)."""

    def __init__(self, run_id: str):
        self.run_id = run_id
        super().__init__(f"run_id {run_id} is already in use")


class AgentService:
    def __init__(self, agent: AgentLoop):
        self.agent = agent
        self._accepts_token = len(inspect.signature(agent.run).parameters) > 1
        from .session_db import open_storage
        self.storage = open_storage()
        self.runs = self.storage
        self.sessions = self.storage

    @traced("agent.service.AgentService.run_local", "可信本地问答入口")
    def run_local(self, question: str, *, transport: str, context=None, data_scope=None,
                  **kwargs):
        """Trusted process entry; request context cannot claim authentication/scope."""
        if transport not in {"cli", "eval", "script"}:
            raise ValueError("unsupported local transport")
        context = dict(context or {})
        context.update(caller=f"trusted-local:{transport}", data_scope=data_scope,
                       tenant_scope=None, entry_transport=transport)
        if transport == 'eval':
            from app.observability.diagnostic import trusted_full_capture
            with trusted_full_capture():
                return self.run(question, context=context, **kwargs)
        return self.run(question, context=context, **kwargs)

    def last_run(self, tenant_id: str) -> dict[str, Any] | None:
        return self.storage.trace_payload(self.storage.latest(tenant_id))

    @pinned_policy()
    @traced('agent.service.AgentService.run', '会话运行入口')
    def run(self, question: str, *, tenant_id: str = "default", session_id: str | None = None,
            context: dict[str, Any] | None = None, run_id: str | None = None, request_id: str | None = None,
            trace_id: str | None = None, entry_reason: str | None = None) -> dict[str, Any]:
        from app.observability.runtime import current_context
        if current_context(): trace_id = current_context().trace_id
        with self.storage.session_locks[hash((tenant_id, session_id)) % 256]:
            return self._run(question, tenant_id=tenant_id, session_id=session_id, context=context, run_id=run_id, request_id=request_id, trace_id=trace_id, entry_reason=entry_reason)

    def _run(self, question, *, tenant_id, session_id, context, run_id, request_id, trace_id, entry_reason):
        from .session_db import StorageError
        from .trace import durable_trace, bind_durable_state
        from .control import run_step, CancellationRequested, StepTimeout
        from ..infra.model_policy import model_deadline
        started_at, started_mono = time.time(), time.monotonic()
        total_seconds = max(.01,float(os.getenv("CONFIG_SNAPSHOT_TIMEOUT_S", "5"))) if hasattr(self.agent,"snapshot_factory") else getattr(getattr(self.agent, "config", None), "max_seconds", 90)
        raw_question = question
        run_id = run_id or new_id("run")
        from app.observability.integration import execution_scope
        with execution_scope(trace_id=trace_id or run_id, run_id=run_id, task_id=None, attempt_id=None):
            access_scope = (context or {}).get("data_scope")
            self.storage.authorize_session(tenant_id, session_id, access_scope)
            token = self.runs.register(run_id, tenant_id, session_id, question=raw_question, trace_id=trace_id or run_id, access_scope=access_scope)      # raises RunIdInUse
            deadline_marker = model_deadline.set(started_mono + total_seconds)
            try:
                if hasattr(self.agent, 'snapshot_factory'):
                    if getattr(self.agent, 'live_config', False):
                        from .control import load_agent_config
                        config = run_step(load_agent_config.__wrapped__, max(0,started_mono+total_seconds-time.monotonic()), token, 'read_agent_config')
                        model_deadline.set(started_mono+config.max_seconds)
                        factory = lambda: self.agent.snapshot_factory(config=config)
                        assembly_budget = min(total_seconds, max(0,started_mono+config.max_seconds-time.monotonic()))
                    else:
                        factory = self.agent.snapshot_factory
                        assembly_budget = max(0,started_mono+total_seconds-time.monotonic())
                    agent = run_step(factory,assembly_budget,token,'configuration_snapshot')
                    total_seconds = getattr(getattr(agent,'config',None),'max_seconds',total_seconds)
                    model_deadline.set(started_mono+total_seconds)
                    if time.monotonic() >= started_mono+total_seconds: raise StepTimeout('configuration_snapshot',total_seconds)
                else:
                    agent = self.agent
                token.throw_if_cancelled()
                context = dict(context or {})
                context["_service_started_at"] = started_at
                # 会话上下文一律由服务端重建：请求体里带的 previous_turn / follow_up 直接丢弃，
                # 否则调用方可以伪造上一轮，把任意的指标与过滤条件（甚至别人的问题）塞进本次运行。
                for key in SESSION_CONTEXT_KEYS:
                    context.pop(key, None)
                context.pop('interrupted_run_id', None)
                interrupted = self.storage.interrupted_run(session_id, tenant_id)
                if interrupted: context['interrupted_run_id'] = interrupted
                pending = self.sessions.pending(session_id, tenant_id)
                if pending:
                    context["pending_clarification"] = {
                        "original_question": pending["original_question"],
                        "asked": pending["clarification"], "previous_run_id": pending["run_id"]}
                previous = self.sessions.last_turn(session_id, tenant_id)
                if previous:
                    context["previous_turn"] = previous
                # 有待澄清记录或调用方传入 entry_reason 均不代表这句话就是补充回答。
                # 本轮关系由后面的前置模型判断；入口只装配事实，保留用户原句。
                request = RunRequest(question, tenant_id, session_id, context, "new_request", run_id,
                                     request_id, trace_id)
                with durable_trace(self.storage, run_id) as deferred:
                    if 'on_state' in inspect.signature(agent.run).parameters:
                        result = agent.run(request, token, on_state=bind_durable_state)
                    else:
                        result = agent.run(request, token) if self._accepts_token else agent.run(request)
                    if interrupted: result['interrupted_run_id'] = interrupted
                    summary = summarize_turn(result)
                    if result.get('status') not in ('succeeded', 'partial') or not summary['tasks']:
                        summary = None
                    terminal_events = deferred.seal()
                    diagnostic = getattr(getattr(deferred, 'trace', None), '_diagnostic', None)
                    if diagnostic: diagnostic.record({'event':'session.transaction.started'})
                    try:
                        self.storage.finish(run_id, session_id, tenant_id, raw_question, result, summary, [r for r, sink in terminal_events])
                    except Exception as exc:
                        if diagnostic: diagnostic.record({'event':'session.transaction.failed'}, {'error_type':type(exc).__name__})
                        raise StorageError('会话保存失败，结果未确认，请在存储恢复后重试') from exc
                    if diagnostic:
                        diagnostic.record({'event':'session.transaction.committed'})
                        diagnostic.record({'event':'session.response.snapshot'}, result)
                    for record, sink in terminal_events:
                        if sink:
                            try: sink(record)
                            except Exception: pass
                    if hasattr(deferred, "trace"):
                        deferred.trace.settle()
                        result["trace"] = deferred.trace.to_list()
            except (CancellationRequested, StepTimeout) as exc:
                status = 'cancelled' if isinstance(exc, CancellationRequested) else 'budget_exceeded'
                result = {'run_id':run_id, 'trace_id':trace_id or run_id, 'question':raw_question, 'status':status,
                          'phase':status.upper(), 'answer':'运行已取消。' if status=='cancelled' else '运行装配达到预算上限。',
                          'results':[], 'trace':[], 'agent_run':{'run_id':run_id,'status':status,'started_at':started_at,'ended_at':time.time()}}
                event = {'run_id':run_id,'seq':1,'event':'answer.completed','node_zh':EVENT_NAMES_ZH['answer.completed'],
                         'status':status,'phase':status.upper(),
                         'elapsed_ms':int((time.time()-started_at)*1000),'reason':'configuration snapshot interrupted'}
                result['trace']=[event]
                try:
                    self.storage.finish(run_id,session_id,tenant_id,raw_question,result,None,[event])
                except BaseException:
                    self._fail_registered_run(run_id)
                    raise
            except BaseException:
                self._fail_registered_run(run_id)
                raise
            finally:
                model_deadline.reset(deadline_marker)
            return result


    @traced("agent.service.fail_registered_run", "处理运行最终保存失败")
    def _fail_registered_run(self, run_id):
        try: self.runs.complete(run_id, {'run_id':run_id, 'status':'failed', 'answer':'执行或保存失败，请重试'})
        except Exception: self.storage.defer_failure(run_id)
        finally:
            with self.storage.lock: self.storage.tokens.pop(run_id,None)

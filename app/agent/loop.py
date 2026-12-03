"""The single Agent: one loop, one state, one decision maker.

    UNDERSTANDING  Agent Front Door -> simple_sql / simple_rag / complex / clarify / unsupported
                   simple_sql, simple_rag: one task bound to that capability, PLANNING skipped
    PLANNING       Routing Skill -> candidate solution (tasks + dependencies; complex only)
    loop:          SELECTING -> ACTING (one task, one capability) -> OBSERVING
                   -> UPDATING -> DECIDING (act / retry / clarify / replan / integrate / stop)
    INTEGRATING    Composer
Skills and capabilities are called; they never call each other or loop.
"""
from __future__ import annotations

from app.observability.runtime import traced, current_context, trace_health

import time
from typing import Any, Callable

from ..capabilities.base import CapabilityRegistry, RunContext
from ..infra.gateway import ModelGateway
from ..infra.llm import LLMError
from ..infra.model_policy import rules_enabled, pinned_policy, model_deadline
from ..skills.follow_up import previous_turn
from ..skills.references import ReferenceManager, ReferenceSnapshot
from ..skills.understanding_routing import UnderstandingRoutingSkill
from .binder import Binder
from .composer import Composer
from .control import AgentConfig, CancellationRequested, CancellationToken, Deadline, StepTimeout, run_step
from .decider import Decider, Decision
from .state import AgentRun, AgentState, Observation, RunRequest, Task, new_id
from .trace import Sink, Trace

TERMINAL_PHASE = {"succeeded": "SUCCEEDED", "partial": "PARTIAL", "failed": "FAILED", "clarify": "WAITING_INPUT",
                  "cancelled": "CANCELLED", "budget_exceeded": "BUDGET_EXCEEDED"}


class AgentLoop:
    def __init__(self, *, config: AgentConfig, registry: CapabilityRegistry, references: ReferenceManager,
                 understanding: UnderstandingRoutingSkill, composer: Composer,
                 gateway: ModelGateway | None = None, trace_sink: Sink | None = None):
        self.config, self.registry, self.references = config, registry, references
        # 一个 skill、两个阶段：前置路由与复杂规划各自一次模型调用、一条步超时；直达请求只有前一次
        self.skill, self.composer = understanding, composer
        self.gateway = gateway
        self.trace_sink = trace_sink
        self.decider = Decider(config.max_loops, config.max_replans)

    # ================================================================== entry
    @pinned_policy()
    @traced('agent.loop.AgentLoop.run', '执行智能体运行')
    def run(self, request: RunRequest, token: CancellationToken | None = None,
            on_state: Callable[[AgentState], None] | None = None) -> dict[str, Any]:
        token = token or CancellationToken()
        refs = getattr(self, "reference_snapshot", None) or self.references.snapshot()           # pinned for the whole run
        run = AgentRun(request.run_id or new_id("run"), request.request_id or new_id("req"), request.tenant_id,
                       request.session_id, entry_reason=request.entry_reason, started_at=request.context.get("_service_started_at", time.time()))
        from app.observability.integration import execution_scope
        with execution_scope(trace_id=current_context().trace_id if current_context() else request.trace_id or run.run_id,
                             run_id=run.run_id, task_id=None, attempt_id=None):
            run.execution_mode = "rule_test" if rules_enabled() else "production"
            state = AgentState(request.question, dict(request.context or {}), run, current_context().trace_id if current_context() else request.trace_id or run.run_id,
                               references=refs.meta())
            trace = Trace(state.trace_id, run.run_id, self.trace_sink)
            inherited_deadline = model_deadline.get()
            deadline = Deadline(min(self.config.max_seconds, max(0,inherited_deadline-time.monotonic())) if inherited_deadline else self.config.max_seconds)
            if on_state:
                on_state(state)
            trace.emit("agent.loop.started", request_id=run.request_id, tenant_id=run.tenant_id, session_id=run.session_id,
                       entry_reason=run.entry_reason, question=state.question, execution_mode=run.execution_mode,
                       caller=(state.context or {}).get("caller"),
                       references=refs.meta(),
                       budget={"max_loops": self.config.max_loops, "max_seconds": self.config.max_seconds})
            try:
                self._understand_and_plan(state, refs, trace, token, deadline)
                if state.plan.route_type == "clarify":
                    return self._finish(state, trace, "clarify", Decision("clarify", "routing returned clarification"), token, deadline)
                decision = self._loop(state, refs, trace, token, deadline)
                return self._conclude(state, trace, token, deadline, decision)
            except (LLMError, StepTimeout) as exc:
                failure = {"stage": run.phase, "reason": str(exc)}
                state.model_failure = failure
                trace.emit("agent.stage.failed", **failure)
                return self._finish(state, trace, "failed", Decision("fail", str(exc)), token, deadline)
            except CancellationRequested as exc:
                run.cancel_reason = exc.reason
                trace.emit("agent.loop.cancelled", reason=exc.reason, loop_count=run.loop_count, current_step=run.current_step)
                for t in state.plan.tasks if state.plan else []:
                    if t.status in ("running", "ready", "pending"):
                        t.status = "cancelled"
                return self._finish(state, trace, "cancelled", Decision("fail", f"cancelled: {exc.reason}"))

        # ================================================================== phases
    @traced('agent.loop.AgentLoop._phase', '推进智能体状态')
    def _phase(self, state: AgentState, trace: Trace, phase: str) -> None:
        state.run.phase = phase
        trace.phase = phase

    @traced('agent.loop.AgentLoop._understand_and_plan', '理解请求与创建计划')
    def _understand_and_plan(self, state, refs: ReferenceSnapshot, trace: Trace, token, deadline) -> None:
        self._phase(state, trace, "UNDERSTANDING")
        started = time.monotonic()
        # 追问判定完全在模型侧：前置路由的 prompt 带上一轮摘要，模型返回 is_follow_up 与
        # 一句自包含的 rewritten_question；本次运行把这份改写问题当作后续所有阶段的问题。
        router = self.skill.frontdoor
        try:
            frontdoor = run_step(lambda: self.skill.classify(state.question, state.context, refs, trace.emit),
                                 deadline.clamp(self.config.intent_timeout_s), token, "intent")
        except StepTimeout:
            if not rules_enabled():
                raise
            trace.emit("skill.fallback", skill=router.name, reason="step timeout")
            frontdoor = router.fallback(state.question, state.context, refs)
        latency_ms = int((time.monotonic() - started) * 1000)
        state.frontdoor = frontdoor.to_dict()
        state.intent = router.to_intent_result(frontdoor, refs)
        state.run.entry_reason = "user_clarification" if frontdoor.conversation_relation == "clarification_reply" else "new_request"
        if frontdoor.is_follow_up:
            previous = previous_turn(state.context)
            state.follow_up = {"is_follow_up": True, "rewritten_question": frontdoor.rewritten_question,
                               "previous": previous, "source": "model"}
            # 追问留痕：改写前后的问题都进 Trace，供 /trace 与运维库核对。
            trace.emit("intent.follow_up", original_question=state.question,
                       previous_question=previous.get("question"), previous_intent=previous.get("intent"),
                       previous_run_id=previous.get("run_id"), intent=state.intent.intent,
                       decision_source=state.intent.decision_source, reason="model",
                       rewritten_question=frontdoor.rewritten_question)
            trace.emit("routing.follow_up", capability=None, original_question=state.question,
                       previous_question=previous.get("question"), rewritten_question=frontdoor.rewritten_question,
                       previous_run_id=previous.get("run_id"), previous_intent=previous.get("intent"),
                       reason="model", overridden=[])
        trace.emit("frontdoor.completed", latency_ms=latency_ms, **state.frontdoor)
        if frontdoor.undecided:
            # 前置路由没有判定：交给 Planning 决定任务，意图按规划出的任务补上后再记。
            self._plan(state, refs, trace, token, deadline)
            state.intent = router.to_intent_result(router.resolve(
                frontdoor, state.plan.route_type, unsupported=state.plan.answer_constraints.get("unsupported", False)), refs)
            trace.emit("intent.completed", latency_ms=latency_ms, **state.intent.to_dict())
            return
        trace.emit("intent.completed", latency_ms=latency_ms, **state.intent.to_dict())
        if frontdoor.mode in ("simple_sql", "simple_rag"):
            # 直达任务用模型改写后的问题（追问时它已经包含继承来的全部条件）。
            state.plan = self.skill.direct_plan(self._effective_question(state), frontdoor.mode, refs,
                                                self.config.task_defaults)
            # 直达路径不调用规划模型；routing.completed 照常发出，运维统计口径不变。
            trace.emit("routing.completed", latency_ms=0, task_count=len(state.plan.tasks),
                       payload=state.plan.to_dict(), bypassed=True, mode=frontdoor.mode)
            self._phase(state, trace, "TASK_LIST_READY")
        elif frontdoor.mode in ("clarify", "unsupported"):
            state.plan = self.skill.clarify_plan(frontdoor.clarification_question, refs)
            # Clarification and unsupported requests still have an internal plan so
            # persistent Trace can record the terminal route and zero task count,
            # even though the Planning model was intentionally bypassed.
            trace.emit("routing.completed", latency_ms=0, task_count=len(state.plan.tasks),
                       payload=state.plan.to_dict(), bypassed=True, mode=frontdoor.mode)
        else:
            self._plan(state, refs, trace, token, deadline)

    @staticmethod
    def _effective_question(state) -> str:
        """后续阶段统一使用前置模型接受的改写，包含追问与澄清补充。"""
        frontdoor = state.frontdoor or {}
        return str(frontdoor.get("rewritten_question") or state.question)

    @traced('agent.loop.AgentLoop._plan', '规划或重新规划任务')
    def _plan(self, state, refs: ReferenceSnapshot, trace: Trace, token, deadline) -> None:
        self._phase(state, trace, "PLANNING")
        started = time.monotonic()
        capabilities = self.registry.names()
        plan_fn = lambda: self.skill.plan(self._effective_question(state), state.intent, state.context,  # noqa: E731
                                          capabilities, refs, self.config.task_defaults, trace.emit)
        try:
            plan = run_step(plan_fn, deadline.clamp(self.config.routing_timeout_s), token, "routing")
        except StepTimeout:
            if not rules_enabled():
                raise
            trace.emit("skill.fallback", skill=self.skill.routing.name, reason="step timeout")
            plan = self.skill.rule_plan(state.question, state.intent, refs.stage("routing").yaml("routing-rules"),
                                        refs.stage("routing"), refs, self.config.task_defaults)
        if state.plan and state.run.entry_reason == "replan":
            # keep succeeded tasks; new plan supplies the rest
            done = [t for t in state.plan.tasks if t.status == "succeeded"]
            plan.tasks = done + plan.tasks
        state.plan = plan
        trace.emit("routing.completed", latency_ms=int((time.monotonic() - started) * 1000),
                   task_count=len(plan.tasks), payload=plan.to_dict())
        if plan.route_type != "clarify":
            self._phase(state, trace, "TASK_LIST_READY")

    @traced('agent.loop.AgentLoop._loop', '调度任务循环')
    def _loop(self, state: AgentState, refs: ReferenceSnapshot, trace: Trace, token, deadline) -> Decision:
        binder = Binder(refs.stage("routing").yaml("routing-rules"))
        while True:
            token.throw_if_cancelled()
            self._phase(state, trace, "DECIDING")
            decision = self.decider.decide(state, deadline)
            trace.emit("agent.decision", decision=decision.kind, reason=decision.reason,
                       task_id=decision.task.task_id if decision.task else None)
            if decision.kind == "replan":
                state.run.replan_count += 1
                state.run.entry_reason = "replan"
                state.context["replan"] = {"reason": decision.reason,
                                           "succeeded": [{"task_question": t.task_question, "capability": t.capability}
                                                         for t in state.plan.tasks if t.status == "succeeded"]}
                self._plan(state, refs, trace, token, deadline)
                continue
            if decision.kind not in ("act", "retry"):
                return decision
            self._act(state, decision.task, decision.kind == "retry", binder, refs, trace, token, deadline)

    @traced('agent.loop.AgentLoop._act', '执行或重试任务')
    def _act(self, state: AgentState, task: Task, retry: bool, binder: Binder, refs, trace: Trace, token, deadline) -> None:
        from app.observability.integration import execution_scope
        with execution_scope(task_id=task.task_id, attempt_id=None):
            self._phase(state, trace, "SELECTING")
            state.run.loop_count += 1
            state.run.current_step = task.task_id
            if retry:
                task.retry_count += 1
            capability = self.registry.get(task.capability)
            inputs = binder.bind(task, state)
            trace.emit("agent.action.selected", task_id=task.task_id, capability=task.capability, loop=state.run.loop_count,
                       retry=task.retry_count, task_question=task.task_question, inputs=inputs, bound_from=task.bound_from)

            self._phase(state, trace, "ACTING")
            task.status = "running"
            timeout_s = deadline.clamp(task.timeout_ms / 1000)
            # state.context is built by the API from the auth context; the request body cannot set it.
            tenant_scope = state.context.get("tenant_scope")
            attempt_id = f"{state.run.run_id}:{task.task_id}:{task.retry_count}"
            with execution_scope(attempt_id=attempt_id):
                ctx = RunContext(state.run.run_id, state.trace_id, state.run.tenant_id, trace.bind(task.task_id, attempt_id, time.monotonic() + timeout_s, token), timeout_s, refs,
                                 extra={"tenant_scope": tenant_scope} if tenant_scope else {},
                                 data_scope=state.context.get("data_scope"))
                started = time.monotonic()
                try:
                    if capability is None:
                        raise ValueError(f"capability {task.capability!r} not registered")
                    def invoke():
                        from ..infra.model_policy import model_event_emit
                        marker = model_event_emit.set(ctx.emit)
                        ctx.emit('task.attempt.started', capability=task.capability)
                        try:
                            return capability.invoke(inputs, ctx)
                        finally:
                            ctx.emit('task.actual.finished', capability=task.capability)
                            model_event_emit.reset(marker)
                    observation = run_step(invoke, timeout_s, token, task.capability)
                except StepTimeout as exc:
                    trace.emit("task.wait.stopped", task_id=task.task_id, attempt_id=attempt_id, reason="deadline", worker_terminated=False)
                    observation = Observation.failure("TOOL_TIMEOUT", str(exc), True, capability=task.capability)
                except CancellationRequested:
                    trace.emit("task.wait.stopped", task_id=task.task_id, attempt_id=attempt_id, reason="cancel_requested", worker_terminated=False)
                    task.status = "cancelled"
                    raise
                except Exception as exc:  # a capability bug must not crash the agent
                    observation = Observation.failure("TOOL_ERROR", f"{type(exc).__name__}: {exc}", False, capability=task.capability)
                finally:
                    ctx.emit.close()
                observation.latency_ms = observation.latency_ms or int((time.monotonic() - started) * 1000)

                self._phase(state, trace, "OBSERVING")
                task.observation = observation
                if observation.status in ("success", "empty"):
                    task.status, task.error = "succeeded", None
                elif observation.status == "partial":
                    task.status = "partial"
                    task.error = observation.error or {"code": "INCOMPLETE_RESULT", "message": "结果不完整，不能用于下游任务", "retryable": False}
                elif observation.status == "need_clarify":
                    task.status = "failed"
                    task.error = {"code": "NEED_CLARIFY", "message": observation.data.get("clarification_question", ""), "retryable": False}
                    state.clarification = {"task_id": task.task_id, "question": observation.data.get("clarification_question"),
                                           "candidates": observation.data.get("candidates", [])}
                else:
                    task.status, task.error = "failed", observation.error
                state.observations.append({"task_id": task.task_id, "status": observation.status, "latency_ms": observation.latency_ms})

                self._phase(state, trace, "UPDATING")
                trace.emit("agent.observation.received", task_id=task.task_id, capability=task.capability,
                           status=observation.status, task_status=task.status, latency_ms=observation.latency_ms,
                           retry_count=task.retry_count, backend=observation.backend, error=observation.error,
                           summary=self._summary(observation))

    # ================================================================== endings
    @traced('agent.loop.AgentLoop._conclude', '判定运行结果')
    def _conclude(self, state: AgentState, trace: Trace, token, deadline, decision: Decision) -> dict[str, Any]:
        tasks = state.plan.tasks
        if decision.kind == "clarify":
            return self._finish(state, trace, "clarify", decision)
        succeeded = [t for t in tasks if t.status == "succeeded"]
        # a task that ran but could not answer (RAG evidence insufficient) makes the run partial;
        # an empty SQL result is a valid answer ("0 条")
        complete = [t for t in succeeded if t.observation and t.observation.status in ("success", "empty")]
        if decision.kind == "budget_exceeded":
            status = "budget_exceeded"
        elif decision.kind == "fail" or not complete:
            status = "failed"
        else:
            status = "succeeded" if len(complete) == len(tasks) else "partial"
        # A run that ends here never runs its remaining tasks, so they must not stay pending/ready
        # in the response ("finished but still pending" confuses callers). The cancel path already
        # marks them cancelled; budget/fail endings mark them skipped.
        skipped = [t for t in tasks if t.status in ("pending", "ready", "running")]
        for t in skipped:
            t.status = "skipped"
        if skipped:
            trace.emit("agent.tasks.skipped", reason=decision.reason, status=status,
                       task_ids=[t.task_id for t in skipped])
        return self._finish(state, trace, status, decision, token, deadline)

    @traced('agent.loop.AgentLoop._finish', '合成并结束运行')
    def _finish(self, state: AgentState, trace: Trace, status: str, decision: Decision,
                token: CancellationToken | None = None, deadline: Deadline | None = None) -> dict[str, Any]:
        composed: dict[str, Any] = {"answer": "", "evidence": [], "compose_backend": "template", "fallback_reason": None}
        if status == "clarify":
            composed["answer"] = self.composer.clarification(state)
        elif status == "cancelled":
            composed["answer"] = f"运行已取消（{state.run.cancel_reason}）。"
        else:
            self._phase(state, trace, "INTEGRATING")
            budget = deadline.clamp(self.config.compose_timeout_s) if deadline else 0
            try:
                if budget > 1 and token is not None:
                    composed = run_step(lambda: self.composer.compose(state, budget, trace.emit), budget, token, "compose")
                else:
                    composed = {**composed, **self._draft_only(state), "fallback_reason": "no time left for polishing"}
            except CancellationRequested as exc:
                status = "cancelled"
                state.run.cancel_reason = exc.reason
                composed = {**composed, "answer": f"运行已取消（{exc.reason}）。", "fallback_reason": "compose cancelled"}
            except StepTimeout as exc:
                composed = {**composed, **self._draft_only(state), "fallback_reason": f"compose interrupted: {exc}"}
            if status == "budget_exceeded":
                composed["answer"] = "（已达到运行预算上限，以下为已完成部分的结果）\n\n" + composed["answer"]
        if state.model_failure:
            failure = state.model_failure
            composed["answer"] = f"{failure['stage']} 阶段失败：{failure['reason']}。" + composed["answer"]
        if state.run.execution_mode == "rule_test":
            composed["answer"] = "【规则测试】以下结果仅供测试验证。\n\n" + composed["answer"]
        if token is not None and token.cancelled:
            status = "cancelled"
            state.run.cancel_reason = token.reason
            composed = {**composed, "answer": f"运行已取消（{token.reason}）。", "evidence": []}
        state.run.status = status
        self._phase(state, trace, TERMINAL_PHASE[status])
        state.run.ended_at = time.time()
        # 回答原文只发给 trace sink（落运维库供试运行周报看差评原文），
        # 不进响应里的 trace 数组——响应本身已经有 `answer` 字段。
        trace.emit("answer.text", _sink_only=True, answer=str(composed.get("answer") or ""),
                   clarify=status == "clarify")
        trace.emit("answer.completed", status=status, execution_mode=state.run.execution_mode, loop_count=state.run.loop_count, reason=decision.reason,
                   compose_backend=composed.get("compose_backend"), fallback_reason=composed.get("fallback_reason"),
                   evidence_count=len(composed.get("evidence", [])),
                   elapsed_ms=int((state.run.ended_at - state.run.started_at) * 1000))
        return self._response(state, trace, composed)

    def _draft_only(self, state: AgentState) -> dict[str, Any]:
        draft = self.composer.draft(state)
        return {"answer": draft["text"], "evidence": draft["evidence"], "compose_backend": "template"}

    @staticmethod
    def _summary(obs: Observation) -> dict[str, Any]:
        d = obs.data
        if "rows" in d:
            return {"metric": d.get("metric", {}).get("name"), "row_count": d.get("row_count"),
                    "decision_source": d.get("decision_source"), "filters": d.get("filters_display")}
        if "answer" in d:
            return {"evidence": len(obs.evidence), "generate_backend": d.get("generate_backend"),
                    "retrieval_mode": d.get("search", {}).get("retrieval_mode"), "insufficient": d.get("insufficient")}
        return {k: d[k] for k in list(d)[:3]}

    def _response(self, state: AgentState, trace: Trace, composed: dict[str, Any]) -> dict[str, Any]:
        trace.settle()
        run = state.run
        tasks = state.plan.tasks if state.plan else []
        return {
            "status": run.status, "execution_mode": run.execution_mode, "run_id": run.run_id, "trace_id": state.trace_id, "question": state.question,
            "effective_question": self._effective_question(state),
            "phase": run.phase, "entry_reason": run.entry_reason, "loop_count": run.loop_count,
            "answer": composed["answer"], "evidence": composed.get("evidence", []),
            "compose_backend": composed.get("compose_backend"), "compose_fallback_reason": composed.get("fallback_reason"),
            "clarification": state.clarification or ({"question": state.plan.clarification_question}
                                                     if state.plan and state.plan.route_type == "clarify" else None),
            "frontdoor": state.frontdoor,
            "intent": state.intent.to_dict() if state.intent else None,
            "plan": state.plan.to_dict() if state.plan else None,
            "results": [{"task_id": t.task_id, "capability": t.capability, "task_question": t.task_question,
                         "status": t.status, "retry_count": t.retry_count, "bound_from": t.bound_from,
                         "observation": t.observation.to_dict() if t.observation else None, "error": t.error} for t in tasks],
            "agent_run": {k: v for k, v in vars(run).items()},
            "references": state.references,
            "configuration": {**getattr(self, "snapshot_meta", {}), "execution_mode":run.execution_mode},
            "cancel_reason": run.cancel_reason,
            "trace": trace.to_list(),
            "observability": {"backend_spans":trace_health(state.trace_id),"frontend":"not_collected_or_merged"},
        }

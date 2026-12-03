"""Single Agent Harness: one while loop, five tools, no static plan.

The model sees the full transcript plus the five tool declarations on every
turn and decides the next step itself. The Harness only admits the run, injects
tenant scope, validates tool arguments, enforces budgets, normalizes evidence,
returns the model answer directly, and persists the same response contract the previous
loop exposed (`frontdoor` / `intent` / `plan` / `results`).
"""
from __future__ import annotations

from app.observability.runtime import traced, current_context, trace_health

import json
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable

import jsonschema

from ..capabilities.base import CapabilityRegistry, RunContext
from ..infra.gateway import ModelGateway
from ..infra.llm import LLMError
from ..infra.model_policy import pinned_policy, model_deadline, model_event_emit, rules_enabled
from ..skills.follow_up import SUB_INTENTS, previous_turn
from ..skills.references import ReferenceManager, ReferenceSnapshot
from .composer import (CITE_RE, SECTION_DATA, SECTION_LAW, SECTION_NOTE, Composer)
from .control import AgentConfig, CancellationRequested, CancellationToken, Deadline, StepTimeout, run_step
from .state import (AgentRun, AgentState, IntentResult, Observation, RoutePlan, RunRequest,
                    RAG_CAPABILITY, SQL_CAPABILITY, Task, new_id)
from .tools import (CATALOG_SEARCH, FINISH, QUERY_METRICS, REGULATION_ASK, REGULATION_SEARCH,
                    TOOLS_BY_NAME, ToolExecutor, openai_tools, tool_result_payload)
from .trace import Sink, Trace

TERMINAL_PHASE = {"succeeded": "SUCCEEDED", "partial": "PARTIAL", "failed": "FAILED", "clarify": "WAITING_INPUT",
                  "cancelled": "CANCELLED", "budget_exceeded": "BUDGET_EXCEEDED"}
CONTEXT_EXCLUDED = {"previous_turn", "pending_clarification", "clarification", "follow_up",
                    "data_scope", "tenant_scope", "caller", "interrupted_run_id"}
EVIDENCE_TOOLS = {QUERY_METRICS, REGULATION_SEARCH, REGULATION_ASK}
MAX_TRANSCRIPT_CHARS = 6000


@dataclass
class _LoopContext:
    state: AgentState
    refs: ReferenceSnapshot
    trace: Trace
    messages: list[dict[str, Any]] = field(default_factory=list)
    tasks: list[Task] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    evidence_index: dict[str, dict[str, Any]] = field(default_factory=dict)
    steps: int = 0
    tool_calls: int = 0


class AgentHarness:
    """AgentLoop-compatible entry point used by AgentService."""

    name = "agent_harness"

    def __init__(self, *, config: AgentConfig, registry: CapabilityRegistry, references: ReferenceManager,
                 gateway: ModelGateway, trace_sink: Sink | None = None):
        self.config, self.registry, self.references = config, registry, references
        self.gateway = gateway
        self.trace_sink = trace_sink
        settings = getattr(gateway, "settings", None)
        self.executor = ToolExecutor(registry, regulations_dir=getattr(settings, "regulations_dir", None))
        self.max_steps = max(1, int(getattr(config, "max_loops", 8) or 8))
        self.model_timeout_s = float(getattr(config, "agent_timeout_s", 25) or 25)

    # ================================================================== entry
    @pinned_policy()
    @traced('agent.harness.AgentHarness.run', '执行单循环智能体运行')
    def run(self, request: RunRequest, token: CancellationToken | None = None,
            on_state: Callable[[AgentState], None] | None = None) -> dict[str, Any]:
        token = token or CancellationToken()
        refs = getattr(self, "reference_snapshot", None) or self.references.snapshot()
        run = AgentRun(request.run_id or new_id("run"), request.request_id or new_id("req"), request.tenant_id,
                       request.session_id, entry_reason=request.entry_reason,
                       started_at=request.context.get("_service_started_at", time.time()))
        from app.observability.integration import execution_scope
        trace_id = current_context().trace_id if current_context() else request.trace_id or run.run_id
        with execution_scope(trace_id=trace_id, run_id=run.run_id, task_id=None, attempt_id=None):
            run.execution_mode = "rule_test" if rules_enabled() else "production"
            state = AgentState(request.question, dict(request.context or {}), run, trace_id, references=refs.meta())
            trace = Trace(state.trace_id, run.run_id, self.trace_sink)
            inherited_deadline = model_deadline.get()
            deadline = Deadline(min(self.config.max_seconds, max(0, inherited_deadline - time.monotonic()))
                                if inherited_deadline else self.config.max_seconds)
            if on_state:
                on_state(state)
            trace.emit("agent.loop.started", request_id=run.request_id, tenant_id=run.tenant_id,
                       session_id=run.session_id, entry_reason=run.entry_reason, question=state.question,
                       execution_mode=run.execution_mode, caller=(state.context or {}).get("caller"),
                       references=refs.meta(),
                       budget={"max_steps": self.max_steps, "max_seconds": self.config.max_seconds})
            loop_ctx = _LoopContext(state=state, refs=refs, trace=trace,
                                    messages=[{"role": "system", "content": self._system_prompt(refs)},
                                              {"role": "user", "content": self._user_prompt(state)}])
            if not state.question.strip():
                return self._finalize(loop_ctx, status="clarify", answer=self._clarification_text(refs, "empty"),
                                      resolved=state.question, reason="empty question", compose_backend="template")
            try:
                return self._run_loop(loop_ctx, token, deadline)
            except (LLMError, StepTimeout) as exc:
                failure = {"stage": run.phase, "reason": str(exc)}
                state.model_failure = failure
                trace.emit("agent.stage.failed", **failure)
                return self._finalize(loop_ctx, status="failed", answer=f"{run.phase} 阶段失败：{exc}。",
                                      resolved=state.question, reason=str(exc), compose_backend="template")
            except CancellationRequested as exc:
                run.cancel_reason = exc.reason
                trace.emit("agent.loop.cancelled", reason=exc.reason, loop_count=run.loop_count,
                           current_step=run.current_step)
                return self._finalize(loop_ctx, status="cancelled", answer=f"运行已取消（{exc.reason}）。",
                                      resolved=state.question, reason=f"cancelled: {exc.reason}",
                                      compose_backend="template")

    # ================================================================== loop
    @traced('agent.harness.AgentHarness._run_loop', '推进单循环智能体')
    def _run_loop(self, ctx: _LoopContext, token: CancellationToken, deadline: Deadline) -> dict[str, Any]:
        state, trace = ctx.state, ctx.trace
        tools = openai_tools()
        forced_reason = ""
        while True:
            token.throw_if_cancelled()
            if ctx.steps >= self.max_steps:
                forced_reason = f"step budget exhausted ({self.max_steps})"
                break
            if deadline.remaining <= 0:
                forced_reason = "time budget exhausted"
                break
            self._phase(state, trace, "DECIDING")
            timeout_s = deadline.clamp(self.model_timeout_s)
            response = run_step(
                lambda: self.gateway.chat_messages("agent", ctx.messages, tools=tools,
                                                   tool_choice="auto",
                                                   timeout_s=timeout_s, emit=trace.emit),
                timeout_s, token, "agent")
            ctx.steps += 1
            state.run.loop_count = ctx.steps
            trace.emit("agent.decision", decision="model", reason="agent turn", loop=ctx.steps,
                       text=(response.text or "")[:300],
                       tool_calls=[str((call.get("function") or {}).get("name") or "")
                                   for call in response.tool_calls])
            if not response.tool_calls:
                # A normal assistant response is the final answer of this same loop.
                # Do not demand an additional finish call or rewrite the answer.
                return self._complete(ctx, {"status": "success", "answer": response.text or ""})
            ctx.messages.append({"role": "assistant", "content": response.text or None,
                                 "tool_calls": response.tool_calls})
            finished: dict[str, Any] | None = None
            for call in response.tool_calls:
                function = call.get("function") or {}
                name = str(function.get("name") or "")
                args, problem = self._parse_arguments(name, function.get("arguments"))
                if problem:
                    ctx.messages.append(self._tool_message(call, {
                        "status": "failed",
                        "error": {"code": "INVALID_ARGUMENTS", "message": problem, "retryable": True}}))
                    continue
                if name == FINISH:
                    finished = args
                    break
                outcome = self._run_tool(ctx, call, name, args, token, deadline)
                ctx.messages.append(self._tool_message(call, outcome))
            if finished is not None:
                return self._complete(ctx, finished)
        return self._forced_finish(ctx, forced_reason, token, deadline)

    # ================================================================== tools
    def _parse_arguments(self, name: str, raw: Any) -> tuple[dict[str, Any], str | None]:
        spec = TOOLS_BY_NAME.get(name)
        if spec is None:
            return {}, f"未知工具 {name!r}；只能调用 {', '.join(TOOLS_BY_NAME)}"
        try:
            args = raw if isinstance(raw, dict) else json.loads(raw or "{}")
        except (TypeError, json.JSONDecodeError) as exc:
            return {}, f"{name} 参数不是合法 JSON：{exc}"
        if not isinstance(args, dict):
            return {}, f"{name} 参数必须是 JSON 对象"
        # finish transports the model's final response; it is not an executable
        # data-access tool. Optional answer metadata never starts a repair turn.
        if name == FINISH:
            return args, None
        try:
            jsonschema.validate(instance=args, schema=spec.parameters)
        except jsonschema.ValidationError as exc:
            path = ".".join(str(part) for part in exc.path) or "arguments"
            return {}, f"{name} 参数不合法（{path}）：{exc.message}"
        return args, None

    @traced('agent.harness.AgentHarness._run_tool', '校验并执行一次工具调用')
    def _run_tool(self, ctx: _LoopContext, call: dict[str, Any], name: str, args: dict[str, Any],
                  token: CancellationToken, deadline: Deadline) -> dict[str, Any]:
        from app.observability.integration import execution_scope
        state, trace = ctx.state, ctx.trace
        ctx.tool_calls += 1
        task_id = f"tool_{ctx.tool_calls:02d}"
        state.run.current_step = task_id
        timeout_s = deadline.clamp(self._tool_timeout(name))
        attempt_id = f"{state.run.run_id}:{task_id}:0"
        emit = trace.bind(task_id, attempt_id, time.monotonic() + timeout_s, token)
        tenant_scope = state.context.get("tenant_scope")
        extra = {"original_question": state.question}
        if tenant_scope:
            extra["tenant_scope"] = tenant_scope
        run_ctx = RunContext(state.run.run_id, state.trace_id, state.run.tenant_id, emit, timeout_s, ctx.refs,
                             extra=extra, data_scope=state.context.get("data_scope"))
        self._phase(state, trace, "SELECTING")
        trace.emit("agent.action.selected", task_id=task_id, capability=name, loop=ctx.steps, inputs=args)
        self._phase(state, trace, "ACTING")
        started = time.monotonic()
        try:
            with execution_scope(task_id=task_id, attempt_id=None):
                def invoke():
                    marker = model_event_emit.set(emit)
                    emit("task.attempt.started", capability=name)
                    try:
                        return self.executor.execute(name, args, run_ctx)
                    finally:
                        emit("task.actual.finished", capability=name)
                        model_event_emit.reset(marker)
                observation = run_step(invoke, timeout_s, token, name)
        except StepTimeout as exc:
            observation = Observation.failure("TOOL_TIMEOUT", str(exc), True, backend="harness")
        except CancellationRequested:
            raise
        except Exception as exc:  # a tool bug must not crash the run
            observation = Observation.failure("TOOL_ERROR", f"{type(exc).__name__}: {exc}", False,
                                              backend="harness")
        finally:
            emit.close()
        observation.latency_ms = observation.latency_ms or int((time.monotonic() - started) * 1000)
        self._phase(state, trace, "OBSERVING")
        observation = self._renumber_evidence(ctx, observation)
        payload = tool_result_payload(observation)
        task = self._record_task(ctx, task_id, name, args, observation)
        state.observations.append({"task_id": task_id, "status": observation.status,
                                   "latency_ms": observation.latency_ms})
        trace.emit("agent.observation.received", task_id=task_id, capability=name,
                   status=observation.status, task_status=task.status,
                   latency_ms=observation.latency_ms, retry_count=0, backend=observation.backend,
                   error=observation.error, summary=self._summary(observation))
        self._phase(state, trace, "DECIDING")
        return payload

    def _tool_timeout(self, name: str) -> float:
        if name == CATALOG_SEARCH:
            return 10.0
        capability = SQL_CAPABILITY if name == QUERY_METRICS else RAG_CAPABILITY
        defaults = self.config.task_defaults(capability) if hasattr(self.config, "task_defaults") else {}
        return max(1.0, float(defaults.get("timeout_ms", 20000)) / 1000)

    def _record_task(self, ctx: _LoopContext, task_id: str, name: str, args: dict[str, Any],
                     observation: Observation) -> Task:
        if name not in EVIDENCE_TOOLS:
            # catalog_search is a lookup aid, not a compat task.
            return Task(task_id=task_id, task_question="", capability=name, inputs=args,
                        expected_output={}, status="succeeded")
        capability = SQL_CAPABILITY if name == QUERY_METRICS else RAG_CAPABILITY
        if observation.status in ("success", "empty"):
            status = "succeeded"
        elif observation.status == "partial":
            status = "partial"
        else:
            status = "failed"
        error = observation.error
        if observation.status == "need_clarify":
            question = observation.data.get("clarification_question")
            ctx.state.clarification = {"task_id": task_id, "question": question,
                                       "candidates": observation.data.get("candidates", [])}
            error = {"code": "NEED_CLARIFY", "message": str(question or ""), "retryable": False}
        task = Task(task_id=task_id,
                    task_question=str(args.get("question") or args.get("query") or ""),
                    capability=capability, inputs=args, expected_output={}, status=status,
                    observation=observation, error=error)
        ctx.tasks.append(task)
        return task

    def _renumber_evidence(self, ctx: _LoopContext, observation: Observation) -> Observation:
        """Give this run one evidence numbering; several tools never reuse [1]."""
        mapping: dict[int, int] = {}
        evidence: list[dict[str, Any]] = []
        for item in observation.evidence or []:
            local = int(item.get("n") or 0)
            key = f"{item.get('chunk_id') or item.get('doc_id') or ''}|{item.get('citation') or ''}"
            if key in ctx.evidence_index:
                global_n = int(ctx.evidence_index[key]["n"])
                mapping[local] = global_n
                evidence.append({**item, "n": global_n})
                continue
            global_n = len(ctx.evidence) + 1
            normalized = {**item, "n": global_n}
            ctx.evidence.append(normalized)
            ctx.evidence_index[key] = normalized
            mapping[local] = global_n
            evidence.append(normalized)
        if not mapping:
            return observation
        data = dict(observation.data or {})
        answer = data.get("answer")
        if isinstance(answer, str) and answer:
            data["answer"] = CITE_RE.sub(
                lambda m: f"[{mapping.get(int(m.group(1)), int(m.group(1)))}]", answer)
        citations = data.get("citations")
        if isinstance(citations, list):
            data["citations"] = [mapping.get(int(n), int(n)) for n in citations
                                 if isinstance(n, (int, str)) and str(n).isdigit()]
        return replace(observation, data=data, evidence=evidence)

    # ================================================================== finish
    def _complete(self, ctx: _LoopContext, args: dict[str, Any]) -> dict[str, Any]:
        status = str(args.get("status") or "")
        state = ctx.state
        answer = str(args.get("answer") or "")
        resolved = str(args.get("resolved_question") or "").strip() or state.question
        if status in ("clarify", "unsupported"):
            question = str(args.get("clarification_question") or answer).strip()
            if status == "clarify":
                state.clarification = {"task_id": None, "question": question, "candidates": []}
            return self._finalize(ctx, status="clarify", answer=question or answer, resolved=resolved,
                                  reason=f"model finish ({status})", compose_backend="model",
                                  finish_status=status)
        run_status = "succeeded" if status == "success" else "partial"
        return self._finalize(ctx, status=run_status, answer=answer, resolved=resolved,
                              reason=f"model finish ({status})", compose_backend="model",
                              finish_status=status)

    def _forced_finish(self, ctx: _LoopContext, reason: str, token: CancellationToken,
                       deadline: Deadline) -> dict[str, Any]:
        if ctx.state.clarification:
            question = str(ctx.state.clarification.get("question") or "请补充问题信息。")
            return self._finalize(ctx, status="clarify", answer=question, resolved=ctx.state.question,
                                  reason=reason, compose_backend="template",
                                  fallback_reason="clarification required")
        answer = self._template(ctx)
        status = "partial" if ctx.tasks or ctx.evidence else "failed"
        return self._finalize(ctx, status=status, answer=answer, resolved=ctx.state.question,
                              reason=reason, compose_backend="template", fallback_reason=reason)

    # ================================================================== prompts
    def _system_prompt(self, refs: ReferenceSnapshot) -> str:
        try:
            intent_ref = refs.stage("intent")
            catalog = intent_ref.docs.get("references/intent-catalog.md", "")
            clarification = (intent_ref.yaml("intent-rules") or {}).get("clarification") or {}
        except Exception:
            catalog, clarification = "", {}
        try:
            data_as_of = str(refs.stage("metrics").yaml("metrics").get("data_as_of") or "")
        except Exception:
            data_as_of = ""
        date_line = (f"当前业务基准日：{data_as_of}（“今年”指 {data_as_of[:4]} 年）。"
                     if len(data_as_of) >= 4 else "")
        clarify_text = "；".join(f"{k}：{v}" for k, v in clarification.items())
        return (
            "你是扬州市危化品安全监管的问答 Agent。你在一个循环里工作：每轮自己决定调用哪件工具，"
            f"读取工具结果后继续判断，所有诉求处理完后直接输出最终答案。最多 {self.max_steps} 步。\n\n"
            f"{date_line}\n"
            "工具与选择：\n"
            "- catalog_search：不确定指标名、过滤槽位或码值时先查；也可以查法规文档目录。\n"
            "- query_metrics：查业务数据。一次只查一个指标、一套过滤条件；多个独立指标分开调用。"
            "空结果是有效答案（0），不是错误。\n"
            "- regulation.search：只取法规条款证据，优先用它检索，再在本循环中组织最终答案。\n"
            "- regulation.ask：依据证据生成带 [n] 引用的法规回答；需要现成答案时用。\n"
            "- 同一个法规诉求只用 search 或 ask 之一，不要先 search 再 ask 重复检索。\n"
            "- finish：可选的结构化结束方式，用于提交状态、clarification_question 或 resolved_question；普通答复直接输出正文即可。\n\n"
            "决策规则：\n"
            "1. 先判断用户要什么：业务数据、法规要求、还是两者都要。逐项检查所有诉求，仍有待查询部分时继续调用对应工具，取齐依据后统一回答。\n"
            "2. 不要编造任何数字、条款或结论。数字只能来自本轮工具结果或用户问题；法规结论只能用工具返回的证据，"
            "并用 [n] 标注，编号只能来自本轮 evidence。\n"
            "3. 用户说“今年”“去年”“上个月”“近30天”等相对时间时，原样保留在问题里交给 query_metrics 解析，"
            "不要自行换算成具体年份，也不要把 time_range 填成推算的日期；只有用户明确写出年份或日期时才填 time_range。\n"
            "4. 缺少必要信息（指代不明、缺少业务对象且上下文无法补齐）时，立即 finish(status=\"clarify\")，"
            "在 clarification_question 里直接问缺什么。缺少时间或地区时不要澄清，使用默认范围。\n"
            "5. 与危化品监管数据和法规无关时，finish(status=\"unsupported\")，说明当前支持范围。\n"
            "6. 追问或澄清补充：用户消息里带上一轮摘要或待澄清上下文时，合并上一轮未被覆盖的条件，"
            "把完整问题写进 finish 的 resolved_question。不要丢掉上一轮的地区、时间、对象、作业类型等条件。\n"
            "7. 所有诉求处理完成时直接作答；不要重复相同查询。工具失败时可以换一个工具或调整参数，"
            "仍无法完成就 finish(status=\"partial\") 说明缺什么。\n"
            "8. 答案直接给结论与要点，不要写工具名、调用过程或“我将要查询”这类过程话术。\n\n"
            "处理模式参考：\n"
            f"{catalog}\n"
            f"澄清话术参考：{clarify_text}\n"
        )

    def _user_prompt(self, state: AgentState) -> str:
        parts = [f"本轮用户问题：{state.question}"]
        previous = previous_turn(state.context)
        if previous:
            parts.append("上一轮摘要：" + json.dumps(previous, ensure_ascii=False, default=str)[:MAX_TRANSCRIPT_CHARS])
        pending = state.context.get("pending_clarification")
        if pending:
            parts.append("待澄清上下文：" + json.dumps(pending, ensure_ascii=False, default=str)[:1500])
        rest = {k: v for k, v in (state.context or {}).items()
                if k not in CONTEXT_EXCLUDED and not str(k).startswith("_")}
        if rest:
            parts.append("会话上下文：" + json.dumps(rest, ensure_ascii=False, default=str)[:800])
        return "\n".join(parts)

    @staticmethod
    def _clarification_text(refs: ReferenceSnapshot, key: str) -> str:
        try:
            return str(((refs.stage("intent").yaml("intent-rules") or {}).get("clarification") or {}).get(key)
                       or "请输入要查询的业务数据或法规问题。")
        except Exception:
            return "请输入要查询的业务数据或法规问题。"

    # ================================================================== template
    def _template(self, ctx: _LoopContext) -> str:
        data_parts, law_parts, notes = [], [], []
        for task in ctx.tasks:
            observation = task.observation
            if observation is None:
                notes.append(self._failure_note(task))
                continue
            if observation.status == "partial":
                notes.append(str(observation.data.get("answer") or self._failure_note(task)))
                continue
            if task.status != "succeeded":
                notes.append(self._failure_note(task))
                continue
            if task.capability == SQL_CAPABILITY:
                metric = observation.data.get("metric") or {}
                if observation.status == "empty" and metric.get("kind") == "aggregate" \
                        and not observation.data.get("dimensions"):
                    # A filtered count with no rows is a real answer: 0.
                    data_parts.append(f"{metric.get('title', '查询结果')}\n结果：0")
                else:
                    data_parts.append(Composer._render_sql(task))
                notes.extend(observation.data.get("warnings") or [])
            elif task.capability == RAG_CAPABILITY:
                answer = str(observation.data.get("answer") or "").strip()
                if not answer and observation.evidence:
                    answer = "根据检索到的条款：\n" + "\n".join(
                        f"《{e.get('title', '')}》{e.get('citation', '')}：{str(e.get('snippet', ''))[:160]}[{e['n']}]"
                        for e in observation.evidence[:3])
                if answer:
                    law_parts.append(answer)
        sections = []
        if data_parts:
            sections.append(SECTION_DATA + "\n" + "\n\n".join(data_parts))
        if law_parts:
            sections.append(SECTION_LAW + "\n" + "\n\n".join(law_parts))
        if notes:
            sections.append(SECTION_NOTE + "\n" + "\n".join(f"- {n}" for n in dict.fromkeys(notes)))
        if ctx.evidence:
            refs = "\n".join(
                f"[{e['n']}] 《{e.get('title', '')}》"
                + (f"（{e['doc_no']}）" if e.get("doc_no") else "")
                + f" {e.get('citation', '')}" for e in ctx.evidence)
            sections.append("引用：\n" + refs)
        return "\n\n".join(sections) or "未能生成结果。"

    @staticmethod
    def _failure_note(task: Task) -> str:
        error = task.error or (task.observation.error if task.observation else None) or {}
        what = "业务数据查询" if task.capability == SQL_CAPABILITY else "法规检索"
        return f"{what}未完成（{task.task_question}）：{error.get('code', 'UNKNOWN')} {error.get('message', '')}".strip()

    @staticmethod
    def _summary(observation: Observation) -> dict[str, Any]:
        data = observation.data
        if "rows" in data:
            return {"metric": (data.get("metric") or {}).get("name"), "row_count": data.get("row_count"),
                    "decision_source": data.get("decision_source"), "filters": data.get("filters_display")}
        if "answer" in data:
            return {"evidence": len(observation.evidence), "generate_backend": data.get("generate_backend"),
                    "retrieval_mode": (data.get("search") or {}).get("retrieval_mode"),
                    "insufficient": data.get("insufficient")}
        return {k: data[k] for k in list(data)[:3]}

    # ================================================================== finalize
    def _finalize(self, ctx: _LoopContext, *, status: str, answer: str, resolved: str, reason: str,
                  compose_backend: str, fallback_reason: str | None = None,
                  finish_status: str | None = None) -> dict[str, Any]:
        state, trace = ctx.state, ctx.trace
        run = state.run
        state.run.status = status
        state.run.ended_at = time.time()
        state.run.entry_reason = state.run.entry_reason or "new_request"
        self._phase(state, trace, TERMINAL_PHASE[status])
        plan, frontdoor, intent = self._compat(ctx, status, resolved, finish_status)
        state.plan, state.frontdoor, state.intent = plan, frontdoor, intent
        clarification = state.clarification or (
            {"task_id": None, "question": plan.clarification_question, "candidates": []}
            if status == "clarify" and plan.clarification_question else None)
        if run.execution_mode == "rule_test" and not answer.startswith("【规则测试】"):
            answer = "【规则测试】以下结果仅供测试验证。\n\n" + answer
        cited = {int(n) for n in CITE_RE.findall(answer)}
        evidence = [item for item in ctx.evidence if int(item["n"]) in cited] if status != "clarify" else []
        trace.emit("frontdoor.completed", latency_ms=0, **frontdoor)
        trace.emit("intent.completed", latency_ms=0, **intent.to_dict())
        trace.emit("routing.completed", latency_ms=0, task_count=len(ctx.tasks), payload=plan.to_dict(),
                   bypassed=False, mode=frontdoor.get("mode"), engine="harness")
        trace.emit("answer.text", _sink_only=True, answer=str(answer or ""), clarify=status == "clarify")
        trace.emit("answer.completed", status=status, execution_mode=run.execution_mode,
                   loop_count=run.loop_count, reason=reason, compose_backend=compose_backend,
                   fallback_reason=fallback_reason, evidence_count=len(evidence),
                   elapsed_ms=int((run.ended_at - run.started_at) * 1000))
        return self._response(ctx, answer=answer, resolved=resolved, evidence=evidence,
                              clarification=clarification, compose_backend=compose_backend,
                              fallback_reason=fallback_reason)

    def _compat(self, ctx: _LoopContext, status: str, resolved: str,
                finish_status: str | None) -> tuple[RoutePlan, dict[str, Any], IntentResult]:
        state = ctx.state
        capabilities = {task.capability for task in ctx.tasks}
        if SQL_CAPABILITY in capabilities and RAG_CAPABILITY in capabilities:
            route_type, intent_name, mode = "hybrid", "hybrid", "complex"
        elif SQL_CAPABILITY in capabilities:
            route_type, intent_name, mode = "sql_only", "metrics", "simple_sql"
        elif RAG_CAPABILITY in capabilities:
            route_type, intent_name, mode = "rag_only", "qa_rag", "simple_rag"
        elif status in ("succeeded", "partial"):
            route_type, intent_name, mode = "direct", "direct", "direct"
        else:
            route_type, intent_name, mode = "clarify", "clarify", "clarify"
        if status == "clarify":
            intent_name = "unsupported" if finish_status == "unsupported" else "clarify"
            mode = "unsupported" if finish_status == "unsupported" else "clarify"
        clarification_question = (state.clarification or {}).get("question")
        if status == "clarify" and not clarification_question:
            clarification_question = "请补充问题信息。"
        try:
            reference_hash = ctx.refs["metrics"].hash
            reference_version = ctx.refs["metrics"].version
        except Exception:
            reference_hash, reference_version = "", ""
        plan = RoutePlan(plan_id=new_id("plan"), route_type=route_type,
                         tasks=list(ctx.tasks), clarification_question=clarification_question if status == "clarify" else None,
                         answer_constraints={"citations_from_evidence": True},
                         plan_version="harness-1.0", reference_hash=reference_hash,
                         decision_source="model")
        previous = previous_turn(state.context)
        continuation = bool(resolved and resolved.strip() != state.question.strip())
        is_follow_up = bool(previous and continuation)
        pending = bool((state.context or {}).get("pending_clarification"))
        relation = "follow_up" if is_follow_up else \
            "clarification_reply" if pending and continuation else "new_request"
        if relation == "clarification_reply":
            state.run.entry_reason = "user_clarification"
        frontdoor = {
            "mode": mode, "intent": intent_name,
            "sub_intents": list(SUB_INTENTS.get(intent_name, [])),
            "confidence": 0.9, "clarification_question": clarification_question if status == "clarify" else None,
            "reason_codes": ["harness"] + ([relation] if relation != "new_request" else []),
            "source": "model", "decision_source": "model",
            "is_follow_up": is_follow_up,
            "rewritten_question": resolved if relation != "new_request" else None,
            "conversation_relation": relation,
            "need_clarify": status == "clarify",
        }
        intent = IntentResult(intent=intent_name, sub_intents=list(SUB_INTENTS.get(intent_name, [])),
                              confidence=0.9, needs_decomposition=route_type == "hybrid",
                              clarification_question=clarification_question if status == "clarify" else None,
                              reason_codes=list(frontdoor["reason_codes"]),
                              skill_version=reference_version, reference_hash=reference_hash,
                              decision_source="model")
        return plan, frontdoor, intent

    def _response(self, ctx: _LoopContext, *, answer: str, resolved: str, evidence: list[dict[str, Any]],
                  clarification: dict[str, Any] | None, compose_backend: str,
                  fallback_reason: str | None) -> dict[str, Any]:
        state, trace, run = ctx.state, ctx.trace, ctx.state.run
        trace.settle()
        plan = state.plan
        tasks = plan.tasks if plan else []
        return {
            "status": run.status, "execution_mode": run.execution_mode, "run_id": run.run_id,
            "trace_id": state.trace_id, "question": state.question, "effective_question": resolved,
            "phase": run.phase, "entry_reason": run.entry_reason, "loop_count": run.loop_count,
            "answer": answer, "evidence": evidence,
            "compose_backend": compose_backend, "compose_fallback_reason": fallback_reason,
            "clarification": clarification,
            "frontdoor": state.frontdoor,
            "intent": state.intent.to_dict() if state.intent else None,
            "plan": plan.to_dict() if plan else None,
            "results": [{"task_id": task.task_id, "capability": task.capability,
                         "task_question": task.task_question, "status": task.status,
                         "retry_count": task.retry_count, "bound_from": task.bound_from,
                         "observation": task.observation.to_dict() if task.observation else None,
                         "error": task.error} for task in tasks],
            "agent_run": {k: v for k, v in vars(run).items()},
            "references": state.references,
            "configuration": {**getattr(self, "snapshot_meta", {}), "execution_mode": run.execution_mode,
                              "engine": "harness"},
            "cancel_reason": run.cancel_reason,
            "trace": trace.to_list(),
            "observability": {"backend_spans": trace_health(state.trace_id),
                              "frontend": "not_collected_or_merged"},
        }

    # ================================================================== helpers
    @staticmethod
    def _phase(state: AgentState, trace: Trace, phase: str) -> None:
        state.run.phase = phase
        trace.phase = phase

    @staticmethod
    def _tool_message(call: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        return {"role": "tool", "tool_call_id": call.get("id") or new_id("call"),
                "content": json.dumps(payload, ensure_ascii=False, default=str)}

"""Data model of the single Agent.

Only the AgentLoop mutates AgentState. Skills and capabilities receive inputs
and return values; they never hold or change the state.
"""
from __future__ import annotations

from app.observability.runtime import traced

import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

IntentName = Literal["metrics", "qa_rag", "hybrid", "clarify", "unsupported", "direct"]
TaskStatus = Literal["partial", "pending", "ready", "running", "succeeded", "failed", "cancelled", "skipped"]
ObservationStatus = Literal["success", "partial", "empty", "need_clarify", "failed"]
RunStatus = Literal["running", "succeeded", "partial", "failed", "clarify", "cancelled", "budget_exceeded"]
EntryReason = Literal["new_request", "user_clarification", "observation", "replan"]
AgentPhase = Literal["NEW", "UNDERSTANDING", "PLANNING", "TASK_LIST_READY", "SELECTING", "ACTING", "OBSERVING",
                     "UPDATING", "DECIDING", "WAITING_INPUT", "INTEGRATING", "SUCCEEDED", "PARTIAL", "FAILED",
                     "CANCELLED", "BUDGET_EXCEEDED"]

SQL_CAPABILITY = "sql_query_business_metrics_skill"
RAG_CAPABILITY = "qa_rag_mcp"
# 前置路由没有判定处理模式（模型不可用/超时/输出不合法）时打在 reason_codes 里的原因码：
# 请求按 complex 进入 Planning，由规划决定任务与能力。
FRONTDOOR_FALLBACK = "frontdoor_fallback"


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


@dataclass
class RunRequest:
    question: str
    tenant_id: str = "default"
    session_id: str | None = None
    context: dict[str, Any] = field(default_factory=dict)
    entry_reason: EntryReason = "new_request"
    run_id: str | None = None
    request_id: str | None = None
    trace_id: str | None = None


@dataclass
class AgentRun:
    run_id: str
    request_id: str
    tenant_id: str
    session_id: str | None
    execution_mode: str = "production"
    status: RunStatus = "running"
    phase: AgentPhase = "NEW"
    entry_reason: EntryReason = "new_request"
    loop_count: int = 0
    replan_count: int = 0
    current_step: str = ""
    cancel_reason: str | None = None
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None


@dataclass
class IntentResult:
    intent: IntentName
    sub_intents: list[str]
    confidence: float
    needs_decomposition: bool
    clarification_question: str | None
    reason_codes: list[str]
    skill_version: str = ""
    reference_hash: str = ""
    decision_source: Literal["model", "rule"] = "rule"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Observation:
    status: ObservationStatus
    data: dict[str, Any] = field(default_factory=dict)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    error: dict[str, Any] | None = None      # {code, message, retryable}
    backend: str = ""
    latency_ms: int = 0
    capability: str = ""
    capability_version: str = ""

    @property
    def retryable(self) -> bool:
        return bool(self.error and self.error.get("retryable"))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    @traced('agent.state.Observation.failure', '构建失败观察结果')
    def failure(cls, code: str, message: str, retryable: bool = False, **kw: Any) -> "Observation":
        return cls(status="failed", error={"code": code, "message": message, "retryable": retryable}, **kw)


@dataclass
class Task:
    task_id: str
    task_question: str
    capability: str
    inputs: dict[str, Any]
    expected_output: dict[str, Any]
    depends_on: list[str] = field(default_factory=list)
    status: TaskStatus = "pending"
    observation: Observation | None = None
    error: dict[str, Any] | None = None
    timeout_ms: int = 15000
    max_retries: int = 1
    retry_count: int = 0
    bound_from: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["observation"] = self.observation.to_dict() if self.observation else None
        return data


@dataclass
class RoutePlan:
    plan_id: str
    route_type: Literal["sql_only", "rag_only", "hybrid", "clarify", "direct"]
    tasks: list[Task]
    clarification_question: str | None
    answer_constraints: dict[str, Any]
    plan_version: str = ""
    reference_hash: str = ""
    decision_source: Literal["model", "rule", "direct"] = "rule"     # direct: 前置路由直达，未经规划

    @property
    def dependencies(self) -> list[dict[str, Any]]:
        return [{"task_id": t.task_id, "depends_on": t.depends_on} for t in self.tasks]

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "route_type": self.route_type,
            "candidate_solution": {
                "tasks": [t.to_dict() for t in self.tasks],
                "dependencies": self.dependencies,
                "completion_condition": {"all_tasks_terminal": True},
            },
            "clarification_question": self.clarification_question,
            "answer_constraints": self.answer_constraints,
            "plan_version": self.plan_version,
            "reference_hash": self.reference_hash,
            "decision_source": self.decision_source,
        }


@dataclass
class AgentState:
    model_failure: dict[str, Any] | None = field(default=None, init=False)
    question: str
    context: dict[str, Any]
    run: AgentRun
    trace_id: str
    intent: IntentResult | None = None
    frontdoor: dict[str, Any] | None = None       # 前置路由结果（mode / intent / reason_codes ...）
    plan: RoutePlan | None = None
    observations: list[dict[str, Any]] = field(default_factory=list)
    clarification: dict[str, Any] | None = None   # set when the run waits for user input
    references: dict[str, dict[str, Any]] = field(default_factory=dict)  # skill -> {version, reference_hash, components}
    # 模型在前置路由里判定的追问（is_follow_up + 自包含的 rewritten_question）；
    # Loop 存下来供直达任务、规划与业务指标 Skill 使用。
    follow_up: dict[str, Any] | None = None

    def task(self, task_id: str) -> Task | None:
        return next((t for t in (self.plan.tasks if self.plan else []) if t.task_id == task_id), None)

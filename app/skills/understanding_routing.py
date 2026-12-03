"""Agent front door plus complex-request planning (one skill, two stages).

    UNDERSTANDING   FrontDoorRouter        ->  FrontDoorResult  (Gateway route `intent`,  step "intent")
    PLANNING        SemanticRoutingSkill   ->  RoutePlan        (Gateway route `routing`, step "routing")

The front door decides the handling mode. Single SQL / single RAG requests become
one internal task without calling the planning model; only `complex` requests
(including the ones the front door could not decide) go through Planning. Direct
requests still use the normal Task/RoutePlan representation so the execution
loop, tracing, cancellation, session summaries and composer stay shared.
"""
from __future__ import annotations

from app.observability.runtime import traced

from typing import Any, Callable

from ..agent.frontdoor import FrontDoorResult, FrontDoorRouter
from ..agent.state import RAG_CAPABILITY, SQL_CAPABILITY, IntentResult, RoutePlan
from ..infra.gateway import ModelGateway
from .references import ReferenceSnapshot
from .routing import SemanticRoutingSkill, TaskDefaults

DIRECT_CAPABILITIES = {"simple_sql": SQL_CAPABILITY, "simple_rag": RAG_CAPABILITY}


class UnderstandingRoutingSkill:
    name = "understanding_routing_skill"

    def __init__(self, gateway: ModelGateway | None = None):
        self.frontdoor = FrontDoorRouter(gateway)
        self.routing = SemanticRoutingSkill(gateway)

    # ------------------------------------------------------------------ 识别与直达
    @traced('skills.understanding_routing.UnderstandingRoutingSkill.classify', '理解路由门面')
    def classify(self, question: str, context: dict[str, Any], refs: ReferenceSnapshot,
                 emit: Callable[..., Any]) -> FrontDoorResult:
        """前置路由：模型优先；模型失败时 Loop 走 `frontdoor.fallback`（不按关键词猜直达路线）。"""
        return self.frontdoor.classify(question, context, refs, emit)

    @traced('skills.understanding_routing.UnderstandingRoutingSkill.direct_plan', '直达任务门面')
    def direct_plan(self, question: str, mode: str, refs: ReferenceSnapshot,
                    task_defaults: TaskDefaults) -> RoutePlan:
        """单一 SQL/RAG：生成一个内部任务，不调用规划模型。"""
        return self.routing.direct_plan(question, DIRECT_CAPABILITIES[mode], refs, task_defaults)

    @traced('skills.understanding_routing.UnderstandingRoutingSkill.clarify_plan', '澄清计划门面')
    def clarify_plan(self, clarification: str | None, refs: ReferenceSnapshot) -> RoutePlan:
        return self.routing.clarify_plan(clarification, refs)

    # ------------------------------------------------------------------ 规划
    @traced('skills.understanding_routing.UnderstandingRoutingSkill.plan', '复杂规划门面')
    def plan(self, question: str, intent: IntentResult, context: dict[str, Any], capabilities: list[str],
             refs: ReferenceSnapshot, task_defaults: TaskDefaults, emit: Callable[..., Any]) -> RoutePlan:
        return self.routing.plan(question, intent, context, capabilities, refs, task_defaults, emit)

    @traced('skills.understanding_routing.UnderstandingRoutingSkill.rule_plan', '规划回退门面')
    def rule_plan(self, question: str, intent: IntentResult, rules: dict[str, Any], ref,
                  refs: ReferenceSnapshot, task_defaults: TaskDefaults) -> RoutePlan:
        """规则回退（含 `routing_timeout_s` 超时）。"""
        return self.routing.rule(question, intent, rules, ref, refs, task_defaults)

"""Semantic Routing Skill (Planning): turn a complex request into one candidate solution.

Only requests the Agent Front Door routes as `complex` reach `plan()`, including
the ones it could not decide (reason code `frontdoor_fallback`). Single SQL / RAG
requests use `direct_plan()`: one task, no planning model.

Produces tasks bound to exactly one capability each, with dependencies. It does
not execute anything and does not pick SQL metrics: an SQL task carries only
its business question; the Business Metrics Skill selects metric and slots.

Follow-ups are model-driven and decided before this skill runs: for an elliptical
follow-up the Front Door returns a self-contained `rewritten_question` ("江都区有
多少条隐患" + "那高邮呢" -> "高邮有多少条隐患"), and this skill plans on that
question exactly like on a normal one. Nothing here rewrites conditions or reads
the previous turn; the only shared word lists are the ones used by the rule
fallback below (`follow_up.intent_rules(refs)`).
"""
from __future__ import annotations

from app.observability.runtime import traced

import json
import re
from typing import Any, Callable

from ..agent.state import FRONTDOOR_FALLBACK, RAG_CAPABILITY, SQL_CAPABILITY, IntentResult, RoutePlan, Task, new_id
from ..infra.gateway import ModelGateway
from .base import model_or_rule
from .follow_up import DURATION_QUANTITY_RE, STRONG_METRIC_TERMS, intent_rules as shared_intent_rules
from .references import ReferenceSnapshot

ROUTE = "routing"
QUANTITY_RE = re.compile(r"有?(多少|几)(家|个|次|条|起|套|项|人)?")
LEADING_CONNECTOR_RE = re.compile(r"^(并且|并|而且|另外|同时|以及)")
TaskDefaults = Callable[[str], dict[str, Any]]


class SemanticRoutingSkill:
    name = "semantic_routing_skill"

    def __init__(self, gateway: ModelGateway | None = None):
        self.gateway = gateway

    @traced('skills.routing.SemanticRoutingSkill.plan', '模型语义规划')
    def plan(self, question: str, intent: IntentResult, context: dict[str, Any], capabilities: list[str],
             refs: ReferenceSnapshot, task_defaults: TaskDefaults, emit: Callable[..., Any]) -> RoutePlan:
        ref = refs.stage("routing")
        rules = ref.yaml("routing-rules")
        if intent.intent in ("clarify", "unsupported"):
            return self._plan("clarify", [], intent.clarification_question, ref, "rule")
        undecided = FRONTDOOR_FALLBACK in intent.reason_codes

        def prompt() -> tuple[str, str]:
            caps = {k: v for k, v in rules["capabilities"].items() if k in capabilities}
            system = (
                "你是应急管理问答 Agent 的语义路由模块，只生成候选解任务列表，不执行、不回答。\n"
                f"可用能力：{json.dumps(caps, ensure_ascii=False)}\n"
                f"{ref.docs['references/routing-skill.md']}\n{ref.docs['references/routing-rules.md']}\n"
                "拆任务时逐项保留用户的对象、地区、时间和过滤条件，不得新增条件。"
                "‘今年’‘去年’等相对时间必须原样保留，交给查询能力按业务基准日解析，禁止猜测或改写为具体年份。"
                "纯数据多目标使用多个SQL任务，每个任务只问一个指标；总数和子集数量分别建任务。\n"
                "只输出 JSON：{\"tasks\": [{\"id\": \"T1\", \"task_question\": \"...\", \"capability\": \"...\", "
                "\"depends_on\": [\"T1\"]}], \"clarification_question\": null}。"
            )
            replan = context.get("replan")
            if undecided:
                # 前置路由没给出处理模式：不把占位意图交给模型，由规划直接按问题决定任务。
                head = ("前置路由未能判定处理模式。请按问题本身决定任务：单一目标只生成一个任务；"
                        "信息不足或超出范围时不生成任务，给出 clarification_question。\n")
            else:
                head = f"意图：{json.dumps(intent.to_dict(), ensure_ascii=False)}\n"
            user = (f"问题：{question}\n{head}"
                    + (f"重新规划原因与已完成任务：{json.dumps(replan, ensure_ascii=False)[:1500]}\n" if replan else ""))
            return system, user

        def validate(raw: dict[str, Any]) -> RoutePlan:
            items = raw.get("tasks") or []
            if not items:
                if raw.get("clarification_question"):
                    return self._plan("clarify", [], raw["clarification_question"], ref, "model")
                raise ValueError("no tasks and no clarification")
            if len(items) > rules["max_tasks"]:
                raise ValueError(f"too many tasks: {len(items)}")
            seen: dict[str, str] = {}
            specs = []
            for item in items:
                cap = item["capability"]
                if cap not in capabilities:
                    raise ValueError(f"unknown capability {cap!r}")
                task_id = str(item["id"]).strip()
                if not task_id:
                    raise ValueError("empty task id")
                if task_id in seen:
                    raise ValueError(f"duplicate task id {task_id!r}")
                tq = str(item["task_question"]).strip()
                if not tq:
                    raise ValueError("empty task_question")
                deps = [seen[d] for d in item.get("depends_on") or [] if d in seen]
                if len(deps) != len(item.get("depends_on") or []):
                    raise ValueError("depends_on must reference earlier tasks")
                seen[task_id] = task_id
                specs.append((task_id, tq, cap, deps))
            return self._from_specs(specs, ref, "model", task_defaults)

        plan, _ = model_or_rule(gateway=self.gateway, route=ROUTE, skill=self.name, emit=emit, prompt=prompt,
                                validate=validate, rule=lambda: self.rule(question, intent, rules, ref, refs, task_defaults))
        return plan

    @traced('skills.routing.SemanticRoutingSkill.direct_plan', '创建直达任务')
    def direct_plan(self, question: str, capability: str, refs: ReferenceSnapshot,
                    task_defaults: TaskDefaults) -> RoutePlan:
        """Build a one-capability plan without invoking the planning model.

        Direct requests still use the normal Task/RoutePlan representation so the
        loop, cancellation, trace, session summaries and composer remain shared.
        `question` is the model-rewritten self-contained question for a follow-up.
        """
        ref = refs.stage("routing")
        return self._from_specs([("T1", question, capability, [])], ref, "direct", task_defaults)

    @traced('skills.routing.SemanticRoutingSkill.clarify_plan', '创建澄清计划')
    def clarify_plan(self, clarification: str | None, refs: ReferenceSnapshot) -> RoutePlan:
        return self._plan("clarify", [], clarification, refs.stage("routing"), "rule")

    # ------------------------------------------------------------------ rules
    @traced('skills.routing.SemanticRoutingSkill.rule', '规则语义规划')
    def rule(self, question: str, intent: IntentResult, rules: dict[str, Any], ref, refs: ReferenceSnapshot,
             task_defaults: TaskDefaults) -> RoutePlan:
        if intent.intent == "metrics":
            return self._from_specs([("T1", question, SQL_CAPABILITY, [])], ref, "rule", task_defaults)
        if intent.intent == "qa_rag":
            return self._from_specs([("T1", question, RAG_CAPABILITY, [])], ref, "rule", task_defaults)

        # 到这里的是复杂请求，或前置路由没有判定的请求（模型不可用/超时/输出不合法）。
        # 后者不预设“既要数据又要法规”：按子句拆出几类目标就生成几类任务。
        undecided = FRONTDOOR_FALLBACK in intent.reason_codes
        intent_rules = shared_intent_rules(refs)
        if undecided and not any(term in question for group in ("domain_terms", "metric_terms", "regulation_terms")
                                 for term in intent_rules[group]):
            plan = self._plan("clarify", [], intent_rules["clarification"]["unsupported"], ref, "rule")
            plan.answer_constraints["unsupported"] = True
            return plan
        clauses = self._split(question, rules["split_markers"]) or [question]
        typed: list[list[str]] = []   # [[kind, text]]
        for clause in clauses:
            is_reg = any(t in clause for t in intent_rules["regulation_terms"])
            is_metric = any(t in clause for t in intent_rules["metric_terms"])
            if is_reg and DURATION_QUANTITY_RE.search(clause) and not any(t in clause for t in STRONG_METRIC_TERMS):
                is_metric = False
            kind = "rag" if is_reg and not is_metric else "sql" if is_metric else (typed[-1][0] if typed else "sql")
            if typed and typed[-1][0] == kind:
                typed[-1][1] += "，" + clause
            else:
                typed.append([kind, clause])
        if undecided and len(typed) == 1:
            typed = [[typed[0][0], question]]                 # 单一目标：保留原问题，不改写成子句
        elif not undecided and (not any(k == "sql" for k, _ in typed) or not any(k == "rag" for k, _ in typed)):
            # Could not separate the two goals: run both capabilities on the full question.
            typed = [["sql", question], ["rag", question]]

        specs, last_sql = [], None
        topic = typed[0][1] if typed[0][0] == "sql" else ""
        for i, (kind, text) in enumerate(typed[: rules["max_tasks"]], start=1):
            tid = f"T{i}"
            if kind == "sql":
                specs.append((tid, text, SQL_CAPABILITY, []))
                last_sql = tid
                topic = QUANTITY_RE.sub("", text)
                for term in sorted(intent_rules["metric_terms"], key=len, reverse=True):
                    topic = topic.replace(term, "")
                topic = topic.strip(" ，,？?")
                continue
            depends = [last_sql] if last_sql and any(m in text for m in rules["dependency_markers"]) else []
            # A bare regulation clause ("相关监管规定是什么") needs the subject of the data clause to be
            # searchable. That subject goes into the *retrieval query* only; the task question stays
            # the regulation clause, because evidence sufficiency must be judged against the
            # regulation question — a business clause is not something the corpus is expected to cover.
            if depends or len(text) >= 14 or not topic:
                specs.append((tid, text, RAG_CAPABILITY, depends, None))
            else:
                specs.append((tid, text, RAG_CAPABILITY, depends, f"{topic}，{text}"))
        return self._from_specs(specs, ref, "rule", task_defaults)

    @staticmethod
    def _split(question: str, markers: list[str]) -> list[str]:
        pattern = "|".join(re.escape(m) for m in sorted(markers, key=len, reverse=True))
        parts = [LEADING_CONNECTOR_RE.sub("", p.strip(" ，,")) for p in re.split(pattern, question)]
        return [p for p in parts if len(p) >= 2]

    # ------------------------------------------------------------------ build
    @traced('skills.routing.SemanticRoutingSkill._from_specs', '生成任务依赖图')
    def _from_specs(self, specs: list[tuple], ref, source: str,
                    task_defaults: TaskDefaults) -> RoutePlan:
        ids = {local: new_id("task") for local, *_ in specs}
        tasks = []
        for spec in specs:
            local, question, cap, deps = spec[:4]
            retrieval_query = spec[4] if len(spec) > 4 else None
            defaults = task_defaults(cap)
            inputs: dict[str, Any] = {"question": question}
            if cap == RAG_CAPABILITY:
                inputs["top_k"] = int(defaults.get("top_k", 5))
                if retrieval_query:
                    inputs["retrieval_query"] = retrieval_query
            tasks.append(Task(
                task_id=ids[local], task_question=question, capability=cap, inputs=inputs,
                expected_output={"type": "metric_result" if cap == SQL_CAPABILITY else "evidence_answer"},
                depends_on=[ids[d] for d in deps], status="pending" if deps else "ready",
                timeout_ms=int(defaults["timeout_ms"]), max_retries=int(defaults["max_retries"]),
            ))
        caps = {t.capability for t in tasks}
        route_type = "hybrid" if len(caps) > 1 else ("sql_only" if caps == {SQL_CAPABILITY} else "rag_only")
        return self._plan(route_type, tasks, None, ref, source)

    @staticmethod
    def _plan(route_type, tasks, clarification, ref, source) -> RoutePlan:
        return RoutePlan(new_id("plan"), route_type, tasks, clarification,
                         {"preserve_evidence": True, "separate_sections": route_type == "hybrid"},
                         plan_version=ref.version, reference_hash=ref.hash, decision_source=source)

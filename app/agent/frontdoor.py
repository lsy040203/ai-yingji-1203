"""Agent Front Door: decide how a request is handled, nothing else.

    simple_sql   one business-data question  -> one SQL task, Planning bypassed
    simple_rag   one regulation question     -> one RAG task, Planning bypassed
    complex      several goals / SQL+RAG / dependent steps -> Planning Skill
    clarify      not enough information      -> clarification, no task
    unsupported  outside the system's scope  -> clarification, no task

The mode and conversation relation come from one model call (Gateway route
`intent`). The prompt carries both pending clarification and the previous-turn summary, and
for a follow-up the model returns a `rewritten_question`: a self-contained
question that already includes every inherited condition ("江都区有多少条隐患"
+ "那高邮呢" -> "高邮有多少条隐患"). That rewritten question is what Planning and
the Business Metrics Skill receive, so inherited conditions never need a rule
engine or a keyword classifier.

Production model failure stops understanding with an explicit error. The deterministic
complex-request handoff is available only in the trusted rule test mode.
"""
from __future__ import annotations

from app.observability.runtime import traced

import json
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from ..skills.base import model_or_rule
from ..skills.follow_up import SUB_INTENTS, hits, previous_turn
from .state import FRONTDOOR_FALLBACK, IntentResult

ROUTE = "intent"
SQL_INTENT, RAG_INTENT, HYBRID_INTENT = "metrics", "qa_rag", "hybrid"
MODES = ("simple_sql", "simple_rag", "complex", "clarify", "unsupported")
DIRECT_MODES = {"simple_sql": SQL_INTENT, "simple_rag": RAG_INTENT}
# 只带 intent 字段的意图输出到处理模式的映射：兼容旧提示词。
LEGACY_MODES = {SQL_INTENT: "simple_sql", RAG_INTENT: "simple_rag", HYBRID_INTENT: "complex",
                "clarify": "clarify", "unsupported": "unsupported"}
DEFAULT_CLARIFICATION = {
    "empty": "请输入要查询的业务数据或法规问题。",
    "ambiguous": "请说明要查询的对象（例如企业名称、作业类型、隐患等级）和时间范围，或者具体想了解哪项法规要求。",
    "unsupported": "当前仅支持扬州市危化品安全监管的业务数据查询和法规问答，请换一种问法。",
}
# 模型改写超长或缺失时拒绝该模型输出，不能把未补全的用户片段送进规划与取数。
MAX_REWRITE_CHARS = 200
CONVERSATION_RELATIONS = ("new_request", "follow_up", "clarification_reply")


@dataclass
class FrontDoorResult:
    mode: str
    intent: str | None = None
    sub_intents: list[str] = field(default_factory=list)
    confidence: float = 0.0
    clarification_question: str | None = None
    reason_codes: list[str] = field(default_factory=list)
    source: str = "rule"
    # 模型判定的省略式追问：改写后的问题已经包含继承来的全部条件。
    is_follow_up: bool = False
    rewritten_question: str | None = None
    conversation_relation: str = "new_request"

    @property
    def undecided(self) -> bool:
        """前置路由没有判定（兜底升级为 complex），由 Planning 决定任务与能力。"""
        return FRONTDOOR_FALLBACK in self.reason_codes

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["decision_source"] = data.pop("source")
        data["need_clarify"] = self.mode == "clarify"
        return data


class FrontDoorRouter:
    name = "agent_frontdoor"

    def __init__(self, gateway: Any = None):
        self.gateway = gateway

    @traced('agent.frontdoor.FrontDoorRouter.classify', '根据上下文判断澄清、会话关系与请求路线')
    def classify(self, question: str, context: dict[str, Any], refs: Any,
                 emit: Callable[..., Any]) -> FrontDoorResult:
        q = (question or "").strip()
        texts = self._clarifications(refs)
        if not q:
            return FrontDoorResult("clarify", None, [], 0.0, texts["empty"], ["empty_question"])
        previous = previous_turn(context)
        pending = (context or {}).get("pending_clarification") or {}

        def prompt() -> tuple[str, str]:
            follow_block = ""
            if previous:
                follow_block = (
                    "上一轮摘要见下面的“上一轮摘要”。判断当前问题是不是**省略式追问**：\n"
                    "A. 判 true：句子短、缺主语或缺业务对象，**去掉上一轮就不成问题**。"
                    "如“那高邮呢”“去年呢”“那特级呢”“那承包商呢”。"
                    "**只有分组/维度指令也算追问**（如“按类型分一下”“按区县统计”“按等级拆分”）："
                    "沿用上一轮业务对象，判 true，mode 沿用上一轮（单一指标查询 -> simple_sql）；"
                    "rewritten_question 写成“上一轮问题 + 分组指令”（如“全市有多少条隐患，按类型分一下”），"
                    "**不要拆成多个任务或判成 complex**。\n"
                    "B. 判 false（拿不准时一律 false）：句子自带完整业务对象或动作，即使出现“这些/上述/去年/高邮”也算新问题。"
                    "例：“去年有多少条隐患？”（对象从动火换成隐患）、“高邮市今年有多少条隐患？”（条件完整）、"
                    "“去年动火作业多少次？”（上一轮问的是隐患，业务域变了）。\n"
                    "B2. **引用上一轮结果的法规问句也不是追问**：如“这些隐患按规定应当如何处置？”“上述企业有什么要求？”——"
                    "它们本身就是一个完整的法规问题（含“规定/应当/如何处置/有什么要求”），"
                    "一律 is_follow_up=false、mode=simple_rag，不要判 follow_up，也不要为它生成数据任务。"
                    "不要因为句子以“这些/上述”开头就判 follow_up。\n"
                    "C. 追问若引入指标目录里没有的业务对象（如“重大危险源”），判 false 并按 clarify 处理；"
                    "例：“江都区有多少条隐患”+“那重大危险源呢” -> is_follow_up=false，mode=clarify。\n"
                    "D. 判 true 时：mode 沿用上一轮处理模式（单一数据/法规问题 -> simple_sql/simple_rag，多任务 -> complex）；"
                    "rewritten_question 必须是一句**自包含的完整问题**，**保留上一轮所有未被本轮覆盖的条件**"
                    "（业务对象/指标、区县、时间、作业类型、作业级别、处置状态、企业、维度），再叠加本轮的新条件，"
                    "不得漏掉任何条件。例：“江都区有多少条隐患”+“那高邮呢”->“高邮有多少条隐患”；"
                    "“今年动火作业多少次”+“那去年呢”->“去年动火作业多少次”；"
                    "“今年特级动火作业有多少次”+“那承包商呢”->“今年特级动火作业里承包商做的一共有多少次”。"
                    "上一轮是“数据 + 法规”组合问题时，追问只换条件也必须判 complex 并保留两部分："
                    "上一轮“高邮市有多少条隐患？这些隐患按规定应当如何处置？”+“那今年呢” -> "
                    "mode=complex，rewritten=“今年高邮市有多少条隐患？这些隐患按规定应当如何处置？”。\n"
                    "E. 未判为普通追问时，再按下面的会话关系规则判断是否为澄清补充；新问题 rewritten_question 填 null。\n"
                )
            system = (
                "你是应急管理问答 Agent 的前置理解模块。先结合本次原始输入、上一轮摘要、待澄清上下文，"
                "在同一次判断中确定会话关系、是否需要澄清及处理模式；不调用工具、不拆任务、不回答业务问题。\n"
                f"{self._catalog(refs)}\n"
                "执行约束：一次SQL能力只支持一个指标和一套过滤条件。企业数与隐患数、总数与子集数量等"
                "多个独立结果必须选complex，纯数据intent=metrics；不能因为可以想象一条SQL同时查询就选simple_sql。"
                "单个指标增加过滤条件或按维度分组才是simple_sql。\n"
                f"{follow_block}"
                "会话关系 conversation_relation 与是否澄清是两个独立判断，按以下优先级判断关系：\n"
                "1. 优先识别 new_request：用户明确说换个问题、不查了、算了，或者开始另一查询目标，都属于新问题，"
                "即使新问题也缺少信息而需要澄清，关系仍是 new_request，不能沿用旧问题。"
                "例：原来问哪家企业，输入“换个问题，那个作业有多少报警” -> new_request/clarify；"
                "输入“全市报警数量” -> new_request/simple_sql。\n"
                "2. clarification_reply：有待澄清上下文，本次仍在补充同一查询目标，才合并原问题和本次补充。"
                "补充任何条件（包括只给时间或区县）都要保留，即使还没回答正在追问的企业名。"
                "当存在待澄清上下文，用户仅说‘今年的’‘去年的’‘江都区的’这类条件片段，且未明确换话题，"
                "必须判为 clarification_reply，不能因仍缺少企业名就判为 new_request。"
                "例如先问‘那家企业的隐患数量’，追问企业名称，用户只回答‘今年的’："
                "关系是 clarification_reply，mode=clarify，改写为‘那家企业今年的隐患数量’，继续只追问企业名称。"
                "asked 只是系统曾提出的澄清问句，不是用户的查询条件，不能复制到 rewritten_question。\n"
                "3. follow_up：本次是基于上一轮已完成问题的省略式追问，按上述追问规则处理；只有存在上一轮摘要才能选择。\n"
                "对于 clarification_reply 和 follow_up，rewritten_question 必须给出合并了已知条件的问题（不超过200字）；"
                "保留原问题以及本次补充的每个已知条件（时间、地区、对象等），不写系统反问、解释或确认请求。"
                "没有的信息保留为待明确，不要编造。new_request 的 rewritten_question=null。"
                "例：原问题“那家企业有多少隐患”，输入“2025年的” -> clarification_reply/clarify，"
                "rewritten_question=“那家企业2025年有多少隐患”，clarification_question=“请提供企业名称或编号”。"
                "随后输入“企业007” -> clarification_reply/simple_sql，rewritten_question=“企业007在2025年有多少隐患”。"
                "企业名称、简称、编号（包括脱敏名称“企业+数字”）都是有效查询线索，前置阶段无需确认它是否真实存在或唯一，"
                "应交给数据查询能力做实体匹配，查库后存在重名才进一步澄清。\n"
                "is_follow_up 仅在 conversation_relation=follow_up 时为 true，澄清补充为 false。\n"
                "need_clarify 仅在 mode=clarify 时为 true：缺失信息确实导致无法执行才澄清；"
                "未解析的指代（如那个企业、那个作业）且上下文没有指向具体对象时，必须在前置阶段澄清，"
                "不能当成全市汇总或默认对象。"
                "缺少可使用默认值的时间、区域不必澄清。澄清时直接给出具体的 clarification_question。"
                "信息充足时按合并后的问题选 simple_sql/simple_rag/complex；能力范围外用 unsupported。\n"
                "只输出 JSON：{\"mode\": \"simple_sql|simple_rag|complex|clarify|unsupported\", "
                "\"intent\": \"metrics|qa_rag|hybrid|null\", \"sub_intents\": [], \"confidence\": 0-1, "
                "\"conversation_relation\": \"new_request|follow_up|clarification_reply\", \"need_clarify\": bool, "
                "\"is_follow_up\": bool, \"rewritten_question\": string|null, "
                "\"clarification_question\": string|null, \"reason_codes\": [简短英文原因码]}。"
                "mode 为 clarify 或 unsupported 时必须给出 clarification_question。"
            )
            allowed = ["new_request"]
            if previous:
                allowed.append("follow_up")
            if pending:
                allowed.append("clarification_reply")
            user = (
                f"本轮允许的 conversation_relation：{json.dumps(allowed)}。只能从这个列表中选择。\n"
                "注意：需要向用户澄清(mode=clarify)不等于用户正在回答旧澄清(clarification_reply)。"
                "首次问题即使需要澄清，关系仍是new_request。系统提示中的例子不是本会话的真实历史。\n"
                f"上一轮摘要：{json.dumps(self._previous_summary(previous) if previous else None, ensure_ascii=False)}\n"
                f"待澄清上下文：{json.dumps(pending or None, ensure_ascii=False)}\n"
            )
            # 认证元数据不进模型 prompt：数据范围/租户/调用方与“这句话怎么改写”无关，
            # 给模型看反而可能被写进改写后的问题（实测把“那江都区呢”改成了“高邮市…”）。
            rest = {k: v for k, v in (context or {}).items()
                    if k not in ("previous_turn", "pending_clarification", "clarification", "follow_up",
                                 "data_scope", "tenant_scope", "caller", "interrupted_run_id")
                    and not k.startswith("_")}
            if rest:
                user += f"会话上下文：{json.dumps(rest, ensure_ascii=False)[:800]}\n"
            user += f"本次用户原始输入（唯一新增信息）：\n问题：{q}\n"
            return system, user

        def validate(raw: dict[str, Any]) -> FrontDoorResult:
            return self._validate(raw, texts, bool(previous), bool(pending))

        result, source = model_or_rule(gateway=self.gateway, route=ROUTE, skill=self.name, emit=emit,
                                       prompt=prompt, validate=validate,
                                       rule=lambda: self.fallback(q, context, refs))
        result.source = source
        return result

    @traced('agent.frontdoor.FrontDoorRouter.fallback', '前置路由规则回退')
    def fallback(self, question: str, context: dict[str, Any] | None, refs: Any) -> FrontDoorResult:
        """模型不可用、输出不合法或步超时时的安全兜底：不按关键词猜直达路线。

        只保留不需要模型也确定安全的判断：空问题、指代不明的实体（先澄清是哪一家）；
        其余一律升级为 complex 交给 Planning，不继承上一轮的任何条件。
        """
        q = (question or "").strip()
        texts = self._clarifications(refs)
        if not q:
            return FrontDoorResult("clarify", None, [], 0.0, texts["empty"], ["empty_question"])
        # 规则测试也不因存在待澄清记录就推断本次是补充回答。
        if hits(q, self._rules(refs).get("ambiguous_entity_terms") or []):
            return FrontDoorResult("clarify", None, [], 0.4, texts["ambiguous"], ["ambiguous_entity_reference"])
        return FrontDoorResult("complex", None, [], 0.0, None, [FRONTDOOR_FALLBACK])

    @staticmethod
    def resolve(result: FrontDoorResult, route_type: str, *, unsupported: bool = False) -> FrontDoorResult:
        """兜底升级的请求在 Planning 之后按实际任务补上意图，会话追问与统计口径都按它算。"""
        intent = {"sql_only": SQL_INTENT, "rag_only": RAG_INTENT, "hybrid": HYBRID_INTENT}.get(route_type)
        result.intent = intent or ("unsupported" if unsupported else "clarify")
        result.sub_intents = list(SUB_INTENTS.get(intent or "", []))
        return result

    @staticmethod
    def to_intent_result(result: FrontDoorResult, refs: Any) -> IntentResult:
        ref = refs.stage("intent")
        intent = result.intent or ("unsupported" if result.mode == "unsupported" else
                                   "clarify" if result.mode == "clarify" else HYBRID_INTENT)
        return IntentResult(intent, list(result.sub_intents), result.confidence,
                            result.mode == "complex", result.clarification_question,
                            list(result.reason_codes), skill_version=ref.version, reference_hash=ref.hash,
                            decision_source="model" if result.source == "model" else "rule")

    # ------------------------------------------------------------------ helpers
    def _validate(self, raw: dict[str, Any], texts: dict[str, str], has_previous: bool,
                  has_pending: bool = False) -> FrontDoorResult:
        mode = str(raw.get("mode") or "") or LEGACY_MODES.get(str(raw.get("intent") or ""), "")
        if mode not in MODES:
            raise ValueError(f"mode {mode!r} not in {MODES}")
        # unsupported 已明确不能执行；它与澄清共用说明字段，部分模型会把该说明
        # 也标为 need_clarify。统一按 mode 导出 false，不因此把范围说明变成系统故障。
        # 可执行模式仍严格检查矛盾标记，避免在模型要求澄清时误执行。
        if type(raw.get("need_clarify")) is not bool or (mode != "unsupported" and raw["need_clarify"] != (mode == "clarify")):
            raise ValueError("need_clarify must agree with mode")
        intent = raw.get("intent")
        subs = [str(s) for s in raw.get("sub_intents") or [] if s in (SQL_INTENT, RAG_INTENT)]
        if mode in DIRECT_MODES:
            intent = DIRECT_MODES[mode]
            subs = [intent]
        elif mode == "complex":
            intent = intent if intent in SUB_INTENTS else HYBRID_INTENT
            subs = list(SUB_INTENTS[HYBRID_INTENT]) if intent == HYBRID_INTENT else (subs or [intent])
        else:
            intent, subs = mode, []
        clarification = raw.get("clarification_question") or None
        if mode in ("clarify", "unsupported"):
            clarification = clarification or texts["ambiguous" if mode == "clarify" else "unsupported"]
        else:
            clarification = None
        try:
            confidence = min(1.0, max(0.0, float(raw.get("confidence", 0.8))))
        except (TypeError, ValueError):
            confidence = 0.8
        reasons = [str(c) for c in raw.get("reason_codes") or ["model"]]

        # 这里只校验模型输出与可用上下文的结构一致性，不做语义或关键词判定。
        relation = raw.get("conversation_relation")
        if relation not in CONVERSATION_RELATIONS:
            raise ValueError("invalid conversation_relation")
        if relation == "follow_up" and not has_previous:
            raise ValueError("follow_up requires previous_turn")
        if relation == "clarification_reply" and not has_pending:
            raise ValueError("clarification_reply requires pending_clarification")
        is_follow_up = relation == "follow_up"
        rewritten = None
        if relation != "new_request":
            value = raw.get("rewritten_question")
            rewritten = value.strip() if isinstance(value, str) else ""
            if not rewritten or len(rewritten) > MAX_REWRITE_CHARS:
                raise ValueError("context continuation requires a valid rewritten_question")
            if relation not in reasons:
                reasons.append(relation)
        return FrontDoorResult(mode, intent, subs, confidence, clarification, reasons, "model",
                               is_follow_up=is_follow_up, rewritten_question=rewritten,
                               conversation_relation=relation)

    @staticmethod
    def _previous_summary(previous: dict[str, Any]) -> dict[str, Any]:
        """给模型的上一轮摘要：只带可继承的东西（问题、意图、任务与条件的中文值）。"""
        tasks = []
        for t in (previous.get("tasks") or [])[:4]:
            conditions = t.get("display") or t.get("filters") or {}
            tasks.append({"capability": t.get("capability"), "question": t.get("task_question"),
                          "metric": t.get("metric_name"), "conditions": conditions})
        return {"question": previous.get("question"), "intent": previous.get("intent"), "tasks": tasks}

    @staticmethod
    def _rules(refs: Any) -> dict[str, Any]:
        return refs.stage("intent").yaml("intent-rules") if refs is not None else {}

    def _clarifications(self, refs: Any) -> dict[str, str]:
        return {**DEFAULT_CLARIFICATION, **(self._rules(refs).get("clarification") or {})}

    @staticmethod
    def _catalog(refs: Any) -> str:
        return refs.stage("intent").docs.get("references/intent-catalog.md", "") if refs is not None else ""

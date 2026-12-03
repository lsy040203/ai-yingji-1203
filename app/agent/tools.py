"""The five tool contracts exposed to the single Agent loop.

The tools are adapters, not a new Skills layer: `query_metrics` calls the
existing Business Metrics Skill, `regulation.search` / `regulation.ask` call the
existing regulation service, and `catalog_search` reads the same pinned skill
references. `finish` is an optional structured loop exit handled by the Harness,
not executed here. Plain assistant text also ends the loop directly.
"""
from __future__ import annotations

from app.observability.runtime import traced

import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from ..capabilities.base import CapabilityRegistry, RunContext
from ..rag.bm25 import tokenize
from ..skills.metrics.catalog import Metric, MetricCatalog
from ..skills.metrics.timeparse import parse_time_range
from .state import RAG_CAPABILITY, SQL_CAPABILITY, Observation

CATALOG_SEARCH = "catalog_search"
QUERY_METRICS = "query_metrics"
REGULATION_SEARCH = "regulation.search"
REGULATION_ASK = "regulation.ask"
FINISH = "finish"


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]

    def openai(self) -> dict[str, Any]:
        return {"type": "function",
                "function": {"name": self.name, "description": self.description,
                             "parameters": self.parameters}}


_TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        CATALOG_SEARCH,
        "检索业务指标目录与法规文档目录。不确定该查哪个指标、指标支持哪些过滤条件或码值时先调用。"
        "返回指标 name/title/定义/可用过滤槽位与码值，以及法规模块可选的文档标题。",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "要查找的业务词，如“隐患 未整改”“动火作业 次数”"},
                "kind": {"type": "string", "enum": ["all", "metric", "regulation"],
                         "description": "查找范围，默认 all"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        QUERY_METRICS,
        "查询一项业务指标。一次只查一个指标、一套过滤条件；多个独立指标必须分多次调用。"
        "返回口径、过滤条件、数据截至日期与结果行；空结果是有效结果（0）。",
        {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "要查询的完整业务问题，包含地区、时间、对象等条件"},
                "metric_hint": {"type": ["string", "null"],
                                "description": "catalog_search 返回的指标 name 或 title；不确定时留空"},
                "filters": {"type": "object",
                            "description": "槽位过滤条件，键必须是该指标支持的槽位（如 county/work_type/trouble_type）"},
                "dimensions": {"type": "array", "items": {"type": "string"},
                               "description": "可选：按一个维度分组，值取自指标 dimensions"},
                "time_range": {"type": ["object", "null"],
                               "properties": {"start": {"type": "string"}, "end": {"type": "string"}},
                               "required": ["start", "end"], "additionalProperties": False,
                               "description": "可选：只填用户明确写出的年份/日期，YYYY-MM-DD，end 不含；"
                                              "“今年/去年/上个月/近30天”等相对时间留空，由服务端按业务基准日解析"},
                "limit": {"type": ["integer", "null"], "minimum": 1,
                          "description": "可选：返回行数上限"},
            },
            "required": ["question"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        REGULATION_SEARCH,
        "只检索法规证据，不生成答案。返回条款标题、文号、条文与引用编号 [n]。"
        "需要自己组织法规结论、或先确认库里是否有相关条款时使用。",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索问题或关键词"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 10,
                          "description": "返回条款数，默认 5"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        REGULATION_ASK,
        "依据法规证据生成带 [n] 引用的回答。证据不足时返回拒答，不编造条款。"
        "需要直接给出法规结论时使用。",
        {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "要回答的法规问题"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 10,
                          "description": "检索条款数，默认 5"},
                "context": {"type": "string", "description": "可选的业务背景（例如已查到的数据口径）"},
            },
            "required": ["question"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        FINISH,
        "提交结构化的最终答复并结束本次运行；普通答案也可直接输出正文。需要返回 clarify/unsupported、部分完成状态或追问的完整问题时使用。"
        "answer 只能写工具结果与用户问题支持的事实；法规结论用 [n] 标注工具返回的证据编号。",
        {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["success", "partial", "clarify", "unsupported"],
                           "description": "success 完整回答；partial 部分完成；clarify 需要用户补充；unsupported 超出范围"},
                "answer": {"type": ["string", "null"], "minLength": 1,
                           "description": "最终答案；clarify 可省略，unsupported 必须说明支持范围"},
                "citations": {"type": "array", "items": {"type": "integer", "minimum": 1},
                              "description": "可选：答案使用的证据编号，必须来自本轮工具返回的 evidence"},
                "resolved_question": {"type": ["string", "null"],
                                      "description": "追问或澄清补充时，合并全部条件后的完整问题；新问题可留空"},
                "clarification_question": {"type": ["string", "null"],
                                           "description": "status=clarify 时向用户提出的具体问题"},
            },
            "required": ["status"],
            "additionalProperties": False,
        },
    ),
)

TOOL_SPECS = _TOOL_SPECS
TOOLS_BY_NAME = {spec.name: spec for spec in TOOL_SPECS}
EXECUTABLE_TOOLS = {spec.name for spec in TOOL_SPECS if spec.name != FINISH}


def openai_tools() -> list[dict[str, Any]]:
    return [spec.openai() for spec in TOOL_SPECS]


class ToolExecutor:
    """Dispatch tool calls to the existing skills/services; never holds run state."""

    def __init__(self, registry: CapabilityRegistry, *, regulations_dir: Path | None = None):
        self.registry = registry
        self.regulations_dir = regulations_dir
        self._documents: list[dict[str, Any]] | None = None

    @traced('agent.tools.ToolExecutor.execute', '执行 Agent 工具')
    def execute(self, name: str, args: dict[str, Any], ctx: RunContext) -> Observation:
        if name == CATALOG_SEARCH:
            return self.catalog_search(args, ctx)
        if name == QUERY_METRICS:
            return self.query_metrics(args, ctx)
        if name == REGULATION_SEARCH:
            return self.regulation_search(args, ctx)
        if name == REGULATION_ASK:
            return self.regulation_ask(args, ctx)
        return Observation.failure("UNKNOWN_TOOL", f"unknown tool {name!r}")

    # ------------------------------------------------------------------ catalog
    def _catalog(self, ctx: RunContext) -> MetricCatalog | None:
        refs = ctx.references
        if refs is None:
            return None
        try:
            ref = refs["metrics"]
            return MetricCatalog(ref.yaml("metrics"), ref.yaml("codes"))
        except Exception:
            return None

    def _regulation_documents(self) -> list[dict[str, Any]]:
        if self._documents is not None:
            return self._documents
        documents: list[dict[str, Any]] = []
        if self.regulations_dir:
            path = Path(self.regulations_dir) / "catalog.yaml"
            try:
                catalog = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                documents = [d for d in catalog.get("documents") or []
                             if isinstance(d, dict) and str(d.get("status") or "现行") == "现行"]
            except (OSError, yaml.YAMLError):
                documents = []
        self._documents = documents
        return documents

    @traced('agent.tools.ToolExecutor.catalog_search', '检索指标与法规目录')
    def catalog_search(self, args: dict[str, Any], ctx: RunContext) -> Observation:
        catalog = self._catalog(ctx)
        query = str(args.get("query") or "").strip()
        kind = str(args.get("kind") or "all")
        terms = {t for t in tokenize(query) if len(t) >= 2} if query else set()
        if len(query) >= 2:
            terms.add(query)
        metrics: list[dict[str, Any]] = []
        slots: dict[str, Any] = {}
        if catalog is not None and kind in ("all", "metric"):
            scored = []
            for metric in catalog.metrics.values():
                brief = metric.brief(catalog.slots)
                text = " ".join([metric.name, metric.title, metric.domain, metric.definition,
                                 " ".join(metric.examples), " ".join(brief["filters"].values())])
                score = sum(1 for term in terms if term in text)
                scored.append((score, metric))
            scored.sort(key=lambda item: (-item[0], item[1].title))
            chosen = [metric for score, metric in scored if score > 0][:8] if terms else \
                [metric for _, metric in scored[:30]]
            metrics = [metric.brief(catalog.slots) for metric in chosen]
            slot_source = catalog.describe_for_model()["slots"]
            wanted = {slot for metric in chosen for slot in metric.filters}
            if any(metric.time_column for metric in chosen):
                wanted.add("time_range")
            slots = {slot: value for slot, value in slot_source.items() if slot in wanted}
        documents: list[dict[str, Any]] = []
        if kind in ("all", "regulation"):
            scored_docs = []
            for doc in self._regulation_documents():
                text = " ".join(str(doc.get(k) or "") for k in ("title", "doc_no", "issuer", "level", "year"))
                score = sum(1 for term in terms if term in text)
                scored_docs.append((score, doc))
            scored_docs.sort(key=lambda item: (-item[0], str(item[1].get("title") or "")))
            chosen_docs = [doc for score, doc in scored_docs if score > 0][:5] if terms else \
                [doc for _, doc in scored_docs[:10]]
            documents = [{k: doc.get(k) for k in ("doc_id", "title", "doc_no", "issuer", "level", "year")}
                         for doc in chosen_docs]
        data = {"kind": kind, "query": query, "metrics": metrics, "slots": slots,
                "documents": documents,
                "data_as_of": catalog.data_as_of if catalog is not None else None,
                "note": "query_metrics 的 metric_hint 可填这里的指标 name；filters 的键必须是该指标 filters 中的槽位。"}
        return Observation(status="success", data=data, backend="catalog")

    # ------------------------------------------------------------------ metrics
    @staticmethod
    def _resolve_metric(catalog: MetricCatalog, hint: str) -> Metric | None:
        hint = (hint or "").strip()
        if not hint:
            return None
        if hint in catalog.metrics:
            return catalog.metrics[hint]
        for metric in catalog.metrics.values():
            if hint == metric.title:
                return metric
        for metric in catalog.metrics.values():
            if hint in metric.title or metric.title in hint:
                return metric
        return None

    @traced('agent.tools.ToolExecutor.query_metrics', '调用业务指标查询')
    def query_metrics(self, args: dict[str, Any], ctx: RunContext) -> Observation:
        capability = self.registry.get(SQL_CAPABILITY)
        if capability is None:
            return Observation.failure("TOOL_UNAVAILABLE", "business metrics capability is not registered")
        question = str(args.get("question") or "").strip()
        if not question:
            return Observation.failure("INVALID_ARGUMENTS", "query_metrics requires question")
        catalog = self._catalog(ctx)
        metric = self._resolve_metric(catalog, str(args.get("metric_hint") or "")) if catalog else None
        # 相对时间由服务端按业务基准日解析：模型改写“今年”时不得把年份带进查询。
        raw_question = str(ctx.extra.get("original_question") or question).strip()
        rule_range = None
        if catalog is not None and catalog.data_as_of:
            try:
                rule_range = parse_time_range(raw_question, date.fromisoformat(str(catalog.data_as_of)[:10]))
            except ValueError:
                rule_range = None
        if rule_range:
            args = {**args, "time_range": {"start": rule_range["start"], "end": rule_range["end"]}}
            if raw_question not in question:
                question = f"{question}（原始问题：{raw_question}）"
        inputs: dict[str, Any] = {"question": question}
        has_slots = any(args.get(key) not in (None, [], {})
                        for key in ("filters", "dimensions", "time_range", "limit"))
        if metric is not None and has_slots:
            # Explicit slots mean the deterministic metric path; the question is kept for model context.
            inputs["metric_name"] = metric.name
            for key in ("filters", "dimensions", "time_range", "limit"):
                if args.get(key) not in (None, [], {}):
                    inputs[key] = args[key]
        elif metric is not None:
            inputs["context"] = f"候选指标：{metric.name}（{metric.title}）"
        elif args.get("metric_hint"):
            inputs["context"] = f"候选指标：{args['metric_hint']}"
        return capability.invoke(inputs, ctx)

    # ------------------------------------------------------------------ regulation
    @traced('agent.tools.ToolExecutor.regulation_search', '调用法规证据检索')
    def regulation_search(self, args: dict[str, Any], ctx: RunContext) -> Observation:
        capability = self.registry.get(RAG_CAPABILITY)
        if capability is None or not hasattr(capability, "search"):
            return Observation.failure("TOOL_UNAVAILABLE", "regulation capability is not registered")
        query = str(args.get("query") or "").strip()
        if not query:
            return Observation.failure("INVALID_ARGUMENTS", "regulation.search requires query")
        return capability.search(query, int(args.get("top_k") or 5), ctx)

    @traced('agent.tools.ToolExecutor.regulation_ask', '调用法规问答')
    def regulation_ask(self, args: dict[str, Any], ctx: RunContext) -> Observation:
        capability = self.registry.get(RAG_CAPABILITY)
        if capability is None:
            return Observation.failure("TOOL_UNAVAILABLE", "regulation capability is not registered")
        question = str(args.get("question") or "").strip()
        if not question:
            return Observation.failure("INVALID_ARGUMENTS", "regulation.ask requires question")
        return capability.invoke({"question": question, "top_k": int(args.get("top_k") or 5),
                                  "context": str(args.get("context") or "")}, ctx)


def tool_result_payload(observation: Observation) -> dict[str, Any]:
    """JSON-safe tool message content."""
    return json.loads(json.dumps({"status": observation.status, "data": observation.data,
                                  "evidence": observation.evidence, "error": observation.error},
                                 ensure_ascii=False, default=str))

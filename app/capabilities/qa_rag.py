"""Internal regulation domain capability; shares the current run context."""
from __future__ import annotations

from app.observability.runtime import traced

import time
from typing import Any

from ..agent.state import RAG_CAPABILITY, Observation
from ..rag.service import RegulationService
from .base import RunContext


class QARagCapability:
    name = RAG_CAPABILITY
    kind = "internal"
    tool = "query_qa"

    def __init__(self, service: RegulationService):
        self.service = service
        self.version = ""

    @traced('capabilities.qa_rag.QARagCapability.invoke', '调用法规问答领域能力')
    def invoke(self, inputs: dict[str, Any], ctx: RunContext) -> Observation:
        # tenant_scope comes from the auth context via RunContext.extra, never from the request body.
        tenant_scope = ctx.extra.get("tenant_scope")
        args = {"question": inputs["question"], "top_k": int(inputs.get("top_k", 5)),
                "context": str(inputs.get("context") or ""), "retrieval_query": str(inputs.get("retrieval_query") or ""),
                "tenant_scope": list(tenant_scope) if tenant_scope else None}
        ctx.emit("rag.domain.called", tool_name=self.tool, transport="internal", timeout_ms=int(ctx.timeout_s * 1000))
        started = time.monotonic()
        try:
            result = self.service.query(**args, run_context=ctx)
        except Exception as exc:
            latency = int((time.monotonic() - started) * 1000)
            ctx.emit("rag.domain.completed", tool_name=self.tool, status="failed", latency_ms=latency, error="regulation domain failed", error_type=type(exc).__name__)
            return Observation.failure("RAG_ERROR", "regulation domain failed", bool(getattr(exc, "retryable", False)), capability=self.name, backend="internal", latency_ms=latency)
        latency = int((time.monotonic() - started) * 1000)
        self.version = result.get("tool_version", "")
        for call in result.pop("llm_calls", []):          # model calls made inside the domain service
            ctx.emit(call.pop("event"), origin="qa_rag_mcp", **call)
        # references 缺失不再静默：RAG 侧记进 describe()，这里落一条 Trace，运维能定位词表为什么变小
        for warning in result.pop("reference_warnings", []):
            ctx.emit("reference.missing", origin="qa_rag_mcp", **warning)
        search = result.get("search", {})
        rerank = search.get("rerank") or {}
        if rerank:
            ctx.emit("rag.rerank", **{k: rerank.get(k) for k in
                                      ("status", "model", "style", "candidates", "returned", "latency_ms",
                                       "fallback_reason") if k in rerank})
        ctx.emit("rag.domain.completed", tool_name=self.tool, status=result.get("status"), latency_ms=latency,
                 retrieval_mode=search.get("retrieval_mode"), evidence_count=len(result.get("evidence", [])),
                 generate_backend=result.get("generate_backend"), fallback_reason=search.get("fallback_reason"),
                 rerank_status=rerank.get("status"), rerank_model=rerank.get("model"))
        status = result.get("status")
        if status not in ("success", "partial", "empty", "need_clarify"):
            error = result.get("error") or {}
            return Observation.failure(str(error.get("code") or "RAG_FAILED"),
                                       str(error.get("message") or "rag_answer: invalid or failed result"),
                                       bool(error.get("retryable", False)),
                                       capability=self.name, backend="internal", latency_ms=latency)

        return Observation(status=status, data={k: v for k, v in result.items() if k != "evidence"},
                           evidence=result.get("evidence", []), backend=f"rag:{search.get('retrieval_mode', '')}",
                           latency_ms=latency, capability=self.name, capability_version=self.version)

    @traced('capabilities.qa_rag.QARagCapability.search', '检索法规证据')
    def search(self, query: str, top_k: int, ctx: RunContext) -> Observation:
        """Evidence only: retrieval + rerank + selection, no answer generation."""
        tenant_scope = ctx.extra.get("tenant_scope")
        ctx.emit("rag.domain.called", tool_name="regulation_search", transport="internal",
                 timeout_ms=int(ctx.timeout_s * 1000))
        started = time.monotonic()
        try:
            result = self.service.search_for_run(
                query, top_k, list(tenant_scope) if tenant_scope else None, run_context=ctx)
        except Exception as exc:
            latency = int((time.monotonic() - started) * 1000)
            ctx.emit("rag.domain.completed", tool_name="regulation_search", status="failed",
                     latency_ms=latency, error="regulation search failed", error_type=type(exc).__name__)
            return Observation.failure("RAG_ERROR", "regulation search failed",
                                       bool(getattr(exc, "retryable", False)),
                                       capability=self.name, backend="internal", latency_ms=latency)
        latency = int((time.monotonic() - started) * 1000)
        rerank = result.get("rerank") or {}
        if rerank:
            ctx.emit("rag.rerank", **{k: rerank.get(k) for k in
                                      ("status", "model", "style", "candidates", "returned", "latency_ms",
                                       "fallback_reason") if k in rerank})
        evidence = result.get("results") or []
        ctx.emit("rag.domain.completed", tool_name="regulation_search",
                 status="success" if evidence else "empty", latency_ms=latency,
                 retrieval_mode=result.get("retrieval_mode"), evidence_count=len(evidence),
                 fallback_reason=result.get("fallback_reason"), rerank_status=rerank.get("status"),
                 rerank_model=rerank.get("model"))
        return Observation(status="success" if evidence else "empty",
                           data={k: v for k, v in result.items() if k != "results"}, evidence=evidence,
                           backend=f"rag:{result.get('retrieval_mode', '')}", latency_ms=latency,
                           capability=self.name, capability_version=self.version)

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "kind": self.kind, "tool": self.tool, "transport": "internal"}

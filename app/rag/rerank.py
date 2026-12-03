"""Cross-encoder rerank for regulation retrieval.

Pipeline position: hybrid recall (dense + BM25 → RRF) -> **rerank** -> MMR -> top_k.
The reranker takes the query and the recalled chunks and returns a relevance score
per chunk, so the evidence pool is ordered by a query-document cross encoder
instead of RRF alone.

Two request styles are supported (config/rag.yaml `rerank.style`):

* ``dashscope`` — Alibaba Cloud Bailian native rerank API
  (``POST {base}/api/v1/services/rerank/text-rerank/text-rerank``), default model
  ``gte-rerank-v2``.
* ``openai`` — Cohere/Jina/SiliconFlow-style ``POST {base}/rerank``.

Everything is best-effort: when the model is not configured, the call fails or
times out, the caller keeps the RRF order and records the reason in the trace.
"""
from __future__ import annotations

from app.observability.runtime import traced

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from ..infra.settings import Settings, get_settings

DASHSCOPE_PATH = "/api/v1/services/rerank/text-rerank/text-rerank"
DEFAULT_MODEL = "gte-rerank-v2"


class RerankError(RuntimeError):
    """Rerank request failed; the caller falls back to the RRF order."""


@dataclass
class RerankHit:
    index: int
    score: float


Post = Callable[[str, dict[str, Any], dict[str, str], float], dict[str, Any]]


class Reranker:
    def __init__(self, config: dict[str, Any] | None = None, settings: Settings | None = None,
                 post: Post | None = None):
        self.settings = settings or get_settings()
        self.config = dict(config or {})
        self.style = str(self.config.get("style") or "dashscope").lower()
        self.model = self.settings.rerank_model or str(self.config.get("model") or DEFAULT_MODEL)
        self.base_url = self.settings.rerank_base_url
        self.api_key = self.settings.rerank_api_key
        self.timeout_s = float(self.settings.rerank_timeout or self.config.get("timeout_s") or 8)
        self._post = post or self._http_post
        self._enabled_override = os.getenv("RERANK_ENABLED", "").strip().lower()

    # ------------------------------------------------------------------ status
    def enabled(self) -> bool:
        override = self._enabled_override
        if override in {"0", "false", "no", "off"}:
            return False
        if override in {"1", "true", "yes", "on"}:
            return True
        flag = self.config.get("enabled", "auto")
        return not (flag is False or str(flag).lower() == "false")

    def reason(self) -> str:
        """Why rerank is unavailable (empty string when it is available)."""
        if self.settings.offline:
            return "offline mode"
        if not self.enabled():
            return "disabled by config"
        missing = [name for name, value in (("RERANK_API_BASE", self.base_url),
                                            ("RERANK_API_KEY", self.api_key),
                                            ("rerank.model", self.model)) if not value]
        if missing:
            return "not configured: " + ", ".join(missing)
        return ""

    def available(self) -> bool:
        return not self.reason()

    # ------------------------------------------------------------------ request
    @traced('rag.rerank.Reranker.rerank', '执行候选证据重排')
    def rerank(self, query: str, documents: list[str], top_n: int | None = None) -> list[RerankHit]:
        if not documents:
            return []
        limit = max(1, min(int(top_n or self.config.get("top_n") or len(documents)), len(documents)))
        url, payload = self._request(query, documents, limit)
        from ..infra.model_policy import model_deadline, check_cancel, observed_attempt
        check_cancel()
        deadline = min(time.monotonic() + self.timeout_s, model_deadline.get() or float('inf'))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RerankError("rerank budget exhausted")
        with observed_attempt("rerank",self.model,self.style,remaining,request=payload) as metadata:
            raw = self._post(url, payload,
                             {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                             remaining)
            metadata['actual_model'] = raw.get('model')
            metadata['response'] = {key:raw.get(key) for key in ('model','id','request_id','output','results','usage','code','message') if key in raw}
            if isinstance(raw.get("usage"),dict):
                metadata["usage"] = {k:raw["usage"].get(k) for k in ("prompt_tokens","completion_tokens","total_tokens")}
        if time.monotonic() >= deadline:
            raise RerankError("rerank returned after deadline")
        return self._parse(raw, len(documents))[:limit]

    def _request(self, query: str, documents: list[str], top_n: int) -> tuple[str, dict[str, Any]]:
        base = self.base_url.rstrip("/")
        if self.style == "openai":
            url = base if base.endswith("/rerank") else f"{base}/rerank"
            payload = {"model": self.model, "query": query, "documents": documents, "top_n": top_n}
            return url, payload
        # dashscope: base may be the bare host or the OpenAI-compatible URL; strip known suffixes.
        for suffix in ("/compatible-mode/v1", "/api/v1"):
            if base.endswith(suffix):
                base = base[: -len(suffix)]
        return base + DASHSCOPE_PATH, {
            "model": self.model,
            "input": {"query": query, "documents": documents},
            "parameters": {"return_documents": False, "top_n": top_n},
        }

    @staticmethod
    def _parse(raw: dict[str, Any], size: int) -> list[RerankHit]:
        if not isinstance(raw, dict):
            raise RerankError("rerank response is not a JSON object")
        output = raw.get("output") if isinstance(raw.get("output"), dict) else raw
        results = output.get("results") if isinstance(output, dict) else None
        if not isinstance(results, list) or not results:
            message = raw.get("message") or raw.get("error") or "empty rerank response"
            raise RerankError(str(message)[:200])
        hits: list[RerankHit] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            try:
                index = int(item.get("index"))
                score = float(item.get("relevance_score", item.get("score")))
            except (TypeError, ValueError):
                continue
            if 0 <= index < size:
                hits.append(RerankHit(index, score))
        if not hits:
            raise RerankError("rerank response has no usable results")
        return sorted(hits, key=lambda hit: hit.score, reverse=True)

    # ------------------------------------------------------------------ http
    @staticmethod
    @traced('rag.rerank.Reranker._http_post', '请求外部重排服务')
    def _http_post(url: str, payload: dict[str, Any], headers: dict[str, str],
                   timeout: float) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = response.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RerankError(f"rerank request failed after {int((time.monotonic()-started)*1000)}ms: {exc}") from exc
        try:
            parsed = json.loads(data)
        except json.JSONDecodeError as exc:
            raise RerankError(f"rerank returned non-JSON: {data[:160]}") from exc
        if not isinstance(parsed, dict):
            raise RerankError("rerank returned a non-object JSON body")
        return parsed

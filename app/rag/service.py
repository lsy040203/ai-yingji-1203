"""The single RAG implementation used directly by the Agent capability.

search:  Milvus dense + BM25 sparse, fused with RRF  ->  rerank  ->  MMR evidence selection
         (Milvus/embedding unavailable -> in-memory BM25 over the same chunks;
          reranker unavailable/failed -> keep the RRF order and record the reason)
answer:  model answer citing evidence as [n], citations validated; refusal when
         evidence is insufficient; required model failure when the model is unavailable (rules only in explicit test mode)
"""
from __future__ import annotations

from app.observability.runtime import traced

import os
import copy
from collections import OrderedDict
import json
import math
import re
import threading
import time
import hashlib
from functools import lru_cache
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml

from ..infra.gateway import ModelGateway, get_gateway
from ..infra.model_policy import rules_enabled
from ..infra.llm import LLMError
from ..infra.settings import ROOT, Settings, get_settings
from ..skills.references import BUSINESS_TERM_REFERENCES, reference_path
from .bm25 import BM25Encoder, tokenize
from .rerank import Reranker, RerankError

CONFIG_PATH = ROOT / "config/rag.yaml"
_INDEX_CACHE = OrderedDict()
_INDEX_CACHE_LOCK = threading.Lock()
_HEALTH_OWNERS = OrderedDict()
_HEALTH_LOCK = threading.Lock()
CITE_RE = re.compile(r"\[(\d+)\]")
VERSION = "rag-2.0"

@contextmanager
def _health_guard(lock):
    from .store import remaining_budget
    while not lock.acquire(timeout=min(.05, remaining_budget())):
        pass
    try:
        remaining_budget()
        yield
    finally: lock.release()

# 业务口径词来自这两个 Skill 的 references：法规库是制度语料，本来就不会出现“动火/超期/剧毒”
# 这类业务口径词，不能因为库里没有它们就把法规那一半也判成证据不足。
# 具体文件清单由 app/skills/references.py 的 BUSINESS_TERM_REFERENCES 提供（单一来源）。


REFUSAL_MARKERS = ("未检索到", "未找到足够", "没有足够", "无法给出确定结论", "证据不足", "不足以回答", "无法回答", "无法确定")


def looks_like_refusal(text: str, cited: list[int]) -> bool:
    """模型是不是在拒答。

    只看 `refusal[:8] in text` 会漏判：模型换个说法（“很抱歉，法规库中没有足够的依据…”）时
    匹配不上，于是拒答被当成“引用编号缺失”，代码接着走模板路径，用不相关的条款硬答。
    这里按拒答话术的几种常见说法判断，并只在句首判定，避免把答案里的“若证据不足…”当成拒答。
    """
    compact = re.sub(r"\s+", "", text)
    head = compact[:40]
    if any(marker in head for marker in REFUSAL_MARKERS):
        return True
    return not cited and any(marker in compact for marker in REFUSAL_MARKERS)


def _iter_strings(node: Any):
    """Yield every string value in a parsed YAML document (labels, aliases, examples, definitions)."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _iter_strings(value)
    elif isinstance(node, (list, tuple)):
        for value in node:
            yield from _iter_strings(value)


class RegulationService:
    def __init__(self, settings: Settings | None = None, gateway: ModelGateway | None = None,
                 config_path: Path | None = None, reranker: "Reranker | None" = None, *, load_business_terms: bool = True):
        self.settings = settings or get_settings()
        self.gateway = gateway or get_gateway()
        self.config = yaml.safe_load((config_path or CONFIG_PATH).read_text(encoding="utf-8"))
        self.rerank_config = self.config.get("rerank") or {}
        self._reranker = reranker or Reranker(self.rerank_config, self.settings)
        self._lock = threading.Lock()
        self._store_lock = threading.Lock()
        self._cache_owner = self
        self._chunks: list[dict[str, Any]] | None = None
        self._bm25: BM25Encoder | None = None
        self._df_cache: dict[str, int] = {}
        self._store = None
        self.index_versions = {}
        self._milvus_error: str | None = None
        self._milvus_retry_at = 0.0
        self.vector_enabled = (not self.settings.offline and os.getenv("RAG_VECTOR_ENABLED", "1").lower() not in {"0","false","off","no"}
                               and self.config.get("retrieval", {}).get("vector_enabled", True))
        sufficiency = self.config["sufficiency"]
        self._generic = frozenset(sufficiency["generic_terms"])
        self._stop = frozenset(sufficiency.get("topic_stop_terms") or ())
        self._require_corpus_topics = bool(sufficiency.get("require_corpus_topics", False))
        self._business_sources: list[str] = []
        self._business_missing: list[dict[str, str]] = []
        self._business = self._load_business_terms() if load_business_terms else frozenset()

    @traced('rag.service.RegulationService._load_business_terms', '加载法规业务主题词')
    def _load_business_terms(self) -> frozenset[str]:
        """业务口径词表（键名不取，只取 label/别名/关键词/示例/口径说明）。

        路径来自 `app/skills/references.py` 的 `BUSINESS_TERM_REFERENCES`（单一来源），
        **缺文件不再静默 `continue`**：记进 `_business_missing`，经 `describe()`、
        `query()` 的 `reference_warnings` 与 Trace 的 `reference.missing` 暴露。
        静默失败的后果实测是业务词表从 1120 条掉到 847 条（“一季度/上半年/上述企业”这类
        时间与指代说法消失），表现为法规拒答判定缓慢漂移，而不是立刻报错。
        """
        terms: set[str] = set()
        for key, rel in BUSINESS_TERM_REFERENCES:
            path = reference_path(key, rel, self.settings.skills_dir)
            try:
                doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError) as exc:
                self._business_missing.append({"reference": f"{key}/{rel}", "path": str(path),
                                               "error": f"{type(exc).__name__}: {exc}"})
                continue
            self._business_sources.append(f"{key}/{rel}")
            for text in _iter_strings(doc):
                terms.add(text)
                terms.update(tokenize(text))
        return frozenset(t for t in terms if t)

    @property
    def business_terms(self) -> frozenset[str]:
        """业务口径词表（离线自检与 wiring 测试用）。"""
        return self._business

    def reference_warnings(self) -> list[dict[str, str]]:
        """缺失的 references 文件；空列表表示 `BUSINESS_TERM_REFERENCES` 里的来源都读到了。"""
        return [dict(item) for item in self._business_missing]

    # ------------------------------------------------------------------ corpus
    @traced('rag.service.RegulationService._load', '加载法规检索资料')
    def _load(self) -> None:
        if getattr(self, "_snapshot_error", None): raise RuntimeError(self._snapshot_error)
        if self._cache_owner is not self:
            self._cache_owner._load()
            self._chunks = self._cache_owner._chunks
            self._bm25 = self._cache_owner._bm25
            self.index_versions = self._cache_owner.index_versions
            return
        with self._lock, _INDEX_CACHE_LOCK:
            if self._chunks is not None:
                return
            data_dir = self.settings.regulations_dir
            chunks_path, bm25_path = data_dir / "chunks.jsonl", data_dir / "bm25.json"
            if not chunks_path.is_file() or not bm25_path.is_file():
                raise RuntimeError(f"regulation index missing in {data_dir}; run scripts/ingest_regulations.py --chunks-only")
            paths = [chunks_path, bm25_path, data_dir/'catalog.yaml', data_dir/'index-manifest.json']
            paths.extend(sorted((ROOT/'data/raw/rag_documents').glob('*')))
            signature = tuple((str(p),p.stat().st_mtime_ns,p.stat().st_size) for p in paths if p.is_file())
            cache_key = (signature, json.dumps(self.config,sort_keys=True),self.settings.regulations_collection,
                         self.settings.embedding_model,self.settings.embedding_dimension,
                         hashlib.sha256(self.settings.embedding_base_url.encode()).hexdigest())
            cached = _INDEX_CACHE.get(cache_key)
            if cached:
                self._chunks, self._bm25, self.index_versions = cached
                _INDEX_CACHE.move_to_end(cache_key)
                return
            status = self.config["retrieval"].get("status_filter")
            rows = [json.loads(line) for line in chunks_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self._chunks = [r for r in rows if not status or r["metadata"].get("status") == status]
            self._bm25 = BM25Encoder.load(bm25_path, corpus=[c["embed_text"] for c in self._chunks])
            digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            rebuilt = BM25Encoder(self._bm25.k1, self._bm25.b).fit([c['embed_text'] for c in self._chunks])
            match = rebuilt.vocab == self._bm25.vocab and rebuilt.idf == self._bm25.idf and rebuilt.avgdl == self._bm25.avgdl
            if not match: self._bm25 = rebuilt
            manifest_path = data_dir / 'index-manifest.json'
            manifest = json.loads(manifest_path.read_text()) if manifest_path.is_file() else {}
            self.index_versions = {'chunks': digest(chunks_path), 'bm25_file': digest(bm25_path),
                                   'catalog': digest(data_dir / 'catalog.yaml'),
                                   'rag_config': hashlib.sha256(json.dumps(self.config,sort_keys=True).encode()).hexdigest(),
                                   'bm25_status': 'verified' if match else 'rebuilt_from_pinned_chunks',
                                   'vector': manifest.get('vector_version'), 'manifest':digest(manifest_path)}
            catalog_path = data_dir / 'catalog.yaml'
            catalog = yaml.safe_load(catalog_path.read_text()) if catalog_path.is_file() else {}
            self.index_versions['sources'] = {doc['doc_id']: digest(ROOT / 'data/raw/rag_documents' / doc['file'])
                                              for doc in (catalog or {}).get('documents', [])}
            self.index_versions['vector_matches'] = bool(match and manifest.get('vector_version')
                                                          and manifest.get('embedding_model') == self.settings.embedding_model
                                                          and manifest.get('embedding_endpoint_id') == hashlib.sha256(self.settings.embedding_base_url.encode()).hexdigest()
                                                          and manifest.get('embedding_dimension') == self.settings.embedding_dimension
                                                          and manifest.get('sources') == self.index_versions['sources']
                                                          and manifest.get('chunks') == self.index_versions['chunks']
                                                          and manifest.get('bm25_file') == self.index_versions['bm25_file']
                                                          and manifest.get('collection') == self.settings.regulations_collection)


            _INDEX_CACHE[cache_key] = (self._chunks, self._bm25, self.index_versions)
            while len(_INDEX_CACHE) > 4: _INDEX_CACHE.popitem(last=False)

    def _milvus(self):
        """One health owner per configuration/index generation, including across runs."""
        if self._cache_owner is self:
            health_key = (self.settings.milvus_uri, self.settings.milvus_token, self.settings.regulations_collection,
                          self.settings.embedding_model, self.settings.embedding_dimension, self.settings.embedding_base_url,
                          self.vector_enabled, json.dumps(self.index_versions,sort_keys=True))
            with _HEALTH_LOCK:
                owner = _HEALTH_OWNERS.setdefault(health_key, self)
                _HEALTH_OWNERS.move_to_end(health_key)
                while len(_HEALTH_OWNERS)>8: _HEALTH_OWNERS.popitem(last=False)
            if owner is not self:
                with _health_guard(owner._store_lock): store = owner._connect_milvus()
                self._milvus_error = owner._milvus_error
                self._store = store
                return store
        if self._cache_owner is not self:
            store = self._cache_owner._milvus()
            self._milvus_error = self._cache_owner._milvus_error
            return store
        with _health_guard(self._store_lock):
            return self._connect_milvus()

    def _connect_milvus(self):
        """Called under the owner lock; failed initialization is cached too."""
        if not self.vector_enabled:
            self._milvus_error = "vector disabled by explicit BM25/offline mode"
            return None
        from ..infra.model_policy import model_deadline, check_cancel
        check_cancel()
        if model_deadline.get() is not None and model_deadline.get() <= time.monotonic():
            self._milvus_error = "vector connection budget exhausted"
            return None
        if self._store is not None or time.monotonic() < self._milvus_retry_at:
            return self._store
        self._milvus_retry_at = time.monotonic() + 5.0
        try:
            from .store import RegulationStore
            store = RegulationStore(self.settings)
            if not store.exists():
                self._milvus_error = f"collection {store.collection} not found at {self.settings.milvus_uri}"
                return None
            self._store = store
            self._milvus_error = None
        except Exception as exc:
            self._milvus_error = f"milvus unavailable: {str(exc)[:200]}"
        return self._store

    def rerank_status(self) -> dict[str, Any]:
        """Rerank configuration/availability for /v1/status and internal diagnostics."""
        return {"enabled": self._reranker.enabled(), "available": self._reranker.available(),
                "model": self._reranker.model, "style": self._reranker.style,
                "top_n": int(self.rerank_config.get("top_n") or 8),
                "reason": self._reranker.reason() or None}

    @traced('rag.service.RegulationService._evidence_sufficient', '判断证据充分性')
    def _evidence_sufficient(self, question: str, evidence: list[dict[str, Any]]) -> bool:
        """Rule-level refusal signals (same knobs `answer()` uses before calling the model)."""
        if not evidence:
            return False
        if self.uncovered_topics(question, evidence):
            return False
        if self.rare_topics_missing_from_evidence(question, evidence):
            return False
        return self.topic_coverage(question, evidence) >= float(
            self.config["sufficiency"]["min_topic_coverage"])

    @traced('rag.service.RegulationService._rerank', '重排策略与失败回退')
    def _rerank(self, query: str, candidates: list[dict[str, Any]]
                ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Rerank recalled chunks; on any failure keep the RRF order and record why."""
        info = {**self.rerank_status(), "status": "skipped"}
        if not candidates:
            return candidates, info
        if not self._reranker.available():
            info.update(status="unavailable", fallback_reason=self._reranker.reason())
            return candidates, info
        top_n = int(self.rerank_config.get("top_n") or 8)
        started = time.monotonic()
        try:
            hits = self._reranker.rerank(query, [str(c.get("text") or "") for c in candidates], top_n)
        except RerankError as exc:
            info.update(status="failed", latency_ms=int((time.monotonic() - started) * 1000),
                        fallback_reason=str(exc)[:200])
            return candidates, info
        reranked: list[dict[str, Any]] = []
        for hit in hits:
            if not 0 <= hit.index < len(candidates):
                continue
            reranked.append({**candidates[hit.index], "rerank_score": round(float(hit.score), 6),
                             "relevance": float(hit.score)})
        min_score = float(self.rerank_config.get("min_score") or 0)
        if min_score > 0:
            reranked = [c for c in reranked if float(c.get("relevance") or 0) >= min_score]
        info.update(status="ok", latency_ms=int((time.monotonic() - started) * 1000),
                    candidates=len(candidates), returned=len(reranked))
        if not reranked:
            info.update(status="empty", fallback_reason="all candidates below rerank.min_score")
            return candidates, info
        return reranked, info

    @traced('rag.service.RegulationService.describe', '读取法规服务状态')
    def describe(self) -> dict[str, Any]:
        if getattr(self, "_snapshot_error", None):
            return {"version": VERSION, "index_status":"unavailable", "reason":self._snapshot_error, "index_versions":self.index_versions}
        self._load()
        return {"version": VERSION, "chunks": len(self._chunks or []), "milvus_uri": self.settings.milvus_uri,
                "collection": self.settings.regulations_collection, "milvus_error": self._milvus_error,
                "vector_enabled":self.vector_enabled, "vector_status":"disabled" if not self.vector_enabled else "connected" if self._store else "unverified",
                "rerank": self.rerank_status(), "index_versions": self.index_versions,
                # references 缺失不再静默：/v1/status 与内部诊断 都能看到
                "business_terms": {"count": len(self._business), "sources": list(self._business_sources),
                                   "missing": self.reference_warnings()}}

    # ------------------------------------------------------------------ search
    @traced('rag.service.RegulationService.search', '法规证据检索入口')
    def search(self, question: str, top_k: int | None = None, tenant_scope: list[str] | None = None) -> dict[str, Any]:
        self._load()
        cfg = self.config["retrieval"]
        top_k = max(1, min(int(top_k or cfg["top_k"]), 10))
        started = time.monotonic()
        reasons: list[str] = []
        result = self._hybrid(question, cfg, reasons) or self._bm25_only(question, cfg, reasons)
        candidates, dropped = self._apply_tenant_scope(result.pop("candidates"), tenant_scope)
        # cross-encoder rerank between recall and diversity selection: RRF decides who is
        # recalled, the reranker decides the evidence order, MMR only removes redundancy.
        rrf_candidates = candidates
        domain_emit = getattr(self, '_run_emit', None) or (lambda *args, **kwargs: None)
        domain_emit('rag.candidates', _diagnostic_body={'query':question,
                    'index_versions':self.index_versions, 'retrieval':result,
                    'tenant_scope':tenant_scope, 'scope_filtered':dropped,
                    'candidates':[self._evidence(i + 1, candidate) for i, candidate in enumerate(candidates)]})
        candidates, rerank = self._rerank(question, candidates)
        domain_emit('rag.rerank.completed', _diagnostic_body={'rerank':rerank,
                    'ordered_candidates':[self._evidence(i + 1, candidate) for i, candidate in enumerate(candidates)]})
        selected = self._mmr(candidates, top_k, float(cfg["mmr_lambda"]))
        evidence = [self._evidence(i + 1, c) for i, c in enumerate(selected)]
        if rerank.get("status") == "ok" and not self._evidence_sufficient(question, evidence):
            # A reranker may prefer chunks that talk about the topic without covering it
            # (measured on the yj-78-2 "安全风险分析方法" case). If the reranked evidence
            # would hard-refuse while the RRF order is sufficient, keep the RRF order.
            fallback_selected = self._mmr(rrf_candidates, top_k, float(cfg["mmr_lambda"]))
            fallback_evidence = [self._evidence(i + 1, c) for i, c in enumerate(fallback_selected)]
            if self._evidence_sufficient(question, fallback_evidence):
                selected, evidence = fallback_selected, fallback_evidence
                rerank = {**rerank, "status": "fallback", "fallback_used": True,
                          "fallback_reason": "rerank evidence failed sufficiency; kept RRF order"}
        domain_emit('rag.selection.completed', _diagnostic_body={'selected':evidence,
                    'rerank':rerank, 'selection_method':'mmr', 'top_k':top_k,
                    'not_selected':[candidate.get('chunk_id') for candidate in candidates if candidate not in selected]})
        return {"status": "success" if evidence else "empty", "results": evidence, "evidence_count": len(evidence),
                "latency_ms": int((time.monotonic() - started) * 1000),
                "tenant_scope": sorted(tenant_scope) if tenant_scope else None,
                "scope_filtered": dropped, "rerank": rerank, "index_versions": self.index_versions, **result}

    @staticmethod
    def _chunk_scope(chunk: dict[str, Any]) -> str:
        """一条条款块的可见范围；`chunks.jsonl` 里没有该字段时按 public 处理。

        入库记录把范围放在顶层（`RegulationStore` 的 `tenant_scope` 列），切分文件
        则可能放在 `metadata` 下（`data/regulations/catalog.yaml` 里给文件标了范围时），
        两种都认，避免新增非公开法规时过滤失效。
        """
        return str(chunk.get("tenant_scope") or (chunk.get("metadata") or {}).get("tenant_scope") or "public")

    @classmethod
    @traced('rag.service.RegulationService._apply_tenant_scope', '过滤法规租户权限范围')
    def _apply_tenant_scope(cls, candidates: list[dict[str, Any]], tenant_scope: list[str] | None
                            ) -> tuple[list[dict[str, Any]], int]:
        """Keep only chunks whose scope the caller may see.

        `None` means no filtering (local CLI / eval). Chunks default to "public", so a caller
        restricted to public regulations still sees the whole corpus.
        """
        if tenant_scope is None:
            return candidates, 0
        allowed = set(tenant_scope) | {"public"}
        kept = [c for c in candidates if cls._chunk_scope(c) in allowed]
        return kept, len(candidates) - len(kept)

    def _vector_generation_current(self):
        if not self.index_versions.get('vector_matches'): return False
        path = self.settings.regulations_dir / 'index-manifest.json'
        try: return hashlib.sha256(path.read_bytes()).hexdigest() == self.index_versions.get('manifest')
        except OSError: return False

    def _record_recall(self, diagnostics, *, adopted, reason=None):
        emit=getattr(self,'_run_emit',None)
        if emit:
            try: emit('rag.recall.completed',_diagnostic_body={**diagnostics,'index_versions':self.index_versions,'adopted':adopted,'adoption_reason':reason})
            except Exception: pass

    @traced('rag.service.RegulationService._hybrid', '执行混合检索策略')
    def _hybrid(self, question: str, cfg: dict[str, Any], reasons: list[str]) -> dict[str, Any] | None:
        store = self._milvus()
        if store is None:
            reasons.append(self._milvus_error or "milvus not configured")
            return None
        if not self._vector_generation_current():
            reasons.append("vector index manifest missing or version mismatch; using pinned BM25")
            return None
        try:
            dense = self.gateway.embed([question])[0]
        except LLMError as exc:
            reasons.append(f"embedding unavailable: {str(exc)[:150]}")
            return None
        if not self._vector_generation_current():
            reasons.append("vector generation changed during embedding; using pinned BM25")
            return None
        try:
            hits = store.hybrid_search(dense, self._bm25.encode_query(question, self._generic), int(cfg["candidates"]), int(cfg["rrf_k"]),
                                       expr=f'status == "{cfg["status_filter"]}"' if cfg.get("status_filter") else "")
        except Exception as exc:
            self._record_recall(getattr(exc,"diagnostics",{"failure_type":type(exc).__name__}),adopted=False,reason="milvus_search_failed")
            reasons.append(f"milvus search failed: {type(exc).__name__}")
            return None
        if not self._vector_generation_current():
            self._record_recall(hits.get("recall_diagnostics",{}),adopted=False,reason="vector_generation_changed")
            reasons.append("vector generation changed during retrieval; results not adopted; using pinned BM25")
            return None
        self._record_recall(hits.get("recall_diagnostics",{}),adopted=True)
        by_id = {c["chunk_id"]: c for c in self._chunks}
        candidates = []
        for hit in hits["fused"]:
            chunk = by_id.get(hit["chunk_id"])
            if chunk:
                candidates.append({**chunk, "relevance": hit["rrf_score"], "vector": hit.get("dense")})
        return {"retrieval_mode": "hybrid", "dense_hits": hits["dense_hits"], "bm25_hits": hits["bm25_hits"],
                "fused_hits": len(candidates), "collection": store.collection, "fallback_reason": None, "candidates": candidates}

    @traced('rag.service.RegulationService._bm25_only', '执行稀疏检索回退')
    def _bm25_only(self, question: str, cfg: dict[str, Any], reasons: list[str]) -> dict[str, Any]:
        reason = "; ".join(reasons) or "milvus not configured"
        hits = self._bm25.search(question, int(cfg["candidates"]), self._generic)
        candidates = [{**self._chunks[i], "relevance": score, "vector": None} for i, score in hits]
        self._record_recall({'method':'local_bm25','fallback_reason':reason,
                             'routes':{'bm25_local':{'status':'success' if hits else 'empty',
                                 'candidates':[{'chunk_id':self._chunks[i]['chunk_id'],'doc_id':self._chunks[i].get('doc_id'),
                                                'rank':rank,'score':score} for rank,(i,score) in enumerate(hits,1)]}}},adopted=True)
        return {"retrieval_mode": "bm25_fallback", "dense_hits": 0, "bm25_hits": len(hits), "fused_hits": len(hits),
                "collection": None, "fallback_reason": reason, "candidates": candidates}

    @staticmethod
    def _similarity(a: dict[str, Any], b: dict[str, Any]) -> float:
        if a.get("vector") and b.get("vector"):
            va, vb = a["vector"], b["vector"]
            dot = sum(x * y for x, y in zip(va, vb))
            na, nb = math.sqrt(sum(x * x for x in va)), math.sqrt(sum(y * y for y in vb))
            return dot / (na * nb) if na and nb else 0.0
        ta, tb = a.setdefault("_tokens", set(tokenize(a["text"]))), b.setdefault("_tokens", set(tokenize(b["text"])))
        return len(ta & tb) / max(1, len(ta | tb))

    @traced('rag.service.RegulationService._mmr', '筛选多样性证据')
    def _mmr(self, candidates: list[dict[str, Any]], top_k: int, lam: float) -> list[dict[str, Any]]:
        """Maximal Marginal Relevance with one chunk per (doc_id, article)."""
        if not candidates:
            return []
        top = max(c["relevance"] for c in candidates) or 1.0
        for c in candidates:
            c["relevance_norm"] = c["relevance"] / top
        pool, selected, groups = list(candidates), [], set()
        while pool and len(selected) < top_k:
            best, best_score = None, -1e9
            for c in pool:
                group = (c["doc_id"], c["article_no"] or c["chunk_id"])
                if group in groups:
                    continue
                redundancy = max((self._similarity(c, s) for s in selected), default=0.0)
                score = lam * c["relevance_norm"] - (1 - lam) * redundancy
                if score > best_score:
                    best, best_score = c, score
            if best is None:
                break
            best["mmr_score"] = round(best_score, 4)
            groups.add((best["doc_id"], best["article_no"] or best["chunk_id"]))
            selected.append(best)
            pool.remove(best)
        return selected

    @staticmethod
    def _evidence(n: int, c: dict[str, Any]) -> dict[str, Any]:
        m = c["metadata"]
        return {"n": n, "chunk_id": c["chunk_id"], "doc_id": c["doc_id"], "title": m.get("title", ""),
                "doc_no": m.get("doc_no") or "", "issuer": m.get("issuer") or "", "citation": c["citation"],
                "snippet": c["text"], "relevance": round(float(c["relevance"]), 4),
                "rrf_score": c.get("rrf_score"), "rerank_score": c.get("rerank_score"),
                "mmr_score": c.get("mmr_score"), "dedup_group": f"{c['doc_id']}:{c['article_no'] or c['chunk_id']}"}

    # ------------------------------------------------------------------ answer
    @traced('rag.service.RegulationService.topic_coverage', '计算问题主题覆盖率')
    def topic_coverage(self, question: str, evidence: list[dict[str, Any]]) -> float:
        """问题主题词命中证据的比例。主题词只按 generic_terms 过滤。"""
        topics = {t for t in tokenize(question) if t not in self._generic and len(t) >= 2}
        if not topics:
            return 1.0
        text = "".join(e["snippet"] + e["title"] for e in evidence)
        return sum(1 for t in topics if t in text) / len(topics)

    def uncovered_topics(self, question: str, evidence: list[dict[str, Any]]) -> list[str]:
        """证据没覆盖、且法规库整库都没有的主题词（这类主题没有依据，必须拒答）。

        与 topic_coverage 的分工：覆盖率回答“大部分主题词命中了吗”，这里回答“没命中的主题词
        到底有没有依据”。实测“危化品仓库的防雷检测要求是什么”覆盖率 0.75（危化品/仓库/检测
        都命中），但“防雷”在 177 条里零命中——不能拿“每日巡查/检测检验”顶替。
        主题词表比覆盖率更窄：再去掉时间/数量/程式化用词（topic_stop_terms）和业务口径词，
        因为法规库里本来就不会出现“动火/超期/剧毒”这类业务词，它们由 SQL 侧回答。
        主题词在库里存在、只是没被 MMR 选进前 5 条证据时不算，那种情况由覆盖率衡量。
        """
        if not self._require_corpus_topics:
            return []
        self._load()
        text = "".join(e["snippet"] + e["title"] for e in evidence)
        vocab = getattr(self._bm25, "vocab", None) or {}
        topics = {t for t in tokenize(question) if len(t) >= 2 and not t.isdigit()
                  and t not in self._generic and t not in self._stop and t not in self._business}
        return sorted(t for t in topics if t not in text and t not in vocab)

    def _term_df(self, term: str) -> int:
        """某个词在切分文件里出现在多少条块中（稀有词守卫用），结果按进程缓存。"""
        cached = self._df_cache.get(term)
        if cached is None:
            cached = sum(1 for chunk in self._chunks or () if term in (chunk.get("text") or ""))
            self._df_cache[term] = cached
        return cached

    @traced('rag.service.RegulationService.rare_topics_missing_from_evidence', '检查稀有主题证据缺失')
    def rare_topics_missing_from_evidence(self, question: str, evidence: list[dict[str, Any]]) -> list[str]:
        """库里罕见、但没被选进证据的主题词。

        `uncovered_topics` 只看“整库有没有这个词”。例如“防雷”在法规库里只出现在《危险化学品
        安全管理条例》第二十条的安全设施清单中，并不会被选进“危化品仓库的防雷检测要求”的前 5 条
        证据；只按整库判断会放行，模板答案就会拿“每日巡查”“安全设施定期检测检验”顶替防雷检测
        要求。这个守卫对这类情况按证据不足处理。

        判据只对**罕见词**生效（整库出现次数 ≤ rare_topic_max_df）：常见词没进证据是排序问题，
        由覆盖率衡量；罕见词没进证据意味着这次回答很可能不是在讲那件事，按证据不足处理。
        """
        limit = int(self.config["sufficiency"].get("rare_topic_max_df") or 0)
        if not self._require_corpus_topics or limit <= 0:
            return []
        self._load()
        text = "".join(e["snippet"] + e["title"] for e in evidence)
        vocab = getattr(self._bm25, "vocab", None) or {}
        topics = {t for t in tokenize(question) if len(t) >= 2 and not t.isdigit()
                  and t not in self._generic and t not in self._stop and t not in self._business}
        return sorted(t for t in topics
                      if t not in text and t in vocab and 0 < self._term_df(t) <= limit)

    @traced('rag.service.RegulationService.answer', '生成有据法规回答')
    def answer(self, question: str, evidence: list[dict[str, Any]], context: str = "") -> dict[str, Any]:
        cfg = self.config["answer"]
        refusal = cfg["refusal"]
        calls: list[dict[str, Any]] = []
        emit = getattr(self, "_run_emit", None) or (lambda event, **kw: calls.append({"event": event, **{k: v for k, v in kw.items() if k != "_diagnostic_body"}}))  # noqa: E731 - reported back to the caller's trace
        domain_emit = getattr(self, "_run_emit", None) or (lambda *args, **kwargs: None)
        domain_emit("rag.evidence.selected", _diagnostic_body={"evidence": evidence, "provided_ids": [e["n"] for e in evidence],
                                                       "max_evidence_chars": cfg['max_evidence_chars']})
        coverage = self.topic_coverage(question, evidence)
        uncovered = self.uncovered_topics(question, evidence)
        rare_missing = self.rare_topics_missing_from_evidence(question, evidence)
        base = {"evidence": evidence, "topic_coverage": round(coverage, 2), "llm_calls": calls}
        if uncovered:
            # 库里没有这个主题的条款：不管覆盖率多少、模型是否可用，都不能拿别的条款顶上。
            base["uncovered_topics"] = uncovered
        if rare_missing:
            # 库里罕见、又没进证据的主题词：这次回答很可能答的不是它（见方法注释）。
            base["rare_topics_missing_from_evidence"] = rare_missing
        if not evidence:
            return {"status": "partial", "answer": refusal, "generate_backend": "rule", "citations": [], "insufficient": True, **base}
        if uncovered or rare_missing:
            # 拒答话术保持不变（原文不改），未覆盖的主题词放进 observation 供 Trace 核对。
            return {"status": "partial", "answer": refusal, "generate_backend": "template", "citations": [], "insufficient": True, **base}

        if self.gateway.available("rag_answer"):
            numbered = "\n\n".join(f"[{e['n']}]《{e['title']}》{e['citation']}\n{e['snippet'][:cfg['max_evidence_chars']]}" for e in evidence)
            system = ("你是危化品安全监管法规问答助手。只能依据给定证据回答，不得使用证据以外的知识。"
                      "企业名单或接入现状不是义务条款；保留证据中适用主体、条件和时效，不把未接入改写成未建成。"
                      "证据未载明的义务、法律后果或处罚不得补齐。每个结论后用 [n] 标注来源编号，只能引用给定编号。"
                      f"回答要简明，直接给结论和要点，不超过 {int(cfg.get('max_chars') or 500)} 字。"
                      f"如果证据不足以回答问题，只回复：{refusal}")
            user = f"问题：{question}\n" + (f"业务背景：{context}\n" if context else "") + f"证据：\n{numbered}"
            try:
                result = self.gateway.chat("rag_answer", system, user, emit=emit, timeout_s=getattr(self, "_run_timeout_s", None))
                text = result.text.strip()
                cited = sorted({int(n) for n in CITE_RE.findall(text)})
                valid = {e["n"] for e in evidence}
                domain_emit("rag.citations.validated", provided_ids=sorted(valid), actual_ids=cited,
                     illegal_ids=sorted(set(cited) - valid), missing_citations=not bool(cited),
                     semantic_adopted=bool(cited) and set(cited) <= valid,
                     _diagnostic_body={"model_output": text, "evidence": evidence})
                if looks_like_refusal(text, cited):
                    return {"status": "partial", "answer": refusal, "generate_backend": "model", "citations": [], "insufficient": True, **base}
                if cited and set(cited) <= valid:
                    return {"status": "success", "answer": text, "generate_backend": "model", "citations": cited, "insufficient": False, **base}
                base["fallback_reason"] = f"invalid citations {cited}"
            except Exception:
                base["fallback_reason"] = "model_error"

        if not rules_enabled():
            reason = base.get("fallback_reason", "model_unavailable")
            emit("rag.answer.failed", route="rag_answer", reason=reason)
            error = LLMError("rag_answer: " + reason)
            # query() transports these already-sanitized events even when generation fails.
            error.llm_calls = calls
            raise error from None
        if coverage < float(self.config["sufficiency"]["min_topic_coverage"]):
            return {"status": "partial", "answer": refusal, "generate_backend": "template", "citations": [], "insufficient": True, **base}
        lines = [f"《{e['title']}》{e['citation']}规定：{self._excerpt(question, e['snippet'])}[{e['n']}]" for e in evidence[:3]]
        return {"status": "success", "answer": "根据检索到的法规条款：\n" + "\n".join(lines), "generate_backend": "template",
                "citations": [e["n"] for e in evidence[:3]], "insufficient": False, **base}

    def _excerpt(self, question: str, text: str, max_chars: int = 160) -> str:
        """Template path: the sentences of a clause that share the most topic terms with the question."""
        topics = {t for t in tokenize(question) if t not in self._generic and len(t) >= 2}
        sentences = [s.strip() for s in re.split(r"(?<=[。；])|\n", text) if len(s.strip()) > 4 and " | " not in s]
        sentences = [re.sub(r"^第[一二三四五六七八九十百零]+条\s*", "", s) for s in sentences]
        if not sentences:
            return text[:max_chars]
        ranked = sorted(range(len(sentences)), key=lambda i: -sum(t in sentences[i] for t in topics))
        picked, size = [], 0
        for i in ranked:
            if size and size + len(sentences[i]) > max_chars:
                break
            picked.append(i)
            size += len(sentences[i])
        out = "".join(sentences[i] for i in sorted(picked))
        return out if len(out) <= max_chars else out[:max_chars] + "…"

    @contextmanager
    def _run_scope(self, run_context):
        """A private per-call view; shared domain state is never mutated during concurrent runs."""
        from ..infra.model_policy import model_deadline
        scoped = copy.copy(self)
        scoped._run_timeout_s = run_context.timeout_s
        scoped._run_emit = run_context.emit
        if run_context.references is not None:
            terms = set()
            for key, relative in BUSINESS_TERM_REFERENCES:
                for text in _iter_strings(run_context.references[key].yaml(Path(relative).stem)):
                    terms.add(text)
                    terms.update(tokenize(text))
            scoped._business = frozenset(terms)
        deadline = time.monotonic() + run_context.timeout_s
        inherited = model_deadline.get()
        handle = model_deadline.set(min(deadline, inherited) if inherited is not None else deadline)
        try:
            yield scoped
        finally:
            model_deadline.reset(handle)

    def search_for_run(self, question: str, top_k: int | None = None,
                       tenant_scope: list[str] | None = None, *, run_context) -> dict[str, Any]:
        """Evidence retrieval only, still bounded by the run's timeout and business terms."""
        with self._run_scope(run_context) as scoped:
            return scoped.search(question, top_k, tenant_scope)

    @traced('rag.service.RegulationService.query', '执行业务法规领域问答')
    def query(self, question: str, top_k: int | None = None, context: str = "", retrieval_query: str | None = None,
              tenant_scope: list[str] | None = None, *, run_context=None) -> dict[str, Any]:
        if run_context is not None:
            with self._run_scope(run_context) as scoped:
                return scoped.query(question, top_k, context, retrieval_query, tenant_scope)
        search = self.search(retrieval_query or question, top_k, tenant_scope)
        try:
            answer = self.answer(question, search["results"], context)
        except LLMError as exc:
            answer = {"status": "failed", "answer": "", "evidence": [],
                      "generate_backend": "failed", "llm_calls": getattr(exc, "llm_calls", []),
                      "error": {"code": "MODEL_FAILED", "message": str(exc), "retryable": False}}
        # reference_warnings 由调用方（app/capabilities/qa_rag.py）转成 Trace 事件；没有缺失时是空列表
        return {**answer, "search": {k: v for k, v in search.items() if k != "results"},
                "tool_version": VERSION, "reference_warnings": self.reference_warnings()}


@lru_cache(maxsize=1)
@traced('rag.service.get_service', '获取法规服务实例')
def get_service() -> RegulationService:
    return RegulationService()

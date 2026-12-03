"""Milvus collection for regulation chunks: dense vector + client-side BM25 sparse vector."""
from __future__ import annotations

from app.observability.runtime import traced

from typing import Any
import time
from ..infra.model_policy import model_deadline, check_cancel

def remaining_budget():
    check_cancel()
    deadline = model_deadline.get()
    remaining = min(10.0, deadline-time.monotonic()) if deadline is not None else 10.0
    if remaining <= 0: raise TimeoutError("retrieval budget exhausted")
    return remaining

from ..infra.settings import Settings, get_settings

SCALAR_FIELDS = ["chunk_id", "doc_id", "title", "doc_no", "issuer", "level", "year", "effective_date", "status",
                 "part", "chapter", "section", "article_no", "citation", "text", "text_hash", "tenant_scope"]


class HybridSearchError(RuntimeError):
    """Keep actual partial recall evidence when existing BM25 fallback is used."""
    def __init__(self, diagnostics):
        super().__init__('hybrid recall failed: ' + diagnostics.get('failure_type','unknown'))
        self.diagnostics = diagnostics


class RegulationStore:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.collection = self.settings.regulations_collection
        self._client = None

    @property
    def client(self):
        if self._client is None:
            from pymilvus import MilvusClient
            self._client = MilvusClient(uri=self.settings.milvus_uri, token=self.settings.milvus_token or "", timeout=remaining_budget())
        return self._client

    def exists(self) -> bool:
        return self.client.has_collection(self.collection, timeout=remaining_budget())

    @traced('rag.store.RegulationStore.recreate', '重建法规向量集合')
    def recreate(self, dim: int) -> None:
        from pymilvus import DataType

        if self.exists():
            self.client.drop_collection(self.collection)
        schema = self.client.create_schema(auto_id=False, enable_dynamic_field=False,
                                           description="regulation chunks: dense + client BM25 sparse")
        schema.add_field("chunk_id", DataType.VARCHAR, max_length=64, is_primary=True)
        for name, length in [("doc_id", 64), ("title", 256), ("doc_no", 128), ("issuer", 128), ("level", 16),
                             ("effective_date", 16), ("status", 16), ("part", 256), ("chapter", 128), ("section", 256),
                             ("article_no", 32), ("citation", 512), ("text_hash", 64), ("tenant_scope", 64)]:
            schema.add_field(name, DataType.VARCHAR, max_length=length)
        schema.add_field("year", DataType.INT64)
        schema.add_field("text", DataType.VARCHAR, max_length=8192)
        schema.add_field("dense", DataType.FLOAT_VECTOR, dim=dim)
        schema.add_field("sparse", DataType.SPARSE_FLOAT_VECTOR)
        index = self.client.prepare_index_params()
        index.add_index("dense", index_type="AUTOINDEX", metric_type="COSINE")
        index.add_index("sparse", index_type="SPARSE_INVERTED_INDEX", metric_type="IP")
        self.client.create_collection(self.collection, schema=schema, index_params=index)

    @traced('rag.store.RegulationStore.insert', '写入法规检索向量')
    def insert(self, rows: list[dict[str, Any]]) -> int:
        for i in range(0, len(rows), 100):
            self.client.insert(self.collection, rows[i:i + 100])
        self.client.flush(self.collection)
        return self.count()

    @traced('rag.store.RegulationStore.count', '统计向量库数据')
    def count(self) -> int:
        stats = self.client.get_collection_stats(self.collection, timeout=remaining_budget())
        return int(stats.get("row_count", 0))

    @traced('rag.store.RegulationStore.hybrid_search', '执行向量库混合检索')
    def hybrid_search(self, dense: list[float] | None, sparse: dict[int, float] | None, top_n: int, rrf_k: int,
                      expr: str = "") -> dict[str, Any]:
        """Execute each route once; fuse actual ranked results with the configured RRF k."""
        diagnostics = {'collection':self.collection, 'stage':'load_collection', 'filter':expr, 'route_limit':top_n,
                       'routes':{'dense':{'status':'not_started' if dense is not None else 'not_requested','candidates':[]},
                                 'bm25':{'status':'not_started' if sparse else 'empty_query','candidates':[]}},
                       'fusion':{'method':'rrf','k':rrf_k,'limit':top_n,
                                 'tie_break':'first_seen_dense_then_bm25','status':'not_started','results':[]}}
        try:
            remaining_budget()
            self.client.load_collection(self.collection, timeout=remaining_budget())
            routes=[]
            if dense is not None: routes.append(('dense',[dense],'dense',{'metric_type':'COSINE'}))
            if sparse: routes.append(('bm25',[sparse],'sparse',{'metric_type':'IP'}))
            entities, scores, contributions = {}, {}, {}
            for name, data, field, params in routes:
                diagnostics['stage']='search_' + name
                route=diagnostics['routes'][name]
                route.update(status='started',anns_field=field,metric=params['metric_type'])
                try:
                    hits=self.client.search(self.collection,data=data,anns_field=field,search_params=params,
                                            filter=expr or '',limit=top_n,output_fields=SCALAR_FIELDS+['dense'],
                                            timeout=remaining_budget())[0]
                    for rank,hit in enumerate(hits,1):
                        entity=hit['entity']
                        chunk_id=entity.get('chunk_id',hit.get('id'))
                        if chunk_id is None: raise ValueError('recall_result_missing_chunk_id')
                        candidate={'chunk_id':chunk_id,'doc_id':entity.get('doc_id'),
                                   'rank':rank,'score':float(hit['distance'])}
                        route['candidates'].append(candidate)
                        entities.setdefault(chunk_id,{**entity,'chunk_id':chunk_id})
                        scores[chunk_id]=scores.get(chunk_id,0.0)+1.0/(rrf_k+rank)
                        contributions.setdefault(chunk_id,[]).append({'route':name,**candidate})
                    route['status']='success' if hits else 'empty'
                except Exception as exc:
                    route.update(status='failed',failure_type=type(exc).__name__)
                    raise
            diagnostics['stage']='rrf_fusion'
            # Python's stable sort preserves first-seen order for equal RRF scores.
            ordered=sorted(scores,key=lambda key:-scores[key])[:top_n]
            diagnostics['fusion'].update(status='success' if ordered else 'empty',
                results=[{'chunk_id':key,'rank':rank,'rrf_score':scores[key],
                          'contributions':contributions[key]} for rank,key in enumerate(ordered,1)])
            diagnostics['stage']='completed'
            return {'fused':[{**entities[key],'rrf_score':scores[key]} for key in ordered],
                    'dense_hits':len(diagnostics['routes']['dense']['candidates']),
                    'bm25_hits':len(diagnostics['routes']['bm25']['candidates']),
                    'recall_diagnostics':diagnostics}
        except Exception as exc:
            diagnostics['failure_type']=type(exc).__name__
            raise HybridSearchError(diagnostics) from exc

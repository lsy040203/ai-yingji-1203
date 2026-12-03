"""Client-side BM25 encoder producing sparse vectors for Milvus.

Documents are encoded with full BM25 term weights; queries are encoded as
term-presence vectors, so inner product (IP) equals the BM25 score. The fitted
vocabulary is saved next to the chunks so ingest and query use identical ids.
The same encoder doubles as an in-memory BM25 index when Milvus is unavailable.
"""
from __future__ import annotations

from app.observability.runtime import traced

import json
import math
import re
from collections import Counter
from pathlib import Path

import jieba

jieba.setLogLevel(60)

TOKEN_RE = re.compile(r"[一-鿿A-Za-z0-9]")
STOPWORDS = set("的 了 和 与 及 或 等 对 在 为 是 由 其 应 应当 并 按照 根据 有关 进行 以及 关于 本 该 各 之 中 上 下 第".split())


def tokenize(text: str) -> list[str]:
    tokens = []
    for tok in jieba.cut_for_search(text.lower()):
        tok = tok.strip()
        if tok and tok not in STOPWORDS and TOKEN_RE.search(tok):
            tokens.append(tok)
    return tokens


class BM25Encoder:
    def __init__(self, k1: float = 1.2, b: float = 0.75):
        self.k1, self.b = k1, b
        self.vocab: dict[str, int] = {}
        self.idf: dict[str, float] = {}
        self.avgdl = 0.0
        self._docs: list[Counter] = []
        self._lens: list[int] = []

    @traced('rag.bm25.BM25Encoder.fit', '训练稀疏检索词表')
    def fit(self, texts: list[str]) -> "BM25Encoder":
        self._docs = [Counter(tokenize(t)) for t in texts]
        self._lens = [sum(c.values()) for c in self._docs]
        n = len(self._docs)
        self.avgdl = sum(self._lens) / max(1, n)
        df = Counter(term for doc in self._docs for term in doc)
        self.vocab = {term: i for i, term in enumerate(sorted(df))}
        self._terms = {i: t for t, i in self.vocab.items()}
        self.idf = {term: math.log(1 + (n - d + 0.5) / (d + 0.5)) for term, d in df.items()}
        return self

    def _weights(self, counts: Counter, length: int) -> dict[int, float]:
        out = {}
        for term, tf in counts.items():
            if term in self.vocab:
                denom = tf + self.k1 * (1 - self.b + self.b * length / max(self.avgdl, 1e-9))
                out[self.vocab[term]] = self.idf[term] * tf * (self.k1 + 1) / denom
        return out

    @traced('rag.bm25.BM25Encoder.encode_documents', '编码离线文档稀疏向量')
    def encode_documents(self, texts: list[str]) -> list[dict[int, float]]:
        out = []
        for text in texts:
            counts = Counter(tokenize(text))
            out.append(self._weights(counts, sum(counts.values())))
        return out

    def query_weights(self, text: str, generic: set[str] | frozenset[str] = frozenset(), generic_weight: float = 0.3) -> dict[str, float]:
        """Distinct query terms; generic question words ("如何", "规定") are down-weighted."""
        return {t: (generic_weight if t in generic else 1.0) for t in set(tokenize(text)) if t in self.vocab}

    @traced('rag.bm25.BM25Encoder.encode_query', '编码问题稀疏向量')
    def encode_query(self, text: str, generic: set[str] | frozenset[str] = frozenset()) -> dict[int, float]:
        return {self.vocab[t]: w for t, w in self.query_weights(text, generic).items()}

    @traced('rag.bm25.BM25Encoder.search', '执行本地稀疏检索')
    def search(self, query: str, top_k: int, generic: set[str] | frozenset[str] = frozenset()) -> list[tuple[int, float]]:
        """In-memory BM25 over the fitted corpus: [(doc_index, score)]."""
        q = self.query_weights(query, generic)
        scored = []
        for i, (counts, length) in enumerate(zip(self._docs, self._lens)):
            weights = self._weights(Counter({t: counts[t] for t in q if t in counts}), length)
            score = sum(w * q[self._terms[idx]] for idx, w in weights.items())
            if score > 0:
                scored.append((i, score))
        return sorted(scored, key=lambda x: x[1], reverse=True)[:top_k]

    @traced('rag.bm25.BM25Encoder.save', '保存稀疏检索索引')
    def save(self, path: Path) -> None:
        path.write_text(json.dumps({"k1": self.k1, "b": self.b, "avgdl": self.avgdl, "vocab": self.vocab, "idf": self.idf},
                                   ensure_ascii=False), encoding="utf-8")

    @classmethod
    @traced('rag.bm25.BM25Encoder.load', '加载稀疏检索索引')
    def load(cls, path: Path, corpus: list[str] | None = None) -> "BM25Encoder":
        data = json.loads(path.read_text(encoding="utf-8"))
        enc = cls(data["k1"], data["b"])
        enc.avgdl, enc.vocab, enc.idf = data["avgdl"], data["vocab"], data["idf"]
        enc._terms = {i: t for t, i in enc.vocab.items()}
        if corpus is not None:  # enable in-memory search for the BM25 fallback path
            enc._docs = [Counter(tokenize(t)) for t in corpus]
            enc._lens = [sum(c.values()) for c in enc._docs]
        return enc

#!/usr/bin/env python3
"""Chunk, embed and index the regulation documents.

Steps:
  1. Read data/regulations/catalog.yaml; skip documents whose status is 废止.
  2. Chunk each document (app/rag/chunker.py) -> data/regulations/chunks.jsonl
  3. Fit the BM25 encoder on the chunks      -> data/regulations/bm25.json
  4. Embed chunks and (re)create the Milvus collection (RAG_MILVUS_URI / RAG_COLLECTION)

Steps 1-3 need no network; --chunks-only stops there (the BM25 fallback path
then already works). The existing VECTOR_STORE_URI collection is never touched.

--report 是抽检报告：每份文件的切分数、引用路径样例（"第X章 第X条"）、
超长块、缺引用路径的块，以及 Milvus 行数与切分数是否一致。切分参数（max_chars/min_chars）
没有被这个脚本调整过：块长异常只报告，不改参数。

Usage:
  .venv/bin/python scripts/ingest_regulations.py [--chunks-only] [--report]
"""
from __future__ import annotations

# yingji-observe: bootstrap-begin
try:
    from ._observe_entry import install as _yingji_observe_install
except ImportError:
    from _observe_entry import install as _yingji_observe_install
_yingji_observe_install()
del _yingji_observe_install
# yingji-observe: bootstrap-end

import argparse
import json
import hashlib
import os
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.infra.llm import LLMClient  # noqa: E402
from app.infra.settings import ROOT, get_settings  # noqa: E402
from app.rag.bm25 import BM25Encoder  # noqa: E402
from app.rag.chunker import chunk_document  # noqa: E402
from app.rag.store import RegulationStore  # noqa: E402

RAW_DIR = ROOT / "data/raw/rag_documents"
MAX_CHARS = 600          # chunker 默认值，报告里用来判超长块
SPOT_CHECKS = 5          # 每份文件抽检的引用路径条数


from app.observability.runtime import traced

@traced('scripts.ingest_regulations.build_chunks', '构建待导入法规分块')
def build_chunks(data_dir: Path) -> list[dict]:
    catalog = yaml.safe_load((data_dir / "catalog.yaml").read_text(encoding="utf-8"))
    chunks = []
    for doc in catalog["documents"]:
        if doc.get("status") == "废止":
            print(f"skip (废止) {doc['doc_id']}")
            continue
        meta = {k: v for k, v in doc.items() if k != "file"}
        doc_chunks = chunk_document((RAW_DIR / doc["file"]).read_text(encoding="utf-8"), meta)
        print(f"{doc['doc_id']:18s} {len(doc_chunks):3d} chunks  {doc['title'][:30]}")
        for c in doc_chunks:
            row = c.to_dict()
            row["embed_text"] = c.embed_text()
            chunks.append(row)
    return chunks


def _repeated_table_headers(rows: list[dict]) -> set[str]:
    """找出被切分器重复拼进多个块的表头行（app/rag/chunker.py 的 _split_long 会在
    每个附表分块前重复一次表头行，方便模型知道列名）。

    块长口径要按"正文"算：附表块的正文 = 去掉这个重复表头后的部分。否则一份带表格的
    标准会被固定多报 max_chars 以内的超长块（实测化工园区导则的附表块最长 633 字，
    其中 28 字是重复表头），把真正的超长块淹掉。切分参数本身不动。
    """
    seen: dict[str, int] = {}
    for row in rows:
        for line in row["text"].split("\n"):
            if " | " in line:
                seen[line] = seen.get(line, 0) + 1
    return {line for line, n in seen.items() if n > 1}


def _body_len(text: str, headers: set[str]) -> int:
    lines = text.split("\n")
    if len(lines) > 1 and lines[0] in headers:
        return len(text) - len(lines[0]) - 1
    return len(text)


def check_chunks(chunks: list[dict]) -> list[str]:
    """结构性问题（会直接影响引用正确性），返回问题列表。"""
    problems: list[str] = []
    by_doc: dict[str, list[dict]] = defaultdict(list)
    for c in chunks:
        by_doc[c["doc_id"]].append(c)
    for doc_id, rows in by_doc.items():
        structure = (rows[0].get("metadata") or {}).get("structure")
        missing = [r["chunk_id"] for r in rows if not r["citation"]]
        if structure == "article":
            # article 结构的文件里，正文块必须带"第X条"；只有文件头的公布/修正说明块允许没有
            head_note = [cid for cid in missing if cid.endswith("#0000")]
            if len(missing) > len(head_note):
                problems.append(f"{doc_id}: {len(missing) - len(head_note)} 个块没有引用路径（章节/条号）")
            if not any("条" in r["citation"] for r in rows):
                problems.append(f"{doc_id}: 没有任何块带“第X条”，切分可能整份失效")
        headers = _repeated_table_headers(rows)
        over = [(r["chunk_id"], _body_len(r["text"], headers)) for r in rows
                if _body_len(r["text"], headers) > MAX_CHARS]
        if over:
            problems.append(f"{doc_id}: {len(over)} 个块超过 {MAX_CHARS} 字（{over[:3]}）")
        dup = [cite for cite, n in Counter(r["citation"] for r in rows if r["citation"]).items() if n > 1]
        if dup and structure == "article":
            # 长条款会被 _split_long 拆成多块，引用路径相同是正常的；只提示，不算问题
            print(f"  note  {doc_id}: {len(dup)} 条引用路径对应多个块（长条款拆分，MMR 按 (doc, 条) 去重）")
    return problems


def report(chunks: list[dict], milvus_rows: int | None = None, spot: int = SPOT_CHECKS) -> int:
    """抽检报告：切分数、引用路径样例、异常；有问题返回 1。"""
    print("\n===== 切分抽检报告 =====")
    by_doc: dict[str, list[dict]] = defaultdict(list)
    for c in chunks:
        by_doc[c["doc_id"]].append(c)
    print(f"总切分数 {len(chunks)}；文件数 {len(by_doc)}"
          + (f"；Milvus 行数 {milvus_rows}" if milvus_rows is not None else ""))
    for doc_id, rows in sorted(by_doc.items()):
        title = (rows[0].get("metadata") or {}).get("title", "")
        articles = {r["article_no"] for r in rows if r["article_no"]}
        chapters = {r["chapter"] for r in rows if r["chapter"]}
        print(f"\n{doc_id:18s} 切分 {len(rows):4d} | 条 {len(articles):4d} | 章 {len(chapters):3d} | {title}")
        step = max(1, len(rows) // spot)
        for row in rows[::step][:spot]:
            print(f"    {row['chunk_id']}  [{row['citation'] or '（无引用路径）'}]  {row['text'][:52].replace(chr(10), ' / ')}")
    problems = check_chunks(chunks)
    if milvus_rows is not None and milvus_rows != len(chunks):
        problems.append(f"Milvus 行数 {milvus_rows} 与切分数 {len(chunks)} 不一致")
    for p in problems:
        print(f"  PROBLEM {p}")
    print("抽检通过：切分数与入库行数一致，每份文件都能给出条款引用路径" if not problems
          else f"抽检发现 {len(problems)} 个问题")
    return 1 if problems else 0


def to_row(chunk: dict, dense: list[float], sparse: dict[int, float]) -> dict:
    m = chunk["metadata"]
    return {
        "chunk_id": chunk["chunk_id"], "doc_id": chunk["doc_id"], "title": m.get("title") or "",
        "doc_no": m.get("doc_no") or "", "issuer": m.get("issuer") or "", "level": m.get("level") or "",
        "year": int(m.get("year") or 0), "effective_date": m.get("effective_date") or "", "status": m.get("status") or "",
        "part": chunk["part"][:256], "chapter": chunk["chapter"][:128], "section": chunk["section"][:256],
        "article_no": chunk["article_no"], "citation": chunk["citation"][:512], "text": chunk["text"],
        "text_hash": chunk["text_hash"], "tenant_scope": m.get("tenant_scope") or "public",
        "dense": dense, "sparse": sparse,
    }


@traced('scripts.ingest_regulations.main', '导入法规索引入口')
def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--chunks-only", action="store_true", help="write chunks.jsonl and bm25.json, skip embeddings/Milvus")
    parser.add_argument("--report", action="store_true", help="打印切分抽检报告（切分数、引用路径、超长块）")
    args = parser.parse_args()
    settings = get_settings()
    data_dir = settings.regulations_dir
    # A partially rebuilt index must never retain a manifest claiming a matched vector generation.
    (data_dir / "index-manifest.json").unlink(missing_ok=True)

    chunks = build_chunks(data_dir)
    with (data_dir / "chunks.jsonl").open("w", encoding="utf-8") as fh:
        for c in chunks:
            fh.write(json.dumps(c, ensure_ascii=False) + "\n")
    encoder = BM25Encoder().fit([c["embed_text"] for c in chunks])
    encoder.save(data_dir / "bm25.json")
    print(f"wrote {len(chunks)} chunks, BM25 vocab={len(encoder.vocab)} -> {data_dir}")
    if args.chunks_only:
        return report(chunks) if args.report else 0

    started = time.monotonic()
    dense = LLMClient(settings).embed([c["embed_text"] for c in chunks])
    print(f"embedded {len(dense)} chunks with {settings.embedding_model} (dim={len(dense[0])}) in {time.monotonic() - started:.1f}s")
    sparse = encoder.encode_documents([c["embed_text"] for c in chunks])

    Path(settings.milvus_uri).parent.mkdir(parents=True, exist_ok=True) if "://" not in settings.milvus_uri else None
    store = RegulationStore(settings)
    store.recreate(dim=len(dense[0]))
    count = store.insert([to_row(c, d, s) for c, d, s in zip(chunks, dense, sparse)])
    print(f"Milvus {settings.milvus_uri} collection={store.collection} rows={count} (expected {len(chunks)})")

    for probe in ["重大危险源的辨识和评估有什么要求", "监测预警系统巡查频次", "区域风险等级如何划分"]:
        result = store.hybrid_search(LLMClient(settings).embed([probe])[0], encoder.encode_query(probe), top_n=3, rrf_k=60)
        print(f"\n[probe] {probe}  dense={result['dense_hits']} bm25={result['bm25_hits']}")
        for hit in result["fused"]:
            print(f"  {hit['rrf_score']:.4f} 《{hit['title'][:24]}》{hit['citation'][:40]} | {hit['text'][:50]}")
    failed = count != len(chunks)
    if args.report and report(chunks, milvus_rows=count):
        failed = True
    if not failed:
        digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
        catalog = yaml.safe_load((data_dir/'catalog.yaml').read_text()) or {}
        manifest = {'chunks':digest(data_dir/'chunks.jsonl'), 'bm25_file':digest(data_dir/'bm25.json'),
                    'catalog':digest(data_dir/'catalog.yaml'), 'collection':store.collection,
                    'embedding_model':settings.embedding_model, 'embedding_dimension':len(dense[0]),
                    'embedding_endpoint_id':hashlib.sha256(settings.embedding_base_url.encode()).hexdigest(),
                    'sources':{doc['doc_id']:digest(RAW_DIR/doc['file']) for doc in catalog.get('documents',[])}}
        manifest['vector_version'] = hashlib.sha256(json.dumps(manifest,sort_keys=True).encode()).hexdigest()
        temporary = data_dir/'index-manifest.json.tmp'
        temporary.write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
        os.replace(temporary,data_dir/'index-manifest.json')
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

"""Build a separate local index from the packaged chunks without changing their IDs."""
from __future__ import annotations

import argparse
from dataclasses import replace
import gzip
import hashlib
import json
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.infra.llm import LLMClient
from app.infra.settings import get_settings
from app.rag.bm25 import BM25Encoder
from app.rag.store import RegulationStore
from scripts.ingest_regulations import to_row


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--prepare-only', action='store_true')
    args = parser.parse_args()
    source = ROOT / 'data/regulations_service_20261101'
    target = ROOT / 'data/regulations_siliconflow_local'
    target.mkdir(exist_ok=True)
    for name in ('chunks.jsonl', 'bm25.json', 'catalog.yaml'):
        destination = target / name
        if destination.exists() and destination.read_bytes() != (source / name).read_bytes():
            raise RuntimeError(f'Local index source differs: {name}')
        shutil.copyfile(source / name, destination)
    digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    source_hash = digest(target / 'chunks.jsonl')
    chunks = [json.loads(line) for line in (target / 'chunks.jsonl').read_text(encoding='utf-8').splitlines() if line]
    settings = replace(get_settings(), embedding_model='Qwen/Qwen3-Embedding-0.6B',
                       embedding_dimension=1024, embedding_batch=32, llm_timeout=60,
                       regulations_collection='regulations_siliconflow_local', regulations_dir=target)
    cache = ROOT / 'data/runtime/siliconflow-vectors.json.gz'
    cache.parent.mkdir(parents=True, exist_ok=True)
    vectors = []
    if cache.exists():
        with gzip.open(cache, 'rt', encoding='utf-8') as fh:
            saved = json.load(fh)
        if saved['source_hash'] != source_hash or saved['model'] != settings.embedding_model:
            raise RuntimeError('Embedding cache belongs to another corpus or model')
        vectors = saved['vectors']
    client = LLMClient(settings)
    while len(vectors) < len(chunks):
        batch = chunks[len(vectors):len(vectors) + 32]
        result = client.embed([row['embed_text'] for row in batch])
        if len(result) != len(batch) or any(len(v) != 1024 for v in result):
            raise RuntimeError('Unexpected embedding count or dimension')
        vectors.extend(result)
        temporary = cache.with_suffix('.tmp')
        with gzip.open(temporary, 'wt', encoding='utf-8') as fh:
            json.dump({'source_hash': source_hash, 'model': settings.embedding_model, 'vectors': vectors}, fh)
        temporary.replace(cache)
        print(f'Embedded {len(vectors)}/{len(chunks)} chunks', flush=True)
    if args.prepare_only:
        return
    store = RegulationStore(settings)
    if store.exists():
        raise RuntimeError('Target collection already exists; refusing to overwrite it')
    encoder = BM25Encoder.load(target / 'bm25.json')
    sparse = encoder.encode_documents([row['embed_text'] for row in chunks])
    store.recreate(dim=1024)
    count = store.insert([to_row(c, d, s) for c, d, s in zip(chunks, vectors, sparse)])
    if count != len(chunks):
        raise RuntimeError('Imported vector count mismatch')
    manifest = json.loads((source / 'index-manifest.json').read_text(encoding='utf-8'))
    manifest.update(collection=store.collection, embedding_model=settings.embedding_model,
                    embedding_dimension=1024, chunks=digest(target / 'chunks.jsonl'),
                    bm25_file=digest(target / 'bm25.json'), catalog=digest(target / 'catalog.yaml'),
                    embedding_endpoint_id=hashlib.sha256(settings.embedding_base_url.encode()).hexdigest())
    manifest.pop('vector_version', None)
    manifest['vector_version'] = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    (target / 'index-manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'Imported {count} vectors into {store.collection}', flush=True)


if __name__ == '__main__':
    main()

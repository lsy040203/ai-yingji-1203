"""Import the packaged vector rows into an absent Milvus collection. No model calls."""
# yingji-observe: bootstrap-begin
try:
    from ._observe_entry import install as _yingji_observe_install
except ImportError:
    from _observe_entry import install as _yingji_observe_install
_yingji_observe_install()
del _yingji_observe_install
# yingji-observe: bootstrap-end

from pathlib import Path
import gzip
import json
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

def restore(store, rows, meta):
    if len(rows) != meta['rows'] or len({r['chunk_id'] for r in rows}) != len(rows):
        raise ValueError('Invalid snapshot row count or duplicate IDs')
    if any(len(r['dense']) != meta['dimension'] for r in rows):
        raise ValueError('Vector dimension mismatch')
    if store.collection != meta['collection']:
        raise ValueError('Collection must match snapshot and index manifest')
    if store.exists():
        raise RuntimeError('Collection already exists; no data was overwritten')
    store.recreate(meta['dimension'])
    for row in rows:
        row['sparse'] = {int(k):float(v) for k,v in row['sparse'].items()}
    count = store.insert(rows)
    if count != len(rows):
        raise RuntimeError('Imported row count mismatch')
    return count

def main():
    from app.infra.settings import get_settings, ROOT
    from app.rag.store import RegulationStore
    settings=get_settings()
    meta=json.loads((ROOT/'database/snapshot.json').read_text())
    if settings.embedding_model != meta['embedding_model'] or settings.embedding_dimension != meta['dimension']:
        raise ValueError('Configure the same embedding model and dimension as the snapshot')
    with gzip.open(ROOT/'database/regulations-vectors.jsonl.gz','rt',encoding='utf-8') as f:
        rows=[json.loads(line) for line in f if line.strip()]
    print('Imported vector rows:',restore(RegulationStore(settings),rows,meta))

if __name__=='__main__':
    main()

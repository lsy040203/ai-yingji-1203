#!/usr/bin/env python3
"""Apply `db/ops_schema.sql` to the operations database (`yingji_ops`).

The database and the runtime account `yingji_ops_rw` are provisioned by the operator
(see db/bootstrap.sql); this script never creates them.
It only applies the idempotent DDL and prints a summary + `store.health()`.

Usage:
    .venv/bin/python scripts/init_ops_db.py           # apply the schema (idempotent)
    .venv/bin/python scripts/init_ops_db.py --check   # read-only: connectivity + tables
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
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.ops_store import SCHEMA_PATH, OpsStore, OpsStoreError, schema_tables  # noqa: E402


from app.observability.runtime import traced

def _tables(store: OpsStore) -> list[tuple[str, int]]:
    """(table name, row count) for every table present in the ops database."""
    rows = store.execute("SHOW TABLES", fetch=True)
    names = [str(next(iter(row.values()))) for row in rows or ()]
    summary: list[tuple[str, int]] = []
    for name in names:
        count = store.execute(f"SELECT COUNT(*) AS n FROM `{name}`", fetch=True)
        summary.append((name, int(count[0]["n"]) if count else 0))
    return summary


def _print_tables(store: OpsStore) -> list[str]:
    summary = _tables(store)
    print(f"tables       : {len(summary)}")
    for name, count in summary:
        print(f"  - {name:22s} {count:>8d} rows")
    return [name for name, _ in summary]


@traced('scripts.init_ops_db.main', '初始化运维数据库入口')
def main() -> int:
    parser = argparse.ArgumentParser(
        description="Apply the ops database schema to yingji_ops (never creates db/account)."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="只读检查：连接 + 表是否存在 + health()，不执行任何写入",
    )
    args = parser.parse_args()

    store = OpsStore()
    expected = schema_tables()
    health = store.health()

    print(f"schema file  : {SCHEMA_PATH}")
    print(f"target       : {store.connect_kwargs['host']}:{store.connect_kwargs['port']}"
          f"/{store.connect_kwargs['database']} (user={store.connect_kwargs['user']})")

    if not store.available:
        print(f"config       : MISSING - {health['error']}")
        return 2

    if args.check:
        if not health["available"]:
            print(f"connectivity : FAILED - {health['error']}")
            return 1
        print("connectivity : OK")
        present = _print_tables(store)
        missing = [name for name in expected if name not in present]
        if missing:
            print(f"schema       : NOT APPLIED (missing: {', '.join(missing)})")
            print("hint         : run without --check to apply db/ops_schema.sql")
            return 1
        print("schema       : applied")
        print(f"health       : {health}")
        return 0

    try:
        applied = store.ensure_schema()
    except OpsStoreError as exc:
        print(f"apply        : FAILED - {exc}")
        return 1
    print(f"apply        : {applied} DDL statements applied (idempotent)")

    present = _print_tables(store)
    missing = [name for name in expected if name not in present]
    if missing:
        print(f"ERROR        : missing tables after apply: {', '.join(missing)}")
        return 1

    print(f"health       : {store.health()}")
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())

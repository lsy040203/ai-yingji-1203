#!/usr/bin/env python3
"""运维数据备份。

一份备份包（默认 `backups/<YYYYmmdd-HHMMSS>/`）包含四样东西，正好对应备份清单：

| 内容 | 备份方式 | 为什么 |
| 运维库 `yingji_ops` | `ops/schema.sql`（`SHOW CREATE TABLE`）+ `ops/rows/<表>.jsonl`（逐行 JSON）+ `ops/tables.json`（列、行数、指纹） | 不依赖 `mysqldump` 二进制（部署机上可能没有，版本也可能不匹配）；行数据用 JSON 存，还原时由 pymysql 负责转义，**不拼 SQL 字符串**——问题原文里有引号/换行也不会坏 |
| `data/milvus/yingji.db` | `files/milvus.tar.gz` | 法规向量库（Milvus Lite 是一个目录） |
| `config/` | `files/config.tar.gz` | 模型路由、RAG 参数等运行配置 |
| `skills/` | `files/skills.tar.gz` | 技能与指标定义（metrics.yaml 等） |
| `data/regulations/` | `files/regulations.tar.gz` | **超出备份清单但空环境还原必需**：`app/rag/service.py` 启动时要读 `chunks.jsonl` + `bm25.json`，只还原 Milvus 文件起不来 |

`MANIFEST.json` 记录时间、主机、库名、每张表的行数与指纹、每个文件的 sha256，还原脚本
（`scripts/restore_ops.py`）用它对账。

Usage:
  .venv/bin/python scripts/backup_ops.py                          # 全量，写到 backups/<时间戳>/
  .venv/bin/python scripts/backup_ops.py --out backups/manual-1   # 指定目录
  .venv/bin/python scripts/backup_ops.py --skip-files             # 只备份运维库
  .venv/bin/python scripts/backup_ops.py --keep 14                # 备份后只保留最近 14 份

退出码：0 成功；1 备份失败（运维库不可读/写盘错误）；2 参数错误。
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
import base64
import datetime as dt
import hashlib
import json
import logging
import os
import platform
import shutil
import socket
import sys
import tarfile
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import load_dotenv  # noqa: E402
from app.ops_store import OpsStore  # noqa: E402

LOGGER = logging.getLogger("yingji.backup")
ROOT = Path(__file__).resolve().parents[1]
BACKUP_ROOT = ROOT / "backups"
MANIFEST = "MANIFEST.json"
#: 备份包目录名格式（--keep 只认这种名字，不会误删别的目录）
STAMP_FORMAT = "%Y%m%d-%H%M%S"
#: 文件类备份：源路径 -> 包内 tar 名。存在的才备份，缺的在 MANIFEST 里记 missing。
FILE_TARGETS = [
    ("data/milvus/yingji.db", "files/milvus.tar.gz", "法规向量库（Milvus Lite 目录）"),
    ("config", "files/config.tar.gz", "模型路由与 RAG 参数"),
    ("skills", "files/skills.tar.gz", "技能与指标定义"),
    ("data/regulations", "files/regulations.tar.gz", "法规切分与 BM25（空环境还原必需）"),
]
BATCH = 500


# --------------------------------------------------------------- value codecs
from app.observability.runtime import traced

def encode(value: Any) -> Any:
    """把一行里的非 JSON 类型打上 `__type__` 标记（还原时原样还原）。"""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return {"__type__": "decimal", "value": str(value)}
    if isinstance(value, dt.datetime):
        return {"__type__": "datetime", "value": value.isoformat(sep=" ")}
    if isinstance(value, dt.date):
        return {"__type__": "date", "value": value.isoformat()}
    if isinstance(value, dt.timedelta):
        return {"__type__": "timedelta", "value": value.total_seconds()}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__type__": "bytes", "value": base64.b64encode(bytes(value)).decode("ascii")}
    return {"__type__": "str", "value": str(value)}


def decode(value: Any) -> Any:
    """`encode()` 的逆操作。"""
    if not isinstance(value, dict) or "__type__" not in value:
        return value
    kind, raw = value["__type__"], value.get("value")
    if kind == "decimal":
        return Decimal(str(raw))
    if kind == "datetime":
        return dt.datetime.fromisoformat(str(raw))
    if kind == "date":
        return dt.date.fromisoformat(str(raw))
    if kind == "timedelta":
        return dt.timedelta(seconds=float(raw))
    if kind == "bytes":
        return base64.b64decode(str(raw))
    return raw


def canonical(row: dict[str, Any]) -> str:
    """一行的规范化字符串（指纹用）：键排序、值按 encode 后的形态，跨进程稳定。"""
    return json.dumps({k: encode(v) for k, v in sorted(row.items())}, ensure_ascii=False, sort_keys=True)


def fingerprint(rows: Iterable[dict[str, Any]]) -> str:
    digest = hashlib.md5()
    count = 0
    for row in rows:
        digest.update(canonical(row).encode("utf-8"))
        digest.update(b"\n")
        count += 1
    return f"{digest.hexdigest()}:{count}"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


# --------------------------------------------------------------------- backup
def table_list(store: OpsStore) -> list[str]:
    rows = store.execute("SHOW TABLES", fetch=True) or []
    return sorted(str(list(row.values())[0]) for row in rows)


def primary_key(store: OpsStore, table: str) -> list[str]:
    """主键列（决定导出顺序，让指纹和行序稳定）。没有主键就按全部列排序。"""
    rows = store.execute(
        "SELECT COLUMN_NAME, ORDINAL_POSITION FROM information_schema.KEY_COLUMN_USAGE "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND CONSTRAINT_NAME = 'PRIMARY' "
        "ORDER BY ORDINAL_POSITION", (store.database, table), fetch=True)
    keys = [str(r["COLUMN_NAME"]) for r in rows or []]
    if keys:
        return keys
    columns = store.execute(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
        "ORDER BY ORDINAL_POSITION", (store.database, table), fetch=True)
    return [str(r["COLUMN_NAME"]) for r in columns or []]


def dump_database(store: OpsStore, out_dir: Path) -> dict[str, Any]:
    """All InnoDB tables, including conversations, share one consistent snapshot."""
    import pymysql
    connection = store.connect()
    class Snapshot:
        database = store.database
        def execute(self, sql, params=(), *, fetch=False):
            with connection.cursor(pymysql.cursors.DictCursor) as cursor:
                cursor.execute(sql, params)
                return cursor.fetchall() if fetch else cursor.rowcount
    try:
        with connection.cursor() as cursor:
            cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        return _dump_database_snapshot(Snapshot(), out_dir)
    finally:
        connection.rollback()
        connection.close()


def _dump_database_snapshot(store: OpsStore, out_dir: Path) -> dict[str, Any]:
    """导出整个运维库：DDL + 逐行 JSONL + 行数/指纹。"""
    ops_dir = out_dir / "ops"
    rows_dir = ops_dir / "rows"
    rows_dir.mkdir(parents=True, exist_ok=True)
    tables: dict[str, Any] = {}
    ddl_lines: list[str] = [
        f"-- {store.database} 结构备份（scripts/backup_ops.py，{time.strftime('%Y-%m-%d %H:%M:%S')}）",
        "-- 只有 DROP + CREATE，没有 CREATE DATABASE / USE：还原到别的库名由 restore_ops.py 控制。",
        ""]
    for table in table_list(store):
        create = store.execute(f"SHOW CREATE TABLE `{table}`", fetch=True)
        ddl = str((create or [{}])[0].get("Create Table") or "").strip()
        keys = primary_key(store, table)
        order = ", ".join(f"`{k}`" for k in keys) if keys else "1"
        rows = store.execute(f"SELECT * FROM `{table}` ORDER BY {order}", fetch=True) or []
        target = rows_dir / f"{table}.jsonl"
        with target.open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps({k: encode(v) for k, v in row.items()}, ensure_ascii=False) + "\n")
        columns = list(rows[0].keys()) if rows else [
            str(r["COLUMN_NAME"]) for r in store.execute(
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s "
                "AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION", (store.database, table), fetch=True) or []]
        tables[table] = {"columns": columns, "primary_key": keys, "rows": len(rows),
                         "fingerprint": fingerprint(rows), "file": f"ops/rows/{table}.jsonl",
                         "sha256": sha256_file(target), "bytes": target.stat().st_size,
                         # 还原时直接用这条 DDL（单条语句），不必去解析 schema.sql
                         "ddl": ddl}
        ddl_lines += [f"DROP TABLE IF EXISTS `{table}`;", ddl + ";", ""]
    (ops_dir / "schema.sql").write_text("\n".join(ddl_lines), encoding="utf-8")
    (ops_dir / "tables.json").write_text(json.dumps(tables, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"database": store.database, "tables": tables}


def dump_files(out_dir: Path) -> dict[str, Any]:
    """把 milvus / config / skills / regulations 打成 tar.gz，返回每个文件的元信息。"""
    files_dir = out_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, Any] = {}
    milvus_uri = os.getenv('RAG_MILVUS_URI') or str(ROOT / 'data/milvus/yingji.db')
    remote_vector = '://' in milvus_uri
    for source, archive, why in FILE_TARGETS:
        configured_source = source
        if archive == 'files/milvus.tar.gz':
            if remote_vector:
                continue  # An old local Lite directory is not a remote vector snapshot.
            configured_source = milvus_uri
        elif archive == 'files/regulations.tar.gz':
            configured_source = os.getenv('RAG_DATA_DIR') or source
        path = Path(configured_source)
        if not path.is_absolute(): path = ROOT / path
        if not path.exists():
            out[archive] = {"source": source, "configured_source": str(path), "why": why, "missing": True}
            LOGGER.warning("备份源缺失，跳过：%s（%s）", source, why)
            continue
        target = files_dir / Path(archive).name
        with tarfile.open(target, "w:gz") as tar:
            # arcname 用**仓库根的相对路径**（data/milvus/yingji.db、config、skills、
            # data/regulations）：还原时 `restore_ops.py files --into <仓库根>` 才能解回原位。
            # 只写 basename 的话会把 data/regulations 解成 ./regulations，服务找不到索引；
            # 写绝对路径则会把部署机的路径带进归档（也不该这么干）。
            tar.add(path, arcname=source)
        out[archive] = {"source": source, "configured_source": str(path), "why": why, "missing": False, "bytes": target.stat().st_size,
                        "sha256": sha256_file(target), "members": _count_members(target)}
    from app.agent.session_db import database_path
    import sqlite3
    source_db = database_path()
    if os.getenv('SESSION_STORAGE_BACKEND', 'mysql') == 'sqlite' and source_db.exists():
        files_dir.chmod(0o700)
        target = files_dir / 'sessions.sqlite3'
        descriptor = os.open(target, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(descriptor)
        target.chmod(0o600)
        with sqlite3.connect(f'file:{source_db}?mode=ro', uri=True) as source, sqlite3.connect(target) as destination:
            source.backup(destination)
        out['files/sessions.sqlite3'] = {'source': 'data/runtime/session.sqlite3', 'missing': False,
                                        'sha256': sha256_file(target), 'bytes': target.stat().st_size,
                                        'kind': 'sqlite'}
    return out


def _count_members(archive: Path) -> int:
    with tarfile.open(archive, "r:gz") as tar:
        return sum(1 for _ in tar.getmembers())


@traced('scripts.backup_ops.backup', '执行运维备份')
def backup(*, out: Path, skip_db: bool = False, skip_files: bool = False,
           keep: int = 0, store: OpsStore | None = None) -> dict[str, Any]:
    """做一份完整备份，返回 MANIFEST 内容（同时写到备份包里）。"""
    out.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "format": 1, "created_at": time.time(),
        "created_at_iso": time.strftime("%Y-%m-%d %H:%M:%S"),
        "host": socket.gethostname(), "platform": platform.platform(),
        "app_root": str(ROOT), "backup_dir": str(out),
    }
    if not skip_db:
        ops = store or OpsStore()
        health = ops.health()
        if not health.get("available"):
            raise RuntimeError(f"运维库 {ops.database} 不可读：{health.get('error')}")
        dump = dump_database(ops, out)
        manifest["ops"] = {**dump, "row_total": sum(t["rows"] for t in dump["tables"].values())}
    if not skip_files:
        manifest["files"] = dump_files(out)
    remote_vector = '://' in (os.getenv('RAG_MILVUS_URI') or '')
    local_vector = (manifest.get('files') or {}).get('files/milvus.tar.gz') or {}
    manifest['vector_backup'] = {
        'mode': 'remote' if remote_vector else 'local',
        'included': not remote_vector and bool(local_vector) and not local_vector.get('missing'),
        'reason': ('未包含远程 Milvus 向量快照；需按 deploy/milvus/backup-restore.md 独立备份三卷'
                   if remote_vector else '仅本地文件归档；一致性需要停止写入后备份'),
        'runbook': 'deploy/milvus/backup-restore.md',
    }
    (out / MANIFEST).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    manifest["pruned"] = prune(out.parent, keep) if keep else []
    return manifest


def prune(parent: Path, keep: int) -> list[str]:
    """只保留最近 `keep` 份（按目录名的时间戳），返回删掉的目录名。"""
    candidates = sorted((p for p in parent.iterdir()
                         if p.is_dir() and _is_stamp(p.name)), key=lambda p: p.name, reverse=True)
    removed = []
    for path in candidates[keep:]:
        shutil.rmtree(path)
        removed.append(path.name)
    return removed


def _is_stamp(name: str) -> bool:
    try:
        time.strptime(name, STAMP_FORMAT)
        return True
    except ValueError:
        return False


def render(manifest: dict[str, Any]) -> str:
    lines = [f"=== 备份完成：{manifest['backup_dir']} ===",
             f"时间   : {manifest['created_at_iso']}（主机 {manifest['host']}）"]
    if "ops" in manifest:
        ops = manifest["ops"]
        lines.append(f"运维库 : {ops['database']}，{len(ops['tables'])} 张表，共 {ops['row_total']} 行")
        for table, info in ops["tables"].items():
            lines.append(f"  {table:<20} {info['rows']:>7} 行  fingerprint={info['fingerprint'].split(':')[0][:12]}…")
    if "files" in manifest:
        lines.append("文件   :")
        for name, info in manifest["files"].items():
            if info.get("missing"):
                lines.append(f"  {name:<28} 缺失（源 {info['source']} 不存在）")
            elif info.get("kind") == "sqlite":
                lines.append(f"  {name:<28} {info['bytes'] / 1024:.1f} KiB  SQLite 快照  "
                             f"{info['source']}")
            else:
                lines.append(f"  {name:<28} {info['bytes'] / 1024:.1f} KiB  {info['members']} 个成员  "
                             f"{info['source']}（{info['why']}）")
    if manifest.get('vector_backup'):
        lines.append('向量覆盖: ' + manifest['vector_backup']['reason'])
    if manifest.get("pruned"):
        lines.append(f"清理   : 按 --keep 删除旧备份 {'、'.join(manifest['pruned'])}")
    return "\n".join(lines)


@traced('scripts.backup_ops.main', '运维数据备份入口')
def main() -> int:
    parser = argparse.ArgumentParser(description="运维数据备份（运维库 + milvus + config + skills）")
    parser.add_argument("--out", default="", help=f"备份目录，默认 {BACKUP_ROOT}/<YYYYmmdd-HHMMSS>")
    parser.add_argument("--skip-db", action="store_true", help="不备份运维库（只备份文件）")
    parser.add_argument("--skip-files", action="store_true", help="不备份文件（只备份运维库）")
    parser.add_argument("--keep", type=int, default=0, help="备份后只保留最近 N 份（0 = 不清理）")
    parser.add_argument("--json", default="", help="把 MANIFEST 另写到这个路径")
    args = parser.parse_args()

    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    out = Path(args.out) if args.out else BACKUP_ROOT / time.strftime(STAMP_FORMAT)
    try:
        manifest = backup(out=out, skip_db=args.skip_db, skip_files=args.skip_files, keep=max(0, args.keep))
    except Exception as exc:  # noqa: BLE001 - 备份失败必须以非零退出（cron 里要能看出来）
        print(f"备份失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(render(manifest))
    if args.json:
        Path(args.json).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"MANIFEST 已另写到 {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

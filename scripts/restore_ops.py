#!/usr/bin/env python3
"""运维数据还原 + 还原演习。

`scripts/backup_ops.py` 的逆操作，覆盖四样东西：运维库（MySQL）、
`data/milvus/yingji.db`、`config/`、`skills/`（备份包里还多一份 `data/regulations/`，
空环境还原时 RAG 服务需要它）。

三个子命令：

* `drill`（**推荐先跑**）：把备份包还原到另一个库名（默认 `<原库名>_restore_drill`），
  逐表比对行数与指纹，打印对照表，然后删掉演练库。这是还原验证动作，随时可重复。
* `db`：把运维库还原到指定库名。目标是**正在运行的运维库**时必须加 `--force`
  （会覆盖现有表），脚本会先打印将被覆盖的行数。
* `files`：把 `files/*.tar.gz` 解到指定目录（空环境还原时解到仓库根目录，覆盖
  `data/milvus/`、`config/`、`skills/`、`data/regulations/`）。

建库/删库需要 MySQL 的 `CREATE DATABASE` 权限，而运维库运行账号
（`yingji_ops_rw`，实测只有 `GRANT ALL PRIVILEGES ON yingji_ops.*`）没有这个权限，
所以用 `--admin-user/--admin-password`（或环境变量 `OPS_MYSQL_ADMIN_USER` /
`OPS_MYSQL_ADMIN_PASSWORD`）单独连一个管理账号；不建库、不删库时不需要。

Usage:
  # 1) 备份
  .venv/bin/python scripts/backup_ops.py
  # 2) 还原演习（建 scratch 库 → 还原 → 比行数/指纹 → 删 scratch 库）
  .venv/bin/python scripts/restore_ops.py drill --backup backups/20261008-205500 --admin-user root
  # 3) 空环境还原文件（先停服务）
  .venv/bin/python scripts/restore_ops.py files --backup backups/20261008-205500 --into .
  # 4) 就地还原运维库（危险，需要 --force）
  .venv/bin/python scripts/restore_ops.py db --backup backups/20261008-205500 \
      --into-database yingji_ops --force

退出码：0 成功（drill 要求全部表一致）；1 失败/不一致；2 参数错误。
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
import logging
import os
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import load_dotenv  # noqa: E402
from app.ops_store import OpsStore, OpsStoreError  # noqa: E402
from scripts.backup_ops import MANIFEST, BATCH, decode, fingerprint  # noqa: E402

LOGGER = logging.getLogger("yingji.restore")
ROOT = Path(__file__).resolve().parents[1]
DRILL_SUFFIX = "_restore_drill"


# ------------------------------------------------------------------- helpers
from app.observability.runtime import traced

def load_manifest(backup: Path) -> dict[str, Any]:
    path = Path(backup) / MANIFEST
    if not path.is_file():
        raise FileNotFoundError(f"{path} 不存在：这个目录不是 backup_ops.py 生成的备份包")
    return json.loads(path.read_text(encoding="utf-8"))


def read_rows(backup: Path, table: str) -> list[dict[str, Any]]:
    path = Path(backup) / "ops" / "rows" / f"{table}.jsonl"
    rows = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                rows.append({k: decode(v) for k, v in json.loads(line).items()})
    return rows


def admin_connect(*, host: str, port: int, user: str, password: str, database: str | None = None):
    """管理账号连接（建库/删库用）。运维库运行账号没有 CREATE DATABASE 权限。"""
    import pymysql

    return pymysql.connect(host=host, port=port, user=user, password=password or "",
                           database=database, charset="utf8mb4", autocommit=True, connect_timeout=5)


def ops_credentials(store: OpsStore) -> dict[str, Any]:
    """运维库运行账号的连接参数（密码从 .env 读；settings 里注入的密码拿不到，
    那种情况下显式给 --admin-user/--admin-password）。"""
    kwargs = store.connect_kwargs
    return {"host": kwargs["host"], "port": kwargs["port"], "user": kwargs["user"],
            "password": os.getenv("OPS_MYSQL_PASSWORD", "")}


def admin_from_args(args: argparse.Namespace, store: OpsStore) -> dict[str, Any]:
    """建库/删库用的管理账号：命令行 > 环境变量 > 运维库账号（只有它能建库时才够用）。"""
    user = args.admin_user or os.getenv("OPS_MYSQL_ADMIN_USER", "")
    password = args.admin_password if args.admin_password is not None \
        else os.getenv("OPS_MYSQL_ADMIN_PASSWORD", "")
    if not user:
        raise RuntimeError("建库/删库需要管理员账号：给 --admin-user/--admin-password，"
                           "或设置 OPS_MYSQL_ADMIN_USER / OPS_MYSQL_ADMIN_PASSWORD"
                           "（运维库运行账号实测只有 yingji_ops.* 的权限，建不了库）")
    kwargs = store.connect_kwargs
    return {"host": kwargs["host"], "port": kwargs["port"], "user": user, "password": password}


def create_database(conn_kwargs: dict[str, Any], name: str) -> None:
    with admin_connect(**conn_kwargs) as conn, conn.cursor() as cursor:
        cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{name}` DEFAULT CHARSET utf8mb4 "
                       f"COLLATE utf8mb4_general_ci")


def drop_database(conn_kwargs: dict[str, Any], name: str) -> None:
    with admin_connect(**conn_kwargs) as conn, conn.cursor() as cursor:
        cursor.execute(f"DROP DATABASE IF EXISTS `{name}`")


def table_counts(store: OpsStore) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in store.execute("SHOW TABLES", fetch=True) or []:
        table = str(list(row.values())[0])
        counts[table] = int((store.execute(f"SELECT COUNT(*) AS n FROM `{table}`", fetch=True)
                             or [{}])[0].get("n") or 0)
    return counts


@traced('scripts.restore_ops.restore_database', '恢复运维数据库')
def restore_database(backup: Path, manifest: dict[str, Any], *, host: str, port: int, user: str,
                     password: str, database: str, create: bool = False) -> dict[str, Any]:
    """还原运维库：先按 schema.sql 建表（DROP 已有同名表），再分批插入行。"""
    import pymysql

    if create:
        conn_kwargs = {"host": host, "port": port, "user": user, "password": password}
        create_database(conn_kwargs, database)

    connection = pymysql.connect(host=host, port=port, user=user, password=password or "",
                                 database=database, charset="utf8mb4", autocommit=True, connect_timeout=5)
    restored: dict[str, int] = {}
    try:
        with connection.cursor() as cursor:
            # Serialize destructive restore against the live runtime owner.
            import hashlib
            lock_name = 'yingji-runtime-' + hashlib.sha256(database.encode()).hexdigest()[:40]
            cursor.execute('SELECT GET_LOCK(%s,0)', (lock_name,))
            if cursor.fetchone()[0] != 1:
                raise RuntimeError('请先停止服务再恢复MySQL会话库')
            # 每张表先 DROP 再按备份里的 DDL 建；DDL 直接来自 SHOW CREATE TABLE（单条语句），
            # 不去解析 schema.sql——问题原文/注释里出现分号也不会把语句切坏。
            for table, info in manifest["ops"]["tables"].items():
                cursor.execute(f"DROP TABLE IF EXISTS `{table}`")
                cursor.execute(info["ddl"])
        for table, info in manifest["ops"]["tables"].items():
            rows = read_rows(backup, table)
            columns = info["columns"]
            if rows:
                placeholders = ", ".join(["%s"] * len(columns))
                sql = (f"INSERT INTO `{table}` ({', '.join(f'`{c}`' for c in columns)}) "
                       f"VALUES ({placeholders})")
                with connection.cursor() as cursor:
                    for start in range(0, len(rows), BATCH):
                        chunk = [tuple(row.get(column) for column in columns)
                                 for row in rows[start:start + BATCH]]
                        cursor.executemany(sql, chunk)
            restored[table] = len(rows)
    finally:
        connection.close()
    return restored


def verify(backup: Path, manifest: dict[str, Any], *, host: str, port: int, user: str,
           password: str, database: str) -> list[dict[str, Any]]:
    """逐表比对：备份清单里的行数/指纹 vs 还原后的实际值。"""
    import pymysql

    connection = pymysql.connect(host=host, port=port, user=user, password=password or "",
                                 database=database, charset="utf8mb4", autocommit=True,
                                 connect_timeout=5, cursorclass=pymysql.cursors.DictCursor)
    rows_out: list[dict[str, Any]] = []
    try:
        for table, info in manifest["ops"]["tables"].items():
            keys = info.get("primary_key") or info["columns"]
            order = ", ".join(f"`{k}`" for k in keys) if keys else "1"
            with connection.cursor() as cursor:
                cursor.execute(f"SELECT * FROM `{table}` ORDER BY {order}")
                rows = [dict(r) for r in cursor.fetchall() or []]
            actual = fingerprint(rows)
            expected = info["fingerprint"]
            rows_out.append({"table": table, "expected_rows": info["rows"], "actual_rows": len(rows),
                             "expected_fingerprint": expected.split(":")[0][:12],
                             "actual_fingerprint": actual.split(":")[0][:12],
                             "rows_ok": info["rows"] == len(rows),
                             "content_ok": expected == actual})
    finally:
        connection.close()
    return rows_out


@traced('scripts.restore_ops.restore_files', '恢复备份文件')
def restore_files(backup: Path, manifest: dict[str, Any], into: Path) -> list[dict[str, Any]]:
    """解压 files/*.tar.gz 到 `into`（默认仓库根目录）。"""
    into = Path(into)
    into.mkdir(parents=True, exist_ok=True)
    done = []
    for name, info in (manifest.get("files") or {}).items():
        archive = Path(backup) / "files" / Path(name).name
        if info.get("missing") or not archive.is_file():
            done.append({"archive": name, "skipped": True, "reason": info.get("why") or "备份时缺失"})
            continue
        if info.get('kind') == 'sqlite':
            import fcntl
            import sqlite3
            from scripts.backup_ops import sha256_file
            if sha256_file(archive) != info['sha256']:
                raise RuntimeError('会话备份校验失败')
            target = into / 'data/runtime/session.sqlite3'
            target.parent.mkdir(parents=True, exist_ok=True)
            target.parent.chmod(0o700)
            for private_path in (target, Path(str(target) + '.lock')):
                descriptor = os.open(private_path, os.O_CREAT | os.O_RDWR, 0o600)
                os.close(descriptor)
                private_path.chmod(0o600)
            with open(str(target) + '.lock', 'a+') as owner:
                try: fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc: raise RuntimeError('请先停止服务再恢复会话库') from exc
                with sqlite3.connect(f'file:{archive}?mode=ro', uri=True) as source, sqlite3.connect(target) as destination:
                    source.backup(destination)
            done.append({'archive': name, 'skipped': False, 'into': str(into), 'source': info['source']})
            continue
        with tarfile.open(archive, "r:gz") as tar:
            # filter="data"：拒绝绝对路径/设备文件等（备份包由本仓库 backup_ops.py 生成，
            # 这里只是把"解压不可信归档"的口子提前堵上）
            tar.extractall(into, filter="data")
        done.append({"archive": name, "skipped": False, "into": str(into), "source": info["source"]})
    return done


def render_compare(rows: list[dict[str, Any]], *, database: str) -> str:
    lines = [f"=== 还原对账：{database} ===",
             f"{'表':<20}{'备份行数':>10}{'还原行数':>10}  指纹一致  结论"]
    ok = True
    for row in rows:
        good = row["rows_ok"] and row["content_ok"]
        ok = ok and good
        lines.append(f"{row['table']:<20}{row['expected_rows']:>10}{row['actual_rows']:>10}  "
                     f"{'是' if row['content_ok'] else '否':<8}  "
                     f"{'一致' if good else '不一致（行数 ' + ('OK' if row['rows_ok'] else 'NG') + '）'}")
    lines.append(f"结论：{'全部一致' if ok else '存在不一致，需要人工检查'}")
    return "\n".join(lines)


# ----------------------------------------------------------------------- CLI
@traced('scripts.restore_ops.cmd_drill', '执行恢复演练')
def cmd_drill(args: argparse.Namespace) -> int:
    backup = Path(args.backup)
    manifest = load_manifest(backup)
    source_db = ((manifest.get("ops") or {}).get("database")) or ""
    if not source_db:
        print("备份包里没有运维库（--skip-db 的包不能做还原演习）", file=sys.stderr)
        return 2
    store = OpsStore()
    scratch = args.scratch_name or f"{source_db}{DRILL_SUFFIX}"
    conn_kwargs = admin_from_args(args, store)
    print(f"备份包   : {backup}（{manifest['created_at_iso']}，源库 {source_db}，"
          f"{manifest['ops']['row_total']} 行）")
    print(f"演练库   : {scratch}（管理账号 {conn_kwargs['user']}@{conn_kwargs['host']}）")
    try:
        drop_database(conn_kwargs, scratch)          # 上次演练残留先清掉
        create_database(conn_kwargs, scratch)
        print("建库     : ok")
        started = time.monotonic()
        restored = restore_database(backup, manifest, host=conn_kwargs["host"], port=conn_kwargs["port"],
                                    user=conn_kwargs["user"], password=conn_kwargs["password"],
                                    database=scratch)
        print(f"还原     : ok（{sum(restored.values())} 行，{time.monotonic() - started:.1f}s）")
        rows = verify(backup, manifest, host=conn_kwargs["host"], port=conn_kwargs["port"],
                      user=conn_kwargs["user"], password=conn_kwargs["password"], database=scratch)
        print(render_compare(rows, database=scratch))
        if args.keep_scratch:
            print(f"（--keep-scratch：保留 {scratch}）")
        else:
            drop_database(conn_kwargs, scratch)
            print(f"清理     : 已删除演练库 {scratch}")
        return 0 if all(r["rows_ok"] and r["content_ok"] for r in rows) else 1
    except Exception as exc:  # noqa: BLE001
        print(f"还原演习失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        if not args.keep_scratch:
            try:
                drop_database(conn_kwargs, scratch)
                print(f"已清理演练库 {scratch}", file=sys.stderr)
            except Exception:  # noqa: BLE001
                pass
        return 1


def cmd_db(args: argparse.Namespace) -> int:
    backup = Path(args.backup)
    manifest = load_manifest(backup)
    source_db = ((manifest.get("ops") or {}).get("database")) or ""
    target = args.into_database or source_db
    store = OpsStore()
    live = store.database
    if target == live and not args.force:
        print(f"拒绝就地还原到正在使用的运维库 {live}：会覆盖备份之后写入的数据。"
              f"\n确认要还原就加 --force（先停服务），或者用 `drill` 子命令演练。", file=sys.stderr)
        return 2
    if target == live:
        print(f"警告：即将覆盖运维库 {live}（备份时间 {manifest['created_at_iso']}）。"
              f"当前行数：{table_counts(store)}")
    if args.create_database or args.admin_user:
        conn_kwargs = admin_from_args(args, store)
    else:
        conn_kwargs = ops_credentials(store)
    restored = restore_database(backup, manifest, host=conn_kwargs["host"], port=conn_kwargs["port"],
                                user=conn_kwargs["user"], password=conn_kwargs["password"],
                                database=target, create=args.create_database)
    print(f"还原完成：{target}，{sum(restored.values())} 行")
    for table, count in restored.items():
        print(f"  {table:<20} {count}")
    if args.verify:
        rows = verify(backup, manifest, host=conn_kwargs["host"], port=conn_kwargs["port"],
                      user=conn_kwargs["user"], password=conn_kwargs["password"], database=target)
        print(render_compare(rows, database=target))
        return 0 if all(r["rows_ok"] and r["content_ok"] for r in rows) else 1
    return 0


def cmd_files(args: argparse.Namespace) -> int:
    backup = Path(args.backup)
    manifest = load_manifest(backup)
    for row in restore_files(backup, manifest, Path(args.into)):
        if row.get("skipped"):
            print(f"跳过     : {row['archive']}（{row['reason']}）")
        else:
            print(f"已还原   : {row['archive']} → {row['into']}/{row['source']}")
    return 0


def cmd_drop(args: argparse.Namespace) -> int:
    store = OpsStore()
    conn_kwargs = admin_from_args(args, store)
    if not args.drop_database:
        print("--drop-database 需要库名", file=sys.stderr)
        return 2
    if args.drop_database == store.database:
        print(f"拒绝删除正在使用的运维库 {store.database}", file=sys.stderr)
        return 2
    drop_database(conn_kwargs, args.drop_database)
    print(f"已删除数据库 {args.drop_database}")
    return 0


@traced('scripts.restore_ops.main', '恢复运维备份入口')
def main() -> int:
    parser = argparse.ArgumentParser(description="运维数据还原与还原演习")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--admin-user", default="", help="建库/删库用的 MySQL 账号（也读 OPS_MYSQL_ADMIN_USER）")
        p.add_argument("--admin-password", default=None, help="管理账号密码（也读 OPS_MYSQL_ADMIN_PASSWORD）")

    drill = sub.add_parser("drill", help="还原到 scratch 库、逐表对账、然后删库（还原验证动作）")
    drill.add_argument("--backup", required=True)
    drill.add_argument("--scratch-name", default="", help=f"演练库名，默认 <源库名>{DRILL_SUFFIX}")
    drill.add_argument("--keep-scratch", action="store_true", help="保留演练库便于手工查看")
    common(drill)
    drill.set_defaults(func=cmd_drill)

    db = sub.add_parser("db", help="还原运维库到指定库名")
    db.add_argument("--backup", required=True)
    db.add_argument("--into-database", default="", help="目标库名，默认用备份里的源库名")
    db.add_argument("--create-database", action="store_true", help="目标库不存在时先建库（需要管理账号）")
    db.add_argument("--force", action="store_true", help="允许覆盖正在使用的运维库")
    db.add_argument("--no-verify", dest="verify", action="store_false", help="还原后不做行数/指纹对账")
    common(db)
    db.set_defaults(func=cmd_db, verify=True)

    files = sub.add_parser("files", help="解压 milvus/config/skills/regulations 到目标目录")
    files.add_argument("--backup", required=True)
    files.add_argument("--into", default=".", help="解压目标目录（默认当前目录；空环境还原用仓库根）")
    files.set_defaults(func=cmd_files)

    drop = sub.add_parser("drop", help="删除一个数据库（清理演练库）")
    drop.add_argument("--drop-database", required=True)
    common(drop)
    drop.set_defaults(func=cmd_drop)

    args = parser.parse_args()
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    try:
        return args.func(args)
    except (OpsStoreError, RuntimeError, FileNotFoundError) as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

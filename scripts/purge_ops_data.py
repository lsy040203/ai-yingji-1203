#!/usr/bin/env python3
"""数据保留清理（保留期默认 180 天）。

清理运维库里超过保留期的行：`trace_runs`、`trace_tasks`、`trace_tool_calls`、
`trace_observations`、`audit_events`、`feedback`。口径（过期数据被清理，
近期数据不受影响）：

* `cutoff = now - --days*86400`（默认 180 天）。**只删 `cutoff` 之前的行**；
  近期行一行不碰，脚本自己在结尾核对一遍（`recent_changed`）。
* 子表按**所属 run 的 `started_at`** 删：`trace_tasks` / `trace_tool_calls` /
  `trace_observations` 都通过 `run_id` join `trace_runs`，不按子表自己的时间戳，
  否则一个跑了很久的 run 会留下半截轨迹。
* 孤儿行（run_id 在 `trace_runs` 里已经不存在：更早的清理留下的、或进程被杀只写了子行）
  按自己的时间戳补删一遍，否则它们永远不会过期。
* `audit_events` 按 `ts` 删；`feedback` 按 `ts` 删，并额外删掉 **run 已不存在且已放置
  超过 24 小时** 的悬空反馈（问题原文随 run 一起删了，留着无法解释；24 小时宽限是避免
  误删正在进行中的 run 上刚点的反馈）。
* 删除按 run 分批（默认 500 个 run / 500 行审计），避免一个长事务锁住运维库。
  MySQL 的多表 DELETE 不支持 LIMIT，所以先按主键选出本批，再按主键删。

默认**只报告不删除**：真删要显式 `--yes`。清理不可逆，而定时任务里的命令是复制过去的，
多写一个 `--yes` 的成本远低于误删一次数据的成本（`deploy/README.md` 的每日任务里有示例）。

Usage:
  .venv/bin/python scripts/purge_ops_data.py --dry-run                    # 默认保留 180 天，只看数量
  .venv/bin/python scripts/purge_ops_data.py --days 180 --yes             # 每日任务里的真删
  .venv/bin/python scripts/purge_ops_data.py --days 1 --yes --json /tmp/p.json

退出码：0 成功（含 dry-run）；1 运维库不可读或删除报错；2 参数错误。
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
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import load_dotenv  # noqa: E402
from app.ops_store import OpsStore, OpsStoreError  # noqa: E402

LOGGER = logging.getLogger("yingji.purge")
DEFAULT_DAYS = 180
DEFAULT_BATCH = 500
FEEDBACK_GRACE_S = 86400        # 悬空反馈的宽限期（见模块 docstring）

#: run 级联删除的子表 -> 主键列（按所属 run 的 started_at 删）
CHILD_TABLES = {"trace_observations": "observation_id", "trace_tool_calls": "call_id",
                "trace_tasks": "task_id"}
#: 子表自己的时间戳列（孤儿行清理用）
CHILD_TIME_COLUMN = {"trace_observations": "timestamp", "trace_tool_calls": "started_at",
                     "trace_tasks": "started_at"}


from app.observability.runtime import traced

def _count(store: OpsStore, sql: str, params: tuple = ()) -> int:
    rows = store.execute(sql, params, fetch=True)
    return int((rows or [{}])[0].get("n") or 0)


def _ids(store: OpsStore, sql: str, params: tuple) -> list[Any]:
    return [list(row.values())[0] for row in (store.execute(sql, params, fetch=True) or [])]


def _delete_in(store: OpsStore, table: str, column: str, values: list[Any]) -> int:
    if not values:
        return 0
    placeholders = ", ".join(["%s"] * len(values))
    return int(store.execute(f"DELETE FROM `{table}` WHERE `{column}` IN ({placeholders})",
                             tuple(values)) or 0)


def snapshot(store: OpsStore, cutoff: float) -> dict[str, Any]:
    """清理前的全量/近期行数（结尾用它证明近期数据没被动过）。

    子表的“近期”按父 run 的 `started_at` 算（与删除口径一致）；父 run 已不存在的行
    （孤儿）按自己的时间戳算。
    """
    out: dict[str, Any] = {"total": {}, "recent": {}}
    for table in ("trace_runs", *CHILD_TABLES, "audit_events", "feedback"):
        out["total"][table] = _count(store, f"SELECT COUNT(*) AS n FROM `{table}`")
    out["recent"]["trace_runs"] = _count(
        store, "SELECT COUNT(*) AS n FROM trace_runs WHERE started_at >= %s", (cutoff,))
    for table, column in CHILD_TIME_COLUMN.items():
        out["recent"][table] = _count(
            store, f"SELECT COUNT(*) AS n FROM `{table}` t LEFT JOIN trace_runs r "
                   f"ON r.run_id = t.run_id WHERE COALESCE(r.started_at, t.`{column}`) >= %s",
            (cutoff,))
    out["recent"]["audit_events"] = _count(store, "SELECT COUNT(*) AS n FROM audit_events WHERE ts >= %s",
                                           (cutoff,))
    out["recent"]["feedback"] = _count(store, "SELECT COUNT(*) AS n FROM feedback WHERE ts >= %s", (cutoff,))
    return out


def plan(store: OpsStore, cutoff: float) -> dict[str, int]:
    """dry-run：按和真删完全相同的谓词数一遍会被删掉多少行。"""
    grace = time.time() - FEEDBACK_GRACE_S
    old_runs = _count(store, "SELECT COUNT(*) AS n FROM trace_runs WHERE started_at < %s", (cutoff,))
    counts = {"trace_runs": old_runs}
    for table, column in CHILD_TIME_COLUMN.items():
        counts[table] = _count(
            store, f"SELECT COUNT(*) AS n FROM `{table}` t JOIN trace_runs r ON r.run_id = t.run_id "
                   f"WHERE r.started_at < %s", (cutoff,))
        counts[f"{table}_orphan"] = _count(
            store, f"SELECT COUNT(*) AS n FROM `{table}` t LEFT JOIN trace_runs r ON r.run_id = t.run_id "
                   f"WHERE r.run_id IS NULL AND t.`{column}` < %s", (cutoff,))
    counts["audit_events"] = _count(store, "SELECT COUNT(*) AS n FROM audit_events WHERE ts < %s", (cutoff,))
    counts["feedback"] = _count(store, "SELECT COUNT(*) AS n FROM feedback WHERE ts < %s", (cutoff,))
    counts["feedback_dangling"] = _count(
        store, "SELECT COUNT(*) AS n FROM feedback f LEFT JOIN trace_runs r ON r.run_id = f.run_id "
               "WHERE r.run_id IS NULL AND f.ts < %s", (grace,))
    return counts


@traced('scripts.purge_ops_data.purge', '执行运维数据清理')
def purge(store: OpsStore, cutoff: float, *, dry_run: bool = False,
          batch: int = DEFAULT_BATCH) -> dict[str, Any]:
    """执行（或演练）清理。返回 `{table: 删除行数}` 与前后快照。"""
    before = snapshot(store, cutoff)
    if dry_run:
        return {"dry_run": True, "cutoff": cutoff, "cutoff_iso": _iso(cutoff), "deleted": plan(store, cutoff),
                "before": before, "after": before, "recent_changed": False, "batches": 0}

    deleted: dict[str, int] = {"trace_runs": 0, "audit_events": 0, "feedback": 0,
                               "feedback_dangling": 0, **{t: 0 for t in CHILD_TABLES},
                               **{f"{t}_orphan": 0 for t in CHILD_TABLES}}
    batches = 0
    while True:
        run_ids = _ids(store, "SELECT run_id FROM trace_runs WHERE started_at < %s "
                              "ORDER BY started_at LIMIT %s", (cutoff, int(batch)))
        if not run_ids:
            break
        batches += 1
        for table in CHILD_TABLES:                    # 先删子表，再删父表
            deleted[table] += _delete_in(store, table, "run_id", run_ids)
        # 父表再加一次 started_at 条件：即使并发写入了新 run，也不会误删
        placeholders = ", ".join(["%s"] * len(run_ids))
        deleted["trace_runs"] += int(store.execute(
            f"DELETE FROM trace_runs WHERE run_id IN ({placeholders}) AND started_at < %s",
            tuple(run_ids) + (cutoff,)) or 0)
        if len(run_ids) < batch:
            break

    for table, column in CHILD_TIME_COLUMN.items():    # 孤儿行：父 run 已不存在
        pk = CHILD_TABLES[table]
        while True:
            ids = _ids(store, f"SELECT t.`{pk}` FROM `{table}` t LEFT JOIN trace_runs r "
                              f"ON r.run_id = t.run_id WHERE r.run_id IS NULL AND t.`{column}` < %s "
                              f"LIMIT %s", (cutoff, int(batch)))
            if not ids:
                break
            batches += 1
            deleted[f"{table}_orphan"] += _delete_in(store, table, pk, ids)
            if len(ids) < batch:
                break

    while True:                                        # 审计按自己的 ts
        rows = int(store.execute("DELETE FROM audit_events WHERE ts < %s LIMIT %s",
                                 (cutoff, int(batch))) or 0)
        deleted["audit_events"] += rows
        batches += 1
        if rows < batch:
            break

    while True:                                        # 反馈按自己的 ts
        rows = int(store.execute("DELETE FROM feedback WHERE ts < %s LIMIT %s",
                                 (cutoff, int(batch))) or 0)
        deleted["feedback"] += rows
        batches += 1
        if rows < batch:
            break

    grace = time.time() - FEEDBACK_GRACE_S             # 悬空反馈（run 已删，且超过宽限期）
    while True:
        ids = _ids(store, "SELECT f.feedback_id FROM feedback f LEFT JOIN trace_runs r "
                          "ON r.run_id = f.run_id WHERE r.run_id IS NULL AND f.ts < %s LIMIT %s",
                   (grace, int(batch)))
        if not ids:
            break
        batches += 1
        deleted["feedback_dangling"] += _delete_in(store, "feedback", "feedback_id", ids)
        if len(ids) < batch:
            break

    after = snapshot(store, cutoff)
    return {"dry_run": False, "cutoff": cutoff, "cutoff_iso": _iso(cutoff), "deleted": deleted,
            "before": before, "after": after, "batches": batches,
            "recent_changed": before["recent"] != after["recent"]}


def render(result: dict[str, Any], days: float) -> str:
    lines = [f"=== 运维库数据保留清理（{'演练 --dry-run' if result['dry_run'] else '实际删除'}）===",
             f"保留期 : {days:g} 天（cutoff {result['cutoff_iso']}，epoch {int(result['cutoff'])}）",
             f"批次   : {result['batches']}",
             "将删除 / 已删除（按表）："]
    for key, value in result["deleted"].items():
        lines.append(f"  {key:<28} {value}")
    lines += ["清理前 / 清理后总行数："]
    for table, count in result["before"]["total"].items():
        lines.append(f"  {table:<28} {count} → {result['after']['total'].get(table)}")
    lines += ["近期数据（cutoff 之后）行数："]
    for table, count in result["before"]["recent"].items():
        lines.append(f"  {table:<28} {count} → {result['after']['recent'].get(table)}")
    lines.append(f"近期数据是否被改动 : {'是（异常，请检查）' if result['recent_changed'] else '否'}")
    return "\n".join(lines)


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


@traced('scripts.purge_ops_data.main', '清理运维历史数据入口')
def main() -> int:
    parser = argparse.ArgumentParser(description="运维库数据保留清理（默认保留 180 天）")
    parser.add_argument("--days", type=float, default=DEFAULT_DAYS, help=f"保留天数（默认 {DEFAULT_DAYS}）")
    parser.add_argument("--dry-run", action="store_true", help="只统计将要删除的行数，不删")
    parser.add_argument("--yes", action="store_true", help="确认真删（不加则等价 --dry-run）")
    parser.add_argument("--batch", type=int, default=DEFAULT_BATCH, help=f"每批处理行数（默认 {DEFAULT_BATCH}）")
    parser.add_argument("--json", default="", help="把结构化结果写到这个路径")
    args = parser.parse_args()

    if args.days <= 0:
        print("--days 必须大于 0", file=sys.stderr)
        return 2
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")

    store = OpsStore()
    health = store.health()
    if not health.get("available"):
        print(f"运维库 {store.database} 不可读：{health.get('error')}", file=sys.stderr)
        return 1

    dry_run = args.dry_run or not args.yes
    cutoff = time.time() - args.days * 86400
    try:
        result = purge(store, cutoff, dry_run=dry_run, batch=max(1, args.batch))
    except OpsStoreError as exc:
        print(f"清理失败：{exc}", file=sys.stderr)
        return 1
    result["days"] = args.days
    print(render(result, args.days))
    if not args.yes and not args.dry_run:
        print("\n（没有加 --yes：以上只是演练。确认无误后加 --yes 真正删除。）")
    if args.json:
        Path(args.json).write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(f"结构化结果已写入 {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

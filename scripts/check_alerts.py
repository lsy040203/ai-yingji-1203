#!/usr/bin/env python3
"""5 分钟窗口告警（错误率、P95 耗时、规则兜底率、拒答率、运维库写入失败数）。

数据源是运维库 `yingji_ops`，窗口默认 `[now-300s, now)`，口径**复用**
`app/ops_report.report()`——与周报、Web 状态页（`/v1/ops/summary`）是同一份代码，
同一个指标不会在这里被算成第二个数。超阈值时用 `scripts/_notify.py` 通知负责人：
配了 `ALERT_WEBHOOK_URL` 就发飞书群机器人，没配就落一行日志。

默认阈值（都可用命令行参数或同名环境变量改；阈值本身见下表）：

| 告警 id                 | 指标（口径）                              | 默认 | 依据 |
| error_rate              | `status='failed'` 占比                    | 10%  | 5 分钟窗口里连续失败基本等于模型/业务库不可用 |
| latency_p95_ms          | `trace_runs.duration_ms` 的 P95           | 15000ms | 沿用既有口径 |
| rule_fallback_rate      | 至少一次 `skill.fallback` 的运行占比      | 10%  | 沿用既有口径 |
| regulation_refusal_rate | 法规任务中证据不足（拒答）占比            | 20%  | 沿用既有口径（法规库扩充完成后收紧） |
| ops_write_failures      | 运维库写入失败数（见下）                  | 0    | 写入失败=数据缺失，不能有 |
| ops_db_unreachable      | 运维库读不到                              | 0    | 记录/统计都会丢，立即处理 |
| stale_running           | 超过 `--stale-seconds` 仍未收尾的运行数   | 0    | 进程被杀或落库卡住的痕迹 |

`--min-runs`（默认 1）：窗口内运行数少于它时，**比率/耗时类**指标样本太少，不判达标与否，
只在输出里写"样本不足"——避免凌晨一次失败就告警。`ops_db_unreachable` 与
`ops_write_failures` 不受样本数影响，永远判。

"运维库写入失败数"的口径（诚实说明，不要假装库里有这个数）：
Trace / 反馈 / 审计的写入失败发生在**跑着的进程内存里**（`PersistentTraceSink.stats()`、
`FeedbackStore.status()`、`AuditLog.stats()`），运维库里没有"写入失败"表。所以本脚本能看到的：

1. `stale_running`：`status='running'` 且已超过 `--stale-seconds` 还没写回收尾的运行，
   说明进程被杀或结束时写库失败（库里只剩 running 行）；
2. `--url` + `--key`（可选）：拉一次 `/v1/ops/summary`，读
   `trace_sink.repository.writes_failed` + `feedback_store.writes_failed` 这两个**累计**值，
   用状态文件（`--state-file`）和上次读数相减，算本次窗口内的增量。

Usage:
  .venv/bin/python scripts/check_alerts.py                       # 最近 5 分钟，全部租户
  .venv/bin/python scripts/check_alerts.py --since 1791400000 --until 1791400300 --tenant demo
  ALERT_WEBHOOK_URL=https://open.feishu.cn/... .venv/bin/python scripts/check_alerts.py
  .venv/bin/python scripts/check_alerts.py --no-notify --json /tmp/alerts.json

退出码：0 无告警；1 有告警（已尝试通知）；2 参数/用法错误。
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
import time
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import load_dotenv  # noqa: E402
from app.ops_report import report as ops_report  # noqa: E402
from app.ops_store import OpsStore  # noqa: E402
from scripts._notify import notify  # noqa: E402

LOGGER = logging.getLogger("yingji.alerts")
DEFAULT_WINDOW_S = 300
DEFAULT_STALE_S = 600

#: 阈值默认值：指标 id -> (环境变量名, 命令行参数属性名, 默认值)
#: （launchd/systemd 里配环境变量比写一长串参数好维护，两者都支持）
THRESHOLDS: dict[str, tuple[str, str, float]] = {
    "error_rate": ("ALERT_MAX_ERROR_RATE", "max_error_rate", 0.10),
    "latency_p95_ms": ("ALERT_MAX_P95_MS", "max_p95_ms", 15000.0),
    "rule_fallback_rate": ("ALERT_MAX_FALLBACK_RATE", "max_fallback_rate", 0.10),
    "regulation_refusal_rate": ("ALERT_MAX_REFUSAL_RATE", "max_refusal_rate", 0.20),
    "ops_write_failures": ("ALERT_MAX_WRITE_FAILURES", "max_write_failures", 0.0),
    "stale_running": ("ALERT_MAX_STALE_RUNNING", "max_stale_running", 0.0),
}


from app.observability.runtime import traced

def _env_number(name: str, default: float) -> float:
    raw = os.getenv(name, "")
    try:
        return float(raw) if str(raw).strip() != "" else default
    except ValueError:
        return default


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.2f}%"


def stale_running(store: OpsStore, *, now: float, stale_seconds: float) -> int:
    """窗口外的状态检查：还在 running 且早已超过 stale 阈值的运行数。"""
    rows = store.execute("SELECT COUNT(*) AS n FROM trace_runs WHERE status = %s AND started_at < %s",
                         ("running", now - stale_seconds), fetch=True)
    return int((rows or [{}])[0].get("n") or 0)


def live_write_failures(url: str, key: str, timeout: float) -> dict[str, Any]:
    """可选：从运行中的服务读累计写入失败数（`/v1/ops/summary` 里 sink/feedback 的计数器）。"""
    request = urllib.request.Request(f"{url.rstrip('/')}/v1/ops/summary?days=1&top=0",
                                     headers={"Accept": "application/json",
                                              **({"Authorization": f"Bearer {key}"} if key else {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8", errors="replace") or "{}")
    except Exception as exc:  # noqa: BLE001 - 拉不到就当没有这个信息源，不影响其它告警
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    sink = ((body.get("trace_sink") or {}).get("repository") or {})
    feedback = body.get("feedback_store") or {}
    audit = ((body.get("trace_sink") or {}).get("audit") or {})
    return {"ok": True, "trace_writes_failed": int(sink.get("writes_failed") or 0),
            "feedback_writes_failed": int(feedback.get("writes_failed") or 0),
            "audit_degraded": int(audit.get("degraded") or 0)}


def _delta(state_file: str, values: dict[str, int]) -> tuple[dict[str, int], dict[str, int] | None]:
    """和上次读数相减（累计计数器 -> 本次窗口内的增量）。没有上次读数时返回全 0 增量。"""
    previous: dict[str, int] | None = None
    path = Path(state_file) if state_file else None
    if path and path.is_file():
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 状态文件坏了就按第一次读处理
            previous = None
    increased = {k: (v - int((previous or {}).get(k, 0))) for k, v in values.items()}
    if previous is None:
        increased = {k: 0 for k in values}   # 第一次读数只作为基线，不算增量
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(values, ensure_ascii=False), encoding="utf-8")
    return increased, previous


@traced('scripts.check_alerts.collect_alerts', '采集告警状态')
def collect_alerts(args: argparse.Namespace) -> dict[str, Any]:
    """算出窗口内的全部检查项。返回结构化结果（不在内部打印，便于测试和 --json）。"""
    load_dotenv()                    # 直接 import 本模块调用时也保证 OPS_MYSQL_* 已就位
    now = time.time()
    until = float(args.until) if args.until else now
    since = float(args.since) if args.since else until - float(args.window_seconds)
    store = OpsStore()

    limits = {name: (float(getattr(args, arg)) if getattr(args, arg, None) is not None
                     else _env_number(env, default))
              for name, (env, arg, default) in THRESHOLDS.items()}

    health = store.health()          # 显式 SELECT 1：ops_report 读不到时是静默降级，这里必须能看出来
    reachable = bool(health.get("available"))
    data: dict[str, Any] = {}
    notes: list[str] = ["report() 在运维库不可读时返回空窗，所以可达性单独用 SELECT 1 判定"]
    if reachable:
        data = ops_report(since, until, tenant_id=args.tenant or None, top=0, store=store)

    counts = data.get("counts") or {}
    metrics = data.get("metrics") or {}
    by_status = data.get("by_status") or {}
    total = int(counts.get("total_runs") or 0)
    failed = int(by_status.get("failed") or 0)
    error_rate = round(failed / total, 4) if total else None

    write_failures = 0
    write_detail = {"stale_running": 0, "trace_writes_failed_delta": 0, "feedback_writes_failed_delta": 0}
    live: dict[str, Any] = {"ok": False, "error": "未提供 --url/--key"}
    if reachable:
        stale = stale_running(store, now=now, stale_seconds=float(args.stale_seconds))
        write_detail["stale_running"] = stale
        write_failures += stale
        if args.url:
            live = live_write_failures(args.url, args.key or os.getenv("HEALTH_API_KEY", ""), float(args.timeout))
            if live.get("ok"):
                values = {"trace_writes_failed": live["trace_writes_failed"],
                          "feedback_writes_failed": live["feedback_writes_failed"]}
                increased, previous = _delta(args.state_file, values)
                write_detail["trace_writes_failed_delta"] = increased["trace_writes_failed"]
                write_detail["feedback_writes_failed_delta"] = increased["feedback_writes_failed"]
                write_detail["live_baseline"] = previous is not None
                write_failures += increased["trace_writes_failed"] + increased["feedback_writes_failed"]

    # (告警 id, 是否触发, 实测值, 阈值, 说明)
    checks: list[dict[str, Any]] = []
    insufficient = total < int(args.min_runs)

    def add(name: str, value: float | None, limit: float, detail: str, *, skip_sample: bool = False) -> None:
        if value is None:
            checks.append({"name": name, "status": "skip", "value": None, "limit": limit,
                           "detail": f"{detail}；窗口内无数据"})
            return
        if skip_sample and insufficient:
            checks.append({"name": name, "status": "skip", "value": value, "limit": limit,
                           "detail": f"{detail}；样本不足（运行数 {total} < min_runs {args.min_runs}），不判定"})
            return
        breached = value > limit
        checks.append({"name": name, "status": "alert" if breached else "ok", "value": value,
                       "limit": limit, "detail": detail})

    # 运维库不可达：不受样本数影响，永远判
    checks.append({"name": "ops_db_unreachable", "status": "ok" if reachable else "alert",
                   "value": 0 if reachable else 1, "limit": 0.0,
                   "detail": f"运维库 {store.database} " + ("可读" if reachable else f"读不到：{health.get('error')}")})
    add("error_rate", error_rate, limits["error_rate"],
        f"failed {failed} / 总数 {total}", skip_sample=True)
    add("latency_p95_ms", metrics.get("latency_p95_ms"), limits["latency_p95_ms"],
        f"P50 {metrics.get('latency_p50_ms')}", skip_sample=True)
    add("rule_fallback_rate", metrics.get("rule_fallback_rate"), limits["rule_fallback_rate"],
        f"至少一次 skill.fallback 的运行 {counts.get('fallback_runs')} 次", skip_sample=True)
    add("regulation_refusal_rate", metrics.get("regulation_refusal_rate"), limits["regulation_refusal_rate"],
        f"法规任务 {counts.get('regulation_tasks')} 个，拒答运行 {counts.get('insufficient_runs')} 次",
        skip_sample=True)
    add("ops_write_failures", float(write_failures) if reachable else None, limits["ops_write_failures"],
        f"滞留 running {write_detail['stale_running']} + 进程内写入失败增量 "
        f"{write_detail['trace_writes_failed_delta'] + write_detail['feedback_writes_failed_delta']}")
    add("stale_running", float(write_detail["stale_running"]) if reachable else None, limits["stale_running"],
        f"status=running 且 started_at 早于 {int(float(args.stale_seconds))}s 前")

    alerts = [c for c in checks if c["status"] == "alert"]
    return {"window": {"since": since, "until": until, "since_iso": _iso(since), "until_iso": _iso(until),
                       "seconds": round(until - since, 1), "tenant_id": args.tenant or None},
            "ops_db": {"database": store.database, "reachable": reachable, "error": health.get("error")},
            "counts": {**counts, "failed": failed, "error_rate": error_rate},
            "metrics": metrics, "checks": checks, "alerts": alerts, "write_detail": write_detail,
            "live_counters": live, "notes": notes, "thresholds": limits,
            "min_runs": int(args.min_runs), "sample_sufficient": not insufficient}


def render(result: dict[str, Any]) -> str:
    """人读的输出（演习与工单里直接贴这一段）。"""
    window = result["window"]
    lines = ["=== AI 应急问答 Agent 5 分钟窗口告警检查 ===",
             f"窗口   : {window['since_iso']} → {window['until_iso']}"
             f"（{window['seconds']}s，{window['tenant_id'] or '全部租户'}）",
             f"运维库 : {result['ops_db']['database']} "
             + ("可读" if result["ops_db"]["reachable"] else f"读不到（{result['ops_db']['error']}）")
             + f"；窗口内运行 {result['counts'].get('total_runs', 0)} 条"
             + f"（failed {result['counts'].get('failed', 0)}，min_runs={result['min_runs']}）",
             "检查项 :"]
    for check in result["checks"]:
        mark = {"ok": "[ OK ]", "alert": "[告警]", "skip": "[跳过]"}[check["status"]]
        value = check["value"]
        shown = "—" if value is None else (f"{value:.4f}" if isinstance(value, float) else str(value))
        limit = check["limit"]
        lines.append(f"  {mark} {check['name']:<24} 实测 {shown:<10} 阈值 >{limit:g}   {check['detail']}")
    lines.append(f"结论   : " + ("无告警" if not result["alerts"]
                                 else f"{len(result['alerts'])} 项超阈值："
                                      + "、".join(a["name"] for a in result["alerts"])))
    if result.get("notify"):
        lines.append(f"通知   : channel={result['notify']['channel']} sent={result['notify']['sent']} "
                     f"detail={result['notify']['detail']}")
    return "\n".join(lines)


def alert_text(result: dict[str, Any]) -> str:
    """发给负责人的一句话（飞书文本消息不允许太长，取关键数字）。"""
    window = result["window"]
    parts = [f"{a['name']}={a['value'] if a['value'] is not None else '—'}（阈值>{a['limit']:g}，{a['detail']}）"
             for a in result["alerts"]]
    return (f"【AI 应急问答 Agent 告警】{window['until_iso']} 的最近 {int(window['seconds'])}s 窗口"
            f"（{window['tenant_id'] or '全部租户'}，运行 {result['counts'].get('total_runs', 0)} 条）"
            f"触发 {len(result['alerts'])} 项：{'；'.join(parts)}。"
            f"运维库 {result['ops_db']['database']}")


@traced('scripts.check_alerts.main', '检查运维告警入口')
def main() -> int:
    parser = argparse.ArgumentParser(description="运维库 5 分钟窗口告警")
    parser.add_argument("--window-seconds", type=float, default=DEFAULT_WINDOW_S, help="窗口长度（默认 300s）")
    parser.add_argument("--since", type=float, default=None, help="窗口起点（epoch 秒，覆盖 --window-seconds）")
    parser.add_argument("--until", type=float, default=None, help="窗口终点（epoch 秒，默认现在；不含）")
    parser.add_argument("--tenant", default="", help="只看某个租户（默认全部）")
    parser.add_argument("--min-runs", type=int, default=1, help="少于此运行数时比率类指标不判定")
    parser.add_argument("--stale-seconds", type=float, default=DEFAULT_STALE_S,
                        help="status=running 多久算滞留（默认 600s）")
    parser.add_argument("--max-error-rate", type=float, default=None)
    parser.add_argument("--max-p95-ms", type=float, default=None)
    parser.add_argument("--max-fallback-rate", type=float, default=None)
    parser.add_argument("--max-refusal-rate", type=float, default=None)
    parser.add_argument("--max-write-failures", type=float, default=None)
    parser.add_argument("--max-stale-running", type=float, default=None)
    parser.add_argument("--url", default=os.getenv("HEALTH_URL", ""),
                        help="可选：运行中的服务地址，用于读进程内写入失败计数器")
    parser.add_argument("--key", default=os.getenv("HEALTH_API_KEY", ""), help="读 /v1/ops/summary 用的 API Key")
    parser.add_argument("--state-file", default="/tmp/yingji-alert-state.json",
                        help="累计计数器基线（算增量用），默认 /tmp/yingji-alert-state.json")
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--no-notify", action="store_true", help="只检查不通知（排查/演习用）")
    parser.add_argument("--json", default="", help="把结构化结果写到这个路径")
    args = parser.parse_args()

    if args.since and args.until and args.until <= args.since:
        print("--until 必须大于 --since", file=sys.stderr)
        return 2

    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    result = collect_alerts(args)
    if result["alerts"] and not args.no_notify:
        result["notify"] = notify(alert_text(result), title="5 分钟窗口告警").to_dict()
    print(render(result))

    if args.json:
        Path(args.json).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"结构化结果已写入 {args.json}")
    return 1 if result["alerts"] else 0


if __name__ == "__main__":
    sys.exit(main())

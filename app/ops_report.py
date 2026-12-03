"""试运行统计（周报 / 状态页 / 指标）。

把运维库里的运行（`trace_runs`）、反馈（`feedback`）和审计（`audit_events`）按时间窗
汇成一份口径固定的统计：`scripts/trial_report.py` 用它出周报 Markdown，
`GET /v1/ops/summary` 用它给 Web 状态页，`scripts/check_alerts.py` 用它做阈值告警。
口径只写在这里一份，避免周报、状态页、告警对同一个指标算出三个数。

口径由下列统计项固定，未达标的目标值只写进报告，不在代码里判分：

* 有效回答率 = (`succeeded` + `partial`) / 总运行数
* 无法回答率 = 意图为 `unsupported` 的运行占比（只观察，用来发现需求）
* 澄清率     = `clarify` 运行占比
* 法规拒答率 = 法规任务（`qa_rag_mcp`）中证据不足（拒答）的占比
* 规则兜底率 = 至少一次 `skill.fallback` 的运行占比
* 反馈好评率 = `useful` / 全部反馈
* 耗时       = `duration_ms` 的 P95；成本 = 每次运行的平均 token
* 安全       = 时间窗内被拒绝的跨租户访问（审计 `status_code=403`）次数

已知口径说明（不在代码里偷偷修数）：`trace_runs.insufficient` 记的是“本次运行里法规
任务证据不足的次数”，而分母来自 `trace_tasks` 的法规任务数；一次运行里有两个法规任务
且都拒答时，分子按 1 计（字段本身是运行级）。报告里会带上这条说明。
"""
from __future__ import annotations

import time
from typing import Any

from .feedback_store import Feedback, FeedbackStore
from .ops_store import OpsStore, OpsStoreError
from .trace_repository import TraceRepository, TraceRun

RAG_CAPABILITY = "qa_rag_mcp"
#: 建议目标（只用于报告里的“是否达标/观察”，第 1 周后按实际情况校准）
TARGETS = {"effective_rate": 0.80, "clarify_rate": 0.15, "regulation_refusal_rate": 0.20,
           "rule_fallback_rate": 0.10, "feedback_useful_rate": 0.80, "latency_p95_ms": 15000}
PAGE = 5000


from app.observability.runtime import traced

def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(pct / 100 * (len(ordered) - 1)))))
    return ordered[idx]


@traced('app.ops_report.collect', '采集运维指标数据')
def collect(since: float, until: float, *, tenant_id: str | None = None,
            repository: TraceRepository | None = None, feedback: FeedbackStore | None = None,
            store: OpsStore | None = None, page: int = PAGE) -> dict[str, Any]:
    """读取时间窗 `[since, until)` 里的原始数据（不抛异常，运维库不可用时返回空窗）。"""
    repo = repository or TraceRepository()
    fb = feedback or FeedbackStore(repo.store if store is None else store)
    ops = store if store is not None else repo.store

    runs: list[TraceRun] = []
    offset = 0
    while True:
        batch = repo.get_runs_between(since, until, tenant_id=tenant_id, limit=page, offset=offset)
        runs += batch
        if len(batch) < page:
            break
        offset += page
    notes: list[str] = []
    if offset and not runs:
        notes.append("运维库不可读：本周报为空窗，数字不代表真实情况。")

    return {
        "window": {"since": since, "until": until,
                   "since_iso": _iso(since), "until_iso": _iso(until),
                   "days": round((until - since) / 86400, 2), "tenant_id": tenant_id},
        "runs": runs,
        "feedback": fb.list_all(since=since, until=until, tenant_id=tenant_id),
        "task_counts": _task_counts(ops, since, until, tenant_id),
        "forbidden_hits": _forbidden_hits(ops, since, until, tenant_id),
        "notes": notes,
    }


@traced('app.ops_report.metrics', '计算运维指标')
def metrics(data: dict[str, Any]) -> dict[str, Any]:
    """把 `collect()` 的原始数据算成统计指标（值为 None 表示分母为 0）。"""
    runs: list[TraceRun] = data["runs"]
    feedback: list[Feedback] = data["feedback"]
    total = len(runs)
    by_status: dict[str, int] = {}
    by_intent: dict[str, int] = {}
    for run in runs:
        by_status[run.status] = by_status.get(run.status, 0) + 1
        key = run.intent or "unknown"
        by_intent[key] = by_intent.get(key, 0) + 1

    effective = by_status.get("succeeded", 0) + by_status.get("partial", 0)
    unsupported = sum(1 for r in runs if (r.intent or "") == "unsupported")
    clarify = sum(1 for r in runs if r.clarify == 1 or r.status == "clarify")
    fallback = sum(1 for r in runs if (r.fallback_count or 0) > 0)
    insufficient = sum(int(r.insufficient or 0) for r in runs)
    rag_tasks = int((data.get("task_counts") or {}).get(RAG_CAPABILITY, 0))
    # 没有任务级数据（早期运行或运维库降级）时退回“有法规任务的运行数”，并在报告里说明
    rag_denominator = rag_tasks or sum(1 for r in runs if r.route_type in ("rag_only", "hybrid"))
    latencies = [float(r.duration_ms) for r in runs if r.duration_ms is not None]
    tokens = [int(r.prompt_tokens or 0) + int(r.completion_tokens or 0) for r in runs
              if r.prompt_tokens is not None or r.completion_tokens is not None]
    useful = sum(1 for f in feedback if f.rating == "useful")

    values = {
        "effective_rate": _rate(effective, total),
        "unsupported_rate": _rate(unsupported, total),
        "clarify_rate": _rate(clarify, total),
        "regulation_refusal_rate": _rate(min(insufficient, rag_denominator), rag_denominator),
        "rule_fallback_rate": _rate(fallback, total),
        "feedback_useful_rate": _rate(useful, len(feedback)),
        "latency_p95_ms": _percentile(latencies, 95),
        "latency_p50_ms": _percentile(latencies, 50),
        "avg_tokens": round(sum(tokens) / len(tokens), 1) if tokens else None,
        "cross_tenant_events": int(data.get("forbidden_hits") or 0),
    }
    counts = {"total_runs": total, "effective_runs": effective, "unsupported_runs": unsupported,
              "clarify_runs": clarify, "fallback_runs": fallback, "insufficient_runs": insufficient,
              "regulation_tasks": rag_denominator, "feedback_total": len(feedback), "feedback_useful": useful,
              "feedback_not_useful": len(feedback) - useful, "tokens_measured_runs": len(tokens)}
    return {"metrics": values, "counts": counts, "by_status": by_status, "by_intent": by_intent,
            "targets": TARGETS, "target_check": _target_check(values, counts)}


def _target_check(values: dict[str, Any], counts: dict[str, int]) -> dict[str, str]:
    """达标判断只针对写了数值目标、且本周确有数据的指标。"""
    def cmp(name: str, ok: bool) -> str:
        return "达标" if ok else "未达标"

    out: dict[str, str] = {}
    if values["effective_rate"] is not None:
        out["effective_rate"] = cmp("effective_rate", values["effective_rate"] >= TARGETS["effective_rate"])
    if values["clarify_rate"] is not None:
        out["clarify_rate"] = cmp("clarify_rate", values["clarify_rate"] <= TARGETS["clarify_rate"])
    if counts["regulation_tasks"]:
        rate = values["regulation_refusal_rate"] or 0.0
        out["regulation_refusal_rate"] = cmp("regulation_refusal_rate", rate <= TARGETS["regulation_refusal_rate"])
    if values["rule_fallback_rate"] is not None:
        out["rule_fallback_rate"] = cmp("rule_fallback_rate", values["rule_fallback_rate"] <= TARGETS["rule_fallback_rate"])
    if values["feedback_useful_rate"] is not None:
        out["feedback_useful_rate"] = cmp("feedback_useful_rate",
                                          values["feedback_useful_rate"] >= TARGETS["feedback_useful_rate"])
    if values["latency_p95_ms"] is not None:
        out["latency_p95_ms"] = cmp("latency_p95_ms", values["latency_p95_ms"] <= TARGETS["latency_p95_ms"])
    out["cross_tenant_events"] = cmp("cross_tenant_events", values["cross_tenant_events"] == 0)
    return out


@traced('app.ops_report.top_questions', '汇总重点问题')
def top_questions(data: dict[str, Any], limit: int = 20) -> dict[str, list[dict[str, Any]]]:
    """四类问题原文 Top N：无法回答 / 澄清 / 拒答 / 差评。

    每条带 run_id、问题、时间、状态和回答开头，方便直接判断是不是 bad case。
    """
    runs: list[TraceRun] = data["runs"]
    feedback: list[Feedback] = data["feedback"]
    by_run = {r.run_id: r for r in runs}

    def row(run: TraceRun, extra: str = "") -> dict[str, Any]:
        return {"run_id": run.run_id, "question": run.question, "ts": run.started_at,
                "ts_iso": _iso(run.started_at), "status": run.status, "intent": run.intent,
                "answer_head": (run.answer or "")[:120], "note": extra}

    unsupported = [row(r) for r in runs if (r.intent or "") == "unsupported"]
    clarify = [row(r) for r in runs if r.clarify == 1 or r.status == "clarify"]
    refusal = [row(r, f"证据不足 {r.insufficient} 次") for r in runs if (r.insufficient or 0) > 0]
    disliked = []
    for item in feedback:
        if item.rating != "not_useful":
            continue
        run = by_run.get(item.run_id)
        disliked.append({"run_id": item.run_id, "question": run.question if run else "",
                         "ts": item.ts, "ts_iso": _iso(item.ts), "rating": item.rating,
                         "comment": item.comment, "answer_head": (run.answer or "")[:120] if run else ""})
    return {"unsupported": unsupported[:limit], "clarify": clarify[:limit],
            "refusal": refusal[:limit], "not_useful": disliked[:limit]}


@traced('app.ops_report.report', '生成运维汇总')
def report(since: float, until: float, *, tenant_id: str | None = None, top: int = 20,
           repository: TraceRepository | None = None, feedback: FeedbackStore | None = None,
           store: OpsStore | None = None) -> dict[str, Any]:
    """一次算完周报需要的全部数字（供 trial_report.py / 状态页 / 告警脚本共用）。"""
    data = collect(since, until, tenant_id=tenant_id, repository=repository, feedback=feedback, store=store)
    out = {"window": data["window"], **metrics(data), "top": top_questions(data, top), "notes": list(data["notes"])}
    if data["task_counts"] and not data["task_counts"].get(RAG_CAPABILITY):
        out["notes"].append("本窗口没有法规任务，法规拒答率不适用。")
    # 两条容易误读的备注：试运行刚开始时窗口里往往混着测试运行与 403 审计，
    # 直接看数字会把“安全 0 事件”和“规则兜底率”读歪（2026-10-08 的窗口就是这样）。
    if out["metrics"]["cross_tenant_events"]:
        out["notes"].append(
            f"跨租户访问事件 {out['metrics']['cross_tenant_events']} 次来自审计 403，"
            "含隔离测试与权限探测请求；判断真实越权要看 tenant_id 与端点分布（周报的来源 Top5），"
            "只看真实试用租户时请加 --tenant 过滤。")
    if (out["by_intent"].get("unknown") or 0) > 0:
        out["notes"].append(
            f"意图 unknown 的运行 {out['by_intent']['unknown']} 次：这些行没有 intent 字段"
            "（按状态、反馈统计不受影响，按意图的比率会被拉低）。")
    return out


def default_window(days: int = 7, *, now: float | None = None) -> tuple[float, float]:
    """默认时间窗：最近 `days` 个**本地自然日**，`until` 为明天 00:00（不含）。

    用本地日界而不是 `now - now % 86400`：后者按 UTC 日界切，在东八区会把窗口切成
    08:00→08:00，周报的“第 N 周”跟人看的日历对不上（试运行周报要发给业务方看）。
    """
    end = time.time() if now is None else now
    local = time.localtime(end)
    midnight = time.mktime((local.tm_year, local.tm_mon, local.tm_mday, 0, 0, 0, 0, 0, -1))
    until = midnight + 86400
    return until - days * 86400, until


def _task_counts(store: OpsStore, since: float, until: float, tenant_id: str | None) -> dict[str, int]:
    """按能力统计任务数（法规拒答率的分母）。运维库不可读时返回空字典。"""
    if not getattr(store, "available", False):
        return {}
    where, params = ["r.started_at >= %s", "r.started_at < %s"], [since, until]
    if tenant_id:
        where.append("r.tenant_id = %s")
        params.append(tenant_id)
    try:
        rows = store.execute(
            "SELECT t.task_type, COUNT(*) AS n FROM trace_tasks t JOIN trace_runs r ON r.run_id = t.run_id "
            f"WHERE {' AND '.join(where)} GROUP BY t.task_type", tuple(params), fetch=True)
    except OpsStoreError:
        return {}
    except Exception:  # noqa: BLE001 - 统计失败不能影响报告本身
        return {}
    return {str(r.get("task_type") or ""): int(r.get("n") or 0) for r in rows or ()}


def _forbidden_hits(store: OpsStore, since: float, until: float, tenant_id: str | None = None) -> int:
    """时间窗内被拒绝的跨租户访问次数（审计里 403 的请求，“安全”一行）。

    按 `tenant_id` 过滤：周报按租户出时，把别的租户（或测试）的 403 算进来会读出
    “本租户有 234 次越权”这种误导性结论。
    """
    if not getattr(store, "available", False):
        return 0
    where = ["ts >= %s", "ts < %s", "status_code = 403"]
    params: list[Any] = [since, until]
    if tenant_id:
        where.append("tenant_id = %s")
        params.append(tenant_id)
    try:
        rows = store.execute(f"SELECT COUNT(*) AS n FROM audit_events WHERE {' AND '.join(where)}",
                             tuple(params), fetch=True)
    except Exception:  # noqa: BLE001
        return 0
    return int((rows or [{}])[0].get("n") or 0)


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))

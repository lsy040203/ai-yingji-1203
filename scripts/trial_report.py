#!/usr/bin/env python3
"""试运行周报（含成本一节）。

数字全部来自 `app/ops_report.report()`（指标的唯一口径实现，Web 状态页与
`scripts/check_alerts.py` 用的是同一份），本脚本只负责取数、排版和补两块
`ops_report` 不涉及的内容：

* **成本**：token 总量 / 每次运行平均，以及按环节（`llm.called` 的 route）的
  调用次数与耗时。per-route 的 **token 拆分算不出来**——`trace_tool_calls` 的
  `llm.called` 行只存 `{"route","model"}` 和 `{"status"}`，token 只在
  `trace_runs.prompt_tokens/completion_tokens`（运行级）。脚本会把这条限制写进报告，
  不编数（详见 `_cost()` 的注释）。
* **环比**：默认同时算紧邻的上一个等长窗口，给"法规拒答率每周下降"一个可比数。

Usage:
  .venv/bin/python scripts/trial_report.py --days 7
  .venv/bin/python scripts/trial_report.py --since 2026-10-01 --until 2026-10-08 --label 第1周
  .venv/bin/python scripts/trial_report.py --days 7 --tenant gaoyou --top 20 \
      --out reports/trial/2026-10-09-week1.md --json reports/trial/2026-10-09-week1.json

`--since/--until` 接受 epoch 秒或 `YYYY-MM-DD`（本地零点）；不传时用 `--days`（默认 7）
的默认窗口（`app/ops_report.default_window`，`until` 为当天 24:00，不含）。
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
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import load_dotenv  # noqa: E402
from app.ops_report import default_window, report as ops_report  # noqa: E402
from app.ops_store import OpsStore  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
REPORT_DIR = ROOT / "reports" / "trial"

#: §6.1 指标表：报告顺序、中文名、定义、建议目标、判定方式
#: （`target` 里的数字是源码里的建议值，判定结果直接用 `report()["target_check"]`）
METRIC_ROWS: list[tuple[str, str, str, str, str]] = [
    ("effective_rate", "有效回答率", "(`succeeded` + `partial`) / 总运行数", "≥ 80%", "at_least"),
    ("unsupported_rate", "无法回答率", "意图为 `unsupported` 的运行占比", "只观察，不设目标", "observe"),
    ("clarify_rate", "澄清率", "`clarify` 运行占比", "≤ 15%", "at_most"),
    ("regulation_refusal_rate", "法规拒答率", "法规任务中 `insufficient`（证据不足）的占比", "每周下降；B 完成后 ≤ 20%", "at_most"),
    ("rule_fallback_rate", "规则兜底率", "至少一次 `skill.fallback` 的运行占比", "≤ 10%", "at_most"),
    ("feedback_useful_rate", "反馈好评率", "`useful` / 全部反馈", "≥ 80%", "at_least"),
    ("latency_p95_ms", "耗时 P95", "`duration_ms` 的 P95", "≤ 15000 ms", "at_most"),
    ("latency_p50_ms", "耗时 P50", "`duration_ms` 的 P50", "（参考）", "observe"),
    ("avg_tokens", "成本", "每次运行的平均 token 数", "只观察，作为成本的依据", "observe"),
    ("cross_tenant_events", "安全", "跨租户访问事件（审计 403）", "0", "zero"),
]

TOP_SECTIONS = [
    ("unsupported", "无法回答（意图 `unsupported`）"),
    ("clarify", "澄清（`clarify` 运行）"),
    ("refusal", "法规拒答（证据不足）"),
    ("not_useful", "差评（反馈 `not_useful`）"),
]


# --------------------------------------------------------------------- helpers
from app.observability.runtime import traced

def parse_ts(value: str | None) -> float | None:
    """`YYYY-MM-DD`（本地零点）或 epoch 秒；空串/None 返回 None。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return time.mktime(time.strptime(text, fmt))
        except ValueError:
            continue
    raise argparse.ArgumentTypeError(f"时间格式无法识别：{value!r}（用 epoch 秒或 YYYY-MM-DD）")


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _rate(value: Any) -> str:
    return "—" if value is None else f"{float(value) * 100:.2f}%"


def _num(value: Any, unit: str = "") -> str:
    if value is None:
        return "—"
    if isinstance(value, float) and not float(value).is_integer():
        return f"{value:.1f}{unit}"
    return f"{int(value)}{unit}"


def _cell(text: Any, limit: int = 200) -> str:
    """Markdown 表格单元：换行压平、`|` 转义，避免问题原文把表格撑破。"""
    flat = " ".join(str(text or "").split()).replace("|", "\\|")
    return flat if len(flat) <= limit else flat[:limit] + "…"


def _verdict(key: str, value: Any, check: dict[str, str], how: str) -> str:
    if value is None:
        return "无数据"
    if how == "observe":
        return "只观察"
    return check.get(key, "—")


# ------------------------------------------------------------------------ cost
def _cost(data: dict[str, Any], store: OpsStore) -> dict[str, Any]:
    """成本一节的数据：运行级 token + 按环节的调用次数/耗时/token。

    **按环节 token 的来源**：`app/agent/trace_sink.py::_tool_call` 把 `llm.called` 事件的
    `usage`（`prompt_tokens` / `completion_tokens`）连同 `status` 一起写进
    `trace_tool_calls.output_summary`，所以按 route 汇总 token 是算得出来的。

    注意两类行：2026-10-08 之前写入的 `llm.called` 行没有 usage 字段，
    离线/规则路径的运行也没有 token。函数按"有 usage 的行"求和，并单独报出有多少行
    没有用量，避免把缺数据当成 0 成本（`route_token_rows` 与 `billed_runs`）。
    """
    runs = data["runs"]
    prompt = sum(int(r.prompt_tokens or 0) for r in runs)
    completion = sum(int(r.completion_tokens or 0) for r in runs)
    measured = [r for r in runs if r.prompt_tokens is not None or r.completion_tokens is not None]
    # token 字段有值但等于 0：这些运行没真正调模型（离线/规则路径），成本一节要说清楚，
    # 否则"有 token 的运行 22/379 次、合计 0"看起来像统计坏了
    billed = [r for r in runs if int(r.prompt_tokens or 0) + int(r.completion_tokens or 0) > 0]
    total_runs = len(runs)
    cost: dict[str, Any] = {
        "prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
        "total_runs": total_runs, "measured_runs": len(measured), "billed_runs": len(billed),
        "avg_total_per_run": round((prompt + completion) / total_runs, 1) if total_runs else None,
        "avg_total_per_measured_run": round((prompt + completion) / len(billed), 1) if billed else None,
        "routes": [], "route_token_rows": 0, "route_note": "", "llm_calls": 0,
    }

    if not getattr(store, "available", False):
        cost["route_note"] = "运维库不可读，按环节的调用统计缺失。"
        return cost
    since, until = data["window"]["since"], data["window"]["until"]
    where = ["c.tool_name = %s", "c.started_at >= %s", "c.started_at < %s"]
    params: list[Any] = ["llm.called", since, until]
    if data["window"].get("tenant_id"):
        where.append("r.tenant_id = %s")
        params.append(data["window"]["tenant_id"])
    try:
        rows = store.execute(
            "SELECT c.input_summary AS i, c.output_summary AS o, c.duration_ms AS ms, c.success AS ok "
            "FROM trace_tool_calls c LEFT JOIN trace_runs r ON r.run_id = c.run_id "
            f"WHERE {' AND '.join(where)}", tuple(params), fetch=True)
    except Exception as exc:  # noqa: BLE001 - 成本统计缺失不影响本周报其它数字
        cost["route_note"] = f"按环节统计失败（{type(exc).__name__}: {exc}）；本节的运行级 token 仍然有效。"
        return cost

    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows or ():
        payload = _loads(row.get("i"))
        output = _loads(row.get("o"))
        route = str(payload.get("route") or "unknown")
        model = str(payload.get("model") or "")
        bucket = buckets.setdefault((route, model), {"calls": 0, "ms": 0.0, "failed": 0,
                                                     "tokens": 0, "prompt_tokens": 0, "completion_tokens": 0})
        bucket["calls"] += 1
        bucket["ms"] += float(row.get("ms") or 0)
        bucket["failed"] += 0 if row.get("ok") else 1
        usage = output.get("usage") if isinstance(output.get("usage"), dict) else {}
        prompt_tokens = int(usage.get("prompt_tokens") or output.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or output.get("completion_tokens") or 0)
        total = prompt_tokens + completion_tokens or int(output.get("total_tokens") or output.get("tokens") or 0)
        if usage or any(key in output for key in ("prompt_tokens", "completion_tokens", "total_tokens", "tokens")):
            cost["route_token_rows"] += 1
            bucket["prompt_tokens"] += prompt_tokens
            bucket["completion_tokens"] += completion_tokens
            bucket["tokens"] += total
    cost["llm_calls"] = sum(b["calls"] for b in buckets.values())
    cost["routes"] = [{"route": route, "model": model, **bucket}
                      for (route, model), bucket in sorted(buckets.items(), key=lambda kv: -kv[1]["calls"])]
    cost["route_tokens"] = sum(b["tokens"] for b in buckets.values())
    if not cost["route_token_rows"]:
        cost["route_note"] = ("按环节的 **token 拆分算不出来**：本窗口 "
                              f"{cost['llm_calls']} 行 `llm.called` 里没有一行带 usage —— "
                              "早期写入的旧行没有这个字段，离线/规则路径的运行本来也没有 token。"
                              "新运行会把 `usage` 写进 output_summary，届时这一列自动出现。")
    return cost


def _loads(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


# ---------------------------------------------------------------------- report
def build(since: float, until: float, *, tenant: str | None = None, top: int = 20,
          compare: bool = True, store: OpsStore | None = None,
          label: str = "") -> dict[str, Any]:
    """取数：本周报需要的全部内容（周报 Markdown 与 --json 用同一份结构）。"""
    ops = store or OpsStore()
    data = ops_report(since, until, tenant_id=tenant or None, top=top, store=ops)
    runs = _runs(since, until, tenant, ops)
    content = {**data, "runs": runs, "cost": _cost({"runs": runs, "window": data["window"]}, ops),
               "label": label, "generated_at": time.time(), "top_limit": top,
               "forbidden_sources": _forbidden_sources(ops, since, until)}
    if compare:
        span = until - since
        previous = ops_report(since - span, since, tenant_id=tenant or None, top=0, store=ops)
        content["previous"] = {"window": previous["window"], "metrics": previous["metrics"],
                               "counts": previous["counts"]}
    return content


def _forbidden_sources(store: OpsStore, since: float, until: float) -> list[dict[str, Any]]:
    """跨租户事件（审计 403）的来源分解。

    “安全 = 0”这一行只看总数会误导：本机窗口里的 403 可能来自租户隔离测试
    （测试租户故意越权读取）。报告里给出
    按租户/接口的分布，试运行期间才能判断到底是真有人在越权还是测试流量。
    """
    if not getattr(store, "available", False):
        return []
    try:
        return store.execute(
            "SELECT tenant_id, endpoint, COUNT(*) AS n FROM audit_events "
            "WHERE ts >= %s AND ts < %s AND status_code = 403 "
            "GROUP BY tenant_id, endpoint ORDER BY n DESC LIMIT 5",
            (since, until), fetch=True) or []
    except Exception:  # noqa: BLE001 - 分解失败不影响报告主体
        return []


def _runs(since: float, until: float, tenant: str | None, store: OpsStore):
    """取一遍原始运行（成本一节要 per-run token；`report()` 不返回 runs）。"""
    from app.trace_repository import TraceRepository

    repository = TraceRepository(store)
    out, offset, page = [], 0, 5000
    while True:
        batch = repository.get_runs_between(since, until, tenant_id=tenant or None, limit=page, offset=offset)
        out += batch
        if len(batch) < page:
            return out
        offset += page


def render(content: dict[str, Any]) -> str:
    """把取数结果排成 Markdown 周报。"""
    window, metrics, counts = content["window"], content["metrics"], content["counts"]
    checks, previous = content.get("target_check") or {}, content.get("previous") or {}
    lines: list[str] = []
    title = f"# 试运行周报{('｜' + content['label']) if content.get('label') else ''}"
    lines += [title, "",
              f"- 时间窗：**{window['since_iso']} → {window['until_iso']}**"
              f"（{window['days']} 天；epoch {int(window['since'])}–{int(window['until'])}，含起不含止）",
              f"- 租户：{window['tenant_id'] or '全部租户'}（按认证上下文，见 §3.1）",
              f"- 数据源：运维库 `yingji_ops`（`trace_runs` / `trace_tasks` / `trace_tool_calls` / "
              f"`audit_events` / `feedback`），指标口径见 `app/ops_report.py`（§6.1）",
              f"- 生成时间：{iso(content['generated_at'])}；生成命令见文末",
              ""]

    # 1. 速览
    breaches = [name for name, verdict in checks.items() if verdict == "未达标"]
    lines += ["## 1. 结论速览", "",
              f"- 运行 {counts['total_runs']} 次：有效回答 {counts['effective_runs']} 次"
              f"（有效回答率 {_rate(metrics['effective_rate'])}，目标 ≥ 80%"
              f"，{checks.get('effective_rate', '无数据')}）",
              f"- 需要关注：{('、'.join(breaches) if breaches else '本次窗口没有未达标项')}",
              f"- 无法回答（`unsupported`）{counts['unsupported_runs']} 次，澄清 {counts['clarify_runs']} 次，"
              f"法规拒答 {counts['insufficient_runs']} 次（法规任务 {counts['regulation_tasks']} 个），"
              f"规则兜底 {counts['fallback_runs']} 次",
              f"- 反馈 {counts['feedback_total']} 条（有用 {counts['feedback_useful']} / 没用 "
              f"{counts['feedback_not_useful']}），好评率 {_rate(metrics['feedback_useful_rate'])}",
              f"- 成本：合计 {_num(content['cost']['total_tokens'])} token，"
              f"每次运行平均 {_num(content['cost']['avg_total_per_run'])} token"
              f"（token > 0 的运行 {content['cost']['billed_runs']}/{content['cost']['total_runs']} 次）",
              f"- 安全：跨租户访问事件 {metrics['cross_tenant_events']} 次（目标 0，"
              f"{checks.get('cross_tenant_events', '—')}）",
              ""]

    # 2. 指标表
    lines += ["## 2. §6.1 指标", "",
              "| 指标 | 定义 | 实测 | 建议目标 | 判定 | 上周同期 |", "| --- | --- | --- | --- | --- | --- |"]
    prev_metrics = (previous.get("metrics") or {})
    for key, name, definition, target, how in METRIC_ROWS:
        value = metrics.get(key)
        shown = _rate(value) if "rate" in key else _num(value, " ms" if key.endswith("_ms") else "")
        compared = _rate(prev_metrics.get(key)) if "rate" in key else _num(
            prev_metrics.get(key), " ms" if key.endswith("_ms") else "")
        lines.append(f"| {name} | {definition} | **{shown}** | {target} | "
                     f"{_verdict(key, value, checks, how)} | {compared if previous else '—'} |")
    lines += ["",
              f"- 状态分布：{_dist(content.get('by_status'))}",
              f"- 意图分布：{_dist(content.get('by_intent'))}",
              f"- 法规任务（拒答率分母，来自 `trace_tasks`）：{counts['regulation_tasks']} 个",
              f"- 跨租户事件（403）来源 Top5：{_forbidden_line(content.get('forbidden_sources'))}",
              ""]
    if previous:
        lines += [f"- 上周同期窗口：{previous['window']['since_iso']} → {previous['window']['until_iso']}"
                  f"，运行 {(previous.get('counts') or {}).get('total_runs', 0)} 次"
                  "（法规拒答率目标为“每周下降”，看这一列）", ""]

    # 3. Top N
    top = content.get("top") or {}
    lines += [f"## 3. Top {content.get('top_limit', 20)} 问题原文（四类）", ""]
    for key, name in TOP_SECTIONS:
        items = top.get(key) or []
        lines += [f"### 3.{TOP_SECTIONS.index((key, name)) + 1} {name}：{len(items)} 条", ""]
        if not items:
            lines += ["（本窗口没有）", ""]
            continue
        lines += ["| # | 时间 | run_id | 问题原文 | 回答开头 / 备注 |", "| --- | --- | --- | --- | --- |"]
        for index, item in enumerate(items, 1):
            extra = item.get("comment") or item.get("note") or item.get("answer_head") or ""
            lines.append(f"| {index} | {item.get('ts_iso') or iso(item.get('ts') or 0)} | `{item.get('run_id')}` | "
                         f"{_cell(item.get('question'), 300)} | {_cell(extra, 160)} |")
        lines.append("")

    # 4. 成本
    cost = content["cost"]
    lines += ["## 4. 成本", "",
              f"- 合计：prompt {_num(cost['prompt_tokens'])} + completion {_num(cost['completion_tokens'])} "
              f"= **{_num(cost['total_tokens'])} token**；"
              f"token 字段有值的运行 {cost['measured_runs']}/{cost['total_runs']} 次"
              f"（其中 token 大于 0 的 {cost['billed_runs']} 次）",
              f"- 每次运行平均 **{_num(cost['avg_total_per_run'])} token**"
              + (f"（按 token > 0 的运行平均：{_num(cost['avg_total_per_measured_run'])} token）"
                 if cost['billed_runs'] else "（本窗口没有 token > 0 的运行，给不出按运行的平均成本）"),
              f"- LLM 调用 {cost['llm_calls']} 次；按环节（`trace_tool_calls` 的 `llm.called`）：", ""]
    if cost["routes"]:
        lines += ["| 环节（route） | 模型 | 调用次数 | prompt token | completion token | 累计耗时 ms | 失败次数 |",
                  "| --- | --- | --- | --- | --- | --- | --- |"]
        for row in cost["routes"]:
            lines.append(f"| {row['route']} | {row['model'] or '—'} | {row['calls']} | "
                         f"{_num(row.get('prompt_tokens'))} | {_num(row.get('completion_tokens'))} | "
                         f"{int(row['ms'])} | {row['failed']} |")
        lines.append("")
    else:
        lines += ["（本窗口没有 `llm.called` 记录：规则路径或离线运行时模型不被调用）", ""]
    if cost["route_token_rows"]:
        route_token_line = (f"- 按环节 token 拆分：合计 {_num(cost.get('route_tokens'))} token，"
                            f"来自 {cost['route_token_rows']} 行带 usage 的 llm.called。")
    else:
        route_token_line = f"- 按环节 token 拆分：{cost['route_note']}"
    lines += [route_token_line, ""]
    if not cost["billed_runs"]:
        lines += [
            "- 说明：本窗口 token 合计为 0——`trace_runs.prompt_tokens/completion_tokens` 是 "
            "`llm.called` 事件里 `usage` 的累加，值为 0 表示这些运行没有真正调用模型"
            "（离线开关 `AI_YINGJI_OFFLINE=1`、规则兜底、或模型失败后降级）。"
            "试运行正式跑起来（模型可用）后这一段才是真实成本；"
            "此时按环节的调用次数与耗时仍然是有效信息。", ""]

    # 5. 备注
    lines += ["## 5. 口径与备注", ""]
    for note in (content.get("notes") or []):
        lines += [f"- {note}"]
    lines += [
        "- 法规拒答率的分母是 `trace_tasks` 里 `task_type = qa_rag_mcp` 的任务数，分子是 "
        "`trace_runs.insufficient`（运行级：一次运行里多个法规任务都拒答也只记 1），这是落库字段的"
        "粒度决定的已知口径，未在代码里偷偷修数。",
        "- 规则兜底率在离线/演示运行里会偏高：`AI_YINGJI_OFFLINE=1` 时模型路由关闭，"
        "`skill.fallback` 必然触发（本机演示数据就是这种情况），看趋势时要注意区分。",
        "- 反馈好评率只在有人点“有用/没用”时才有分母。",
        "- 问题回流：本周人工分类后的 bad case 数量与去向需手工补一行（脚本不猜）。",
        "",
    ]

    # 6. 复现命令
    label_arg = f" --label {content['label']}" if content.get("label") else ""
    tenant_arg = f" --tenant {window['tenant_id']}" if window.get("tenant_id") else ""
    lines += ["## 6. 复现命令", "", "```bash",
              f".venv/bin/python scripts/trial_report.py --since {int(window['since'])} "
              f"--until {int(window['until'])}{tenant_arg} --top {content.get('top_limit', 20)}{label_arg}",
              "```", ""]
    return "\n".join(lines)


def _dist(mapping: dict[str, Any] | None) -> str:
    items = sorted((mapping or {}).items(), key=lambda kv: -kv[1])
    return " · ".join(f"{k} {v}" for k, v in items) if items else "—"


def _forbidden_line(rows: list[dict[str, Any]] | None) -> str:
    if not rows:
        return "—"
    return " · ".join(f"{r.get('tenant_id') or '(无租户)'} {r.get('endpoint')} {r.get('n')}" for r in rows)


# ------------------------------------------------------------------------ main
@traced('scripts.trial_report.main', '生成试运行周报入口')
def main() -> int:
    parser = argparse.ArgumentParser(description="试运行周报（含成本）")
    parser.add_argument("--since", default=None, help="窗口起点：epoch 秒或 YYYY-MM-DD")
    parser.add_argument("--until", default=None, help="窗口终点（不含）：epoch 秒或 YYYY-MM-DD")
    parser.add_argument("--days", type=int, default=7, help="不给 --since/--until 时的默认窗口长度（默认 7）")
    parser.add_argument("--tenant", default="", help="只看一个租户（默认全部；admin 视角）")
    parser.add_argument("--top", type=int, default=20, help="每类问题列前 N 条（默认 20）")
    parser.add_argument("--label", default="", help="报告标题后缀，例如“第 1 周”")
    parser.add_argument("--out", default="", help="Markdown 输出路径，默认 reports/trial/trial-<日期>-<N>d.md")
    parser.add_argument("--json", default="", help="同时把结构化结果写到这个路径")
    parser.add_argument("--no-compare", action="store_true", help="不算上一个等长窗口（环比列）")
    args = parser.parse_args()

    load_dotenv()
    try:
        since = parse_ts(args.since)
        until = parse_ts(args.until)
    except argparse.ArgumentTypeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if since is None or until is None:
        default_since, default_until = default_window(max(1, args.days))
        since = default_since if since is None else since
        until = default_until if until is None else until
    if until <= since:
        print(f"--until 必须大于 --since（{iso(since)} → {iso(until)}）", file=sys.stderr)
        return 2
    span_days = max(1, int(round((until - since) / 86400)))

    store = OpsStore()
    health = store.health()
    if not health.get("available"):
        # 读不到运维库时仍然出报告（空窗），但必须在报告和终端里说清楚
        print(f"警告：运维库 {store.database} 不可读（{health.get('error')}），"
              "报告是空窗，数字不代表真实情况。", file=sys.stderr)

    content = build(since, until, tenant=args.tenant or None, top=max(0, args.top),
                    compare=not args.no_compare, store=store, label=args.label)
    markdown = render(content)

    out = Path(args.out) if args.out else REPORT_DIR / f"trial-{day(until)}-{span_days}d.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(markdown, encoding="utf-8")
    print(markdown)
    print(f"\n报告已写入 {out}（{len(markdown)} 字符）")

    if args.json:
        payload = {k: v for k, v in content.items() if k != "runs"}
        payload["run_ids"] = [r.run_id for r in content["runs"]]
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(f"结构化结果已写入 {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

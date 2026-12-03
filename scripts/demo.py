#!/usr/bin/env python3
"""Run the demo questions through the single Agent and print answers + traces.

Usage:
  .venv/bin/python scripts/demo.py                 # all questions, compact trace
  .venv/bin/python scripts/demo.py --full 7        # question 7 with the full trace JSON
  .venv/bin/python scripts/demo.py --ask "上个月动火作业有多少次"
  .venv/bin/python scripts/demo.py --json out.json # also write every response to a file
  .venv/bin/python scripts/demo.py --no-sink       # do not persist these runs to the ops database

跑一次 demo.py 后运行的统计字段都能在运维库中查到，所以默认把运行
写进运维库（`PersistentTraceSink`），并打印每题的 run_id，便于按 id 回查（`yingji_ops.trace_runs`
或 `scripts/trial_report.py`）。每题用独立 session（`demo-1`…）：这 9 题是互不相关的问题，
共用一个 session 会被多轮追问当成同一会话的续问。

Environment: model routes from config/models.yaml (AI_YINGJI_OFFLINE=1 disables online models; explicit AI_YINGJI_RULE_TEST_MODE=1 enables test rules);
SQL_EXECUTOR=local_mirror runs SQL on the dev SQLite mirror instead of MySQL.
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
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.agent.factory import build_service  # noqa: E402
from app.agent.trace_sink import PersistentTraceSink  # noqa: E402

QUESTIONS = [
    ("单指标", "全市现在有多少家企业？"),
    ("分组统计", "按隐患等级统计未整改的隐患数量"),
    ("时间 + 类型", "上个月动火作业有多少次，其中特级动火多少？"),
    ("明细", "列出最近10条特殊作业超期报警"),
    ("单法规", "重大危险源的辨识和评估有什么要求？"),
    ("组合（无依赖）", "涉及高危工艺的企业有多少家，相关监管规定是什么？"),
    ("组合（有依赖）", "哪些企业重大隐患最多？这些隐患按规定应当如何处置？"),
    ("澄清", "帮我查一下那个企业的情况"),
    ("无证据", "新能源汽车充电桩的消防规定是什么？"),
]

KEYS = ("decision", "reason", "capability", "status", "latency_ms", "skill", "route", "model", "metric_name",
        "row_count", "retrieval_mode", "generate_backend", "compose_backend", "fallback_reason", "bound_from", "error")


from app.observability.runtime import traced

def compact(event: dict) -> str:
    parts = []
    for k in KEYS:
        v = event.get(k)
        if v not in (None, "", [], {}):
            parts.append(f"{k}={json.dumps(v, ensure_ascii=False)[:90]}")
    return f"  {event['seq']:>2} {event['t_ms']:>6}ms {event['phase']:<15} {event['event']:<28} " + " ".join(parts)


def show(agent, label: str, question: str, full: bool, session_id: str | None = None) -> dict:
    started = time.monotonic()
    r = agent.run_local(question, transport="script", session_id=session_id)
    elapsed = time.monotonic() - started
    print("=" * 100)
    print(f"[{label}] {question}")
    intent, plan = r["intent"] or {}, r["plan"] or {}
    print(f"status={r['status']} phase={r['phase']} loops={r['loop_count']} {elapsed:.1f}s | "
          f"intent={intent.get('intent')}({intent.get('decision_source')}) route={plan.get('route_type')}({plan.get('decision_source')}) "
          f"compose={r['compose_backend']} | run_id={r['run_id']}")
    for t in r["results"]:
        obs = t["observation"] or {}
        src = (obs.get("data") or {}).get("decision_source") or (obs.get("data") or {}).get("generate_backend") or ""
        print(f"  task {t['capability']:<34} {t['status']:<9} {obs.get('backend', ''):<20} {src:<8} | {t['task_question']}")
    print("-" * 100)
    print(r["answer"])
    print("-" * 100)
    if full:
        print(json.dumps(r["trace"], ensure_ascii=False, indent=1))
    else:
        for e in r["trace"]:
            print(compact(e))
    return r


@traced('scripts.demo.main', '运行演示问题入口')
def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ask")
    parser.add_argument("--full", type=int, help="1-based index of a question to print with the full trace")
    parser.add_argument("--json", help="write all responses to this file")
    parser.add_argument("--no-sink", action="store_true", help="不把运行写入运维库（默认写入）")
    args = parser.parse_args()

    sink = None if args.no_sink else PersistentTraceSink()
    agent = build_service(trace_sink=sink)
    print(f"models: {json.dumps(agent.gateway.describe()['routes'], ensure_ascii=False)}")
    print(f"sql executor: {agent.registry.get('sql_query_business_metrics_skill').describe()['executor']}; "
          f"offline={os.getenv('AI_YINGJI_OFFLINE', '')}; trace sink={sink.stats() if sink else 'off'}")
    items = [("自定义", args.ask)] if args.ask else QUESTIONS
    if args.full and not args.ask:
        items = [QUESTIONS[args.full - 1]]
    responses = [show(agent, label, q, bool(args.full), session_id=f"demo-{i}")
                 for i, (label, q) in enumerate(items, start=1)]
    print("=" * 100)
    for (label, q), r in zip(items, responses):
        print(f"{r['status']:<16} {label:<10} {q}")
    if sink:
        print(f"trace sink: {json.dumps(sink.stats(), ensure_ascii=False, default=str)}")
    if args.json:
        Path(args.json).write_text(json.dumps(responses, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())

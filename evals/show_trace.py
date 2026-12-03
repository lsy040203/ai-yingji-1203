#!/usr/bin/env python3
"""按时间顺序查看评测批次中某些题的完整运行轨迹（中文节点名）。

用法：
  python3.12 evals/show_trace.py --batch 20261102-formal 数查06 法规07
  python3.12 evals/show_trace.py --batch 20261102-formal 多轮04 --all-events   # 含“观测采集不完整”等采集事件
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from evalkit import common  # noqa: E402

FIELDS = ('route', 'model', 'mode', 'status', 'latency_ms', 'row_count', 'evidence_count', 'usage')


def main(argv=None):
    parser = argparse.ArgumentParser(description='查看评测批次中指定用例的中文运行轨迹')
    parser.add_argument('--batch', required=True)
    parser.add_argument('cases', nargs='+', help='用例编号，如 数查06 多轮04')
    parser.add_argument('--all-events', action='store_true', help='同时显示观测采集类事件')
    args = parser.parse_args(argv)
    wanted = set(args.cases)
    rows = [r for r in common.read_jsonl(common.RUNS_ROOT / args.batch / 'runs.jsonl') if r['case_id'] in wanted]
    if not rows:
        raise SystemExit('批次中没有这些用例的运行记录')
    for r in rows:
        response = r.get('response') or {}
        print(f"=== {r['case_id']} 第{r['turn']}轮：{r['question']}")
        print(f"    终态 {r['status']}  耗时 {r['latency_s']}s  运行编号 {r['run_id']}  Trace 编号 {r.get('trace_id')}")
        for event in response.get('trace') or []:
            if event['event'] == 'trace.collection.error' and not args.all_events:
                continue
            extra = {k: event[k] for k in FIELDS if k in event}
            print(f"  {event.get('seq'):>3} {str(event.get('t_ms', '')):>6}ms  {event.get('node_zh') or event['event']:<16} "
                  f"{json.dumps(extra, ensure_ascii=False) if extra else ''}")
        if r.get('error'):
            print(f"  错误：{r['error']}")
        print(f"  回答：{(response.get('answer') or '（无）').strip()}\n")
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except common.ConfigError as exc:  # missing configuration: a message, not a traceback
        raise SystemExit(str(exc))

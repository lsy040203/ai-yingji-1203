#!/usr/bin/env python3
"""执行评测批次：作为外部客户端，通过 HTTP 接口把冻结用例逐条提交给被测系统，保存每轮完整返回与客户端计时。

  * 发给被测系统的只有用户问题；金标、路由标签和证据定位不随题目发送。
  * 单轮题每题新会话；多轮题每组独立会话，组内连续提交，使用系统真实的上一轮回答与会话状态。
  * 计时从提交请求前开始，到收到完整答案与终态结束（秒）；限流等待不计入时延，单独记录。
  * 正式批次要求：全部用例、真实业务模型（非规则测试模式）、业务数据与法规切块与冻结时一致、
    评测账号可读取运行轨迹且数据范围为全市；批次内被测系统配置不得变化。

执行逻辑在 evalkit/engine.py 的 run_batch()（支持环境参数、进度回调与停止信号）。

输出 evals/runs/<批次>/：
  batch.json   批次参数、被测系统配置指纹（来自 /v1/status）、冻结清单摘要、数据快照、起止时间
  runs.jsonl   每轮一行：用例、轮次、重复序号、会话/运行/Trace 编号、计时、终态、完整返回

用法（先启动被测系统服务，并在 evals/.env 配置接口地址与评测账号）：
  python3.12 evals/run.py --batch 20261102-formal
  python3.12 evals/run.py --batch dbg --mode debug --only 数查01,多轮01
  python3.12 evals/run.py --batch 20261102-formal --resume
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from evalkit import common, engine  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description='执行评测批次（HTTP 客户端，逐轮记录）')
    parser.add_argument('--batch', required=True, help='批次名，输出到 evals/runs/<批次>/')
    parser.add_argument('--mode', choices=('formal', 'debug'), default='formal',
                        help='formal=正式批次（全部用例，条件全部满足）；debug=调试批次')
    parser.add_argument('--only', default=None, help='逗号分隔的用例编号（仅 debug）')
    parser.add_argument('--repeat', type=int, default=1, help='每项用例的固定重复次数（执行前确定，报告全部运行）')
    parser.add_argument('--case-timeout', type=float, default=180.0, help='客户端单轮等待上限（秒）')
    parser.add_argument('--concurrency', type=int, default=1,
                        help='跨用例并发数（默认 1）；多轮组内始终顺序执行，并发会改变时延口径')
    parser.add_argument('--resume', action='store_true', help='续跑：跳过 runs.jsonl 中已完整记录的用例/重复')
    args = parser.parse_args(argv)

    selected = [case_id.strip() for case_id in args.only.split(',') if case_id.strip()] if args.only else None
    try:
        result = engine.run_batch(args.batch, mode=args.mode, selected_cases=selected, repeat=args.repeat,
                                  case_timeout_s=args.case_timeout, resume=args.resume, concurrency=args.concurrency,
                                  log=lambda line: print(line, file=sys.stderr, flush=True))
    except engine.EngineError as exc:
        raise SystemExit(str(exc))
    return result['exit_code']


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except common.ConfigError as exc:  # missing configuration: a message, not a traceback
        raise SystemExit(str(exc))

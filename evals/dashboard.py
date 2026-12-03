#!/usr/bin/env python3
"""生成评测看板（评分时会自动生成；修改评分结果或人工复核后可单独重新生成）。

  evals/runs/<批次>/dashboard.html   单批次看板：指标总览、分类型结果、路由混淆矩阵、满意度分布、
                                     时延分布、tokens、逐题明细（问题、标准答案、系统返回、评分理由、中文运行轨迹）
  evals/runs/index.html              全部批次汇总与指标变化

用法：
  python3.12 evals/dashboard.py --batch 20261102-formal
  python3.12 evals/dashboard.py --all          # 重新生成全部已评分批次与汇总页
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from evalkit import common, dashboard  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description='生成评测看板')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--batch', help='批次名')
    group.add_argument('--all', action='store_true', help='全部已评分批次')
    args = parser.parse_args(argv)
    manifest, cases = common.load_frozen()
    batches = ([p.parent for p in sorted(common.RUNS_ROOT.glob('*/report.json'))] if args.all
               else [common.RUNS_ROOT / args.batch])
    for out in batches:
        if not (out / 'report.json').exists():
            raise SystemExit(f'{out.name} 尚未评分：先运行 python3.12 evals/score.py --batch {out.name}')
        print(f'看板：{dashboard.write_batch_dashboard(out, manifest, cases)}')
    print(f'汇总：{dashboard.write_index(common.RUNS_ROOT)}')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except common.ConfigError as exc:  # missing configuration: a message, not a traceback
        raise SystemExit(str(exc))

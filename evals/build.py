#!/usr/bin/env python3
"""冻结评测集：执行独立参考查询生成 SQL 标准结果，核验法规证据原文，核对配额与分母。

输入 evals/datasets/v1/dataset.yaml，输出 evals/datasets/v1/frozen/：
  cases.jsonl     每项用例一行：路由金标、SQL 标准结果、RAG 必要证据组、答案要点与禁止断言
  manifest.json   业务基准日、业务数据快照摘要、法规切块版本、分母与配额核对结果
  readiness.json  每项用例是否就绪及原因；未就绪用例不进入正式批次，单列而不删除
  history/<冻结时间>/  重新冻结前的上一版（已执行的批次仍按其执行时的版本评分）

冻结逻辑在 evalkit/engine.py 的 freeze_dataset()：先归档上一版，再写临时目录后整体替换，
失败时当前冻结版本保持不变。SQL 标准结果只来自本脚本执行的参考查询。
退出码：全部就绪 0，否则 1。

用法（在项目根目录）：
  python3.12 evals/build.py
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from evalkit import common, engine  # noqa: E402


def main(argv=None):
    argparse.ArgumentParser(description='冻结评测集（执行参考查询、核验证据、核对配额）').parse_args(argv)
    try:
        result = engine.freeze_dataset()
    except common.ConfigError as exc:
        raise SystemExit(str(exc))
    print('\n'.join(result['summary_lines']))
    return 0 if result['formal_batch_allowed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())

#!/usr/bin/env python3
"""给评测批次评分并出报告。各指标使用各自的分母，不合成总分；分母由冻结金标决定，
误路由、漏任务、失败与超时的目标仍保留在分母中。

  路由准确率      按实际执行的工具调用推断工具路径（SQL / RAG / SQL+RAG / 澄清 / 直接回答 / 无有效输出），与金标路径一致才记 1
  SQL 准确率      最终采用查询的执行结果与参考结果一致才记 1（不比较 SQL 字符串）
  RAG Recall@5    送入答案生成的前 5 条证据（按截断后正文）命中的必要证据组比例，按目标取平均
  RAG 满意度      评分模型按 1–5 分锚点打分；人工复核可覆盖单项并保留原始模型分；评分失败记待评分
  tokens         业务 LLM 的 input+output tokens；任一调用缺少 usage 即该运行计量缺失，不填 0
  模型调用次数     实际出站请求（按调用编号去重），含重试与备用模型，分列 LLM / Embedding / 重排
  时延           客户端计时；单轮、多轮每轮、多轮整组分别给均值、P50 与 P95（最近秩法），失败终止耗时另列

评分逻辑在 evalkit/engine.py 的 score_batch()：默认复用 judgments.jsonl 的评分缓存，
命中缓存不调用评分模型（人工复核后重新评分不新增模型调用）。

输入 evals/runs/<批次>/runs.jsonl，输出同目录：
  report.md / report.json   结果表、五类路由混淆表、分类型结果、失败记录（含中文节点、运行与 Trace 编号）
  scores.jsonl              逐轮、逐目标评分明细
  judgments.jsonl           评分模型原始输出（缓存；重复评分不重复调用）
  review_sample.jsonl       人工抽查清单（随机样本与定向样本分别标注）
  dashboard.html            看板（同时更新 evals/runs/index.html 批次汇总）
人工复核结论写入同目录 manual_reviews.jsonl，每行 {"target_key": ..., "score": 1-5, "reviewer": ..., "note": ...}。

用法：
  python3.12 evals/score.py --batch 20261102-formal
  python3.12 evals/score.py --batch dbg --skip-judge
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from evalkit import common, engine  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description='评测评分与报告')
    parser.add_argument('--batch', required=True)
    parser.add_argument('--judge-model', default=common.setting('EVAL_JUDGE_MODEL', 'qwen3.8-max'),
                        help='满意度评分模型（批次内固定；默认取 EVAL_JUDGE_MODEL）')
    parser.add_argument('--skip-judge', action='store_true', help='不调用评分模型，满意度全部记为待评分')
    parser.add_argument('--rejudge', action='store_true', help='忽略评分缓存，全部重新评分')
    parser.add_argument('--review-random', type=int, default=10, help='人工抽查随机样本数（执行前确定）')
    parser.add_argument('--seed', type=int, default=20261101, help='随机抽样种子')
    args = parser.parse_args(argv)

    try:
        result = engine.score_batch(args.batch, skip_judge=args.skip_judge, rejudge=args.rejudge,
                                    judge_model=args.judge_model, review_random=args.review_random, seed=args.seed)
    except engine.EngineError as exc:
        raise SystemExit(str(exc))
    print(result['markdown'].split('\n## 失败记录')[0])
    print(f'报告：{result["report_path"]}', file=sys.stderr)
    print(f'看板：{result["dashboard_path"]}', file=sys.stderr)
    print(f'批次汇总：{result["index_path"]}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except common.ConfigError as exc:  # missing configuration: a message, not a traceback
        raise SystemExit(str(exc))

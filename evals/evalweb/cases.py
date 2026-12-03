"""用例详情数据服务层。

职责（全部只读）：
  * 从 evals/runs/<批次>/runs.jsonl **流式过滤**目标用例与重复次数，组装逐轮数据：
    问题、系统回答（response.answer）、此前对话（多轮题前面轮次的系统真实回答）、
    送入答案生成的证据（response.results[].observation.evidence）、路由模式与能力、
    终态、时延、tokens、运行轨迹事件数（轨迹步骤详情见 traces.py）；
  * 关联 evals/datasets/v1/frozen/cases.jsonl 金标：标准答案与答案要点、禁止断言、
    必要证据组与金标原文、SQL 标准结果与参考 SQL；
  * 关联评分数据：scores.jsonl（路由 / SQL / RAG 目标、召回、模型分与中文节点）、
    judgments.jsonl（模型分、原始分、要点检查、问题摘录、评分理由）、report.json
    （批次失败记录中的中文节点）、manual_reviews.jsonl（人工复核，若存在）；
  * 404 语义：未知批次、批次内不存在该用例、该用例没有指定重复次数 → CaseNotFoundError；
    重复次数参数不合法 → CaseError（API 映射 400）。

边界：
  * 不修改 evals/runs/ 下任何真实批次文件，不写平台数据库；
  * 不导入被测系统代码，不引入第三方依赖，不做账号权限；
  * 返回字典只含可 JSON 序列化的数据，页面渲染与全部转义在 ui.py 完成。
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from evalkit import common

from . import results, store

LOG = logging.getLogger('evalweb.cases')

RUNS_ROOT = common.RUNS_ROOT
RUNS_FILENAME = 'runs.jsonl'
SCORES_FILENAME = 'scores.jsonl'
JUDGMENTS_FILENAME = 'judgments.jsonl'
REPORT_FILENAME = 'report.json'
BATCH_DOC_FILENAME = 'batch.json'
MANUAL_REVIEWS_FILENAME = 'manual_reviews.jsonl'
REVIEW_SAMPLE_FILENAME = 'review_sample.jsonl'

FAILURE_METRIC_SHORT = dict(results.FAILURE_METRIC_LABELS)
_FAILURE_METRIC_ORDER = {name: index for index, name in enumerate(FAILURE_METRIC_SHORT)}
# 仅用于页面展示的 SQL 查询行数上限（避免超大结果把页面撑爆；原始行数仍从 scores 读取）。
_SQL_ACTUAL_ROWS_LIMIT = 20
_GOLD_ROWS_LIMIT = 50
_REPEAT_RE = re.compile(r'[0-9]{1,6}')


class CaseError(RuntimeError):
    """用例详情可预期的业务错误：API 层据此映射 400 / 404。"""

    status = 400
    code = 'validation_error'

    def __init__(self, message):
        super().__init__(message)


class CaseNotFoundError(CaseError):
    """批次 / 用例 / 重复次数不存在（HTTP 404）。"""

    status = 404
    code = 'not_found'


# ------------------------------------------------------------------ 基础读取
def _read_json(path: Path):
    """读取 JSON 对象；不存在或损坏时返回 None（只读、容错）。"""
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return None
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        LOG.warning('用例详情读取到非法 JSON：%s', path)
        return None
    return data if isinstance(data, dict) else None


def _iter_jsonl(path: Path):
    """逐行读取 JSONL（流式、坏行跳过），不修改文件。"""
    try:
        stream = path.open('r', encoding='utf-8')
    except OSError:
        return
    with stream:
        for line in stream:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except (TypeError, ValueError):
                continue
            if isinstance(row, dict):
                yield row


def _as_int(value, default=None):
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_repeat(value) -> int:
    """重复次数参数：None/空 → 1；非正整数 → CaseError（API 400）。"""
    if value is None:
        return 1
    text = str(value).strip()
    if not text:
        return 1
    if not _REPEAT_RE.fullmatch(text):
        raise CaseError('重复次数必须是正整数：' + text[:20])
    repeat = int(text)
    if repeat < 1:
        raise CaseError('重复次数必须大于等于 1：' + text[:20])
    return repeat


def _check_case_id(case_id) -> str:
    """用例编号合法性检查（防路径注入；用例编号不允许包含路径分隔符）。"""
    if not isinstance(case_id, str):
        raise CaseNotFoundError('用例不存在：' + str(case_id)[:80])
    text = case_id.strip()
    if not text or len(text) > 128 or any(ch in text for ch in ('/', '\\', '\x00')):
        raise CaseNotFoundError('用例不存在：' + (case_id[:80] if isinstance(case_id, str) else ''))
    return text


def _batch_directory(batch_name) -> Path:
    """批次目录：批次名不合法或目录不存在 → CaseNotFoundError（404）。"""
    if not isinstance(batch_name, str) or not batch_name.strip():
        raise CaseNotFoundError('批次不存在：' + repr(batch_name)[:80])
    try:
        label = common.check_batch_name(batch_name.strip())
    except common.ConfigError:
        raise CaseNotFoundError('批次不存在：' + repr(batch_name)[:80]) from None
    directory = RUNS_ROOT / label
    if not directory.is_dir():
        raise CaseNotFoundError('批次不存在：' + label)
    return directory


def _batch_source(name) -> str:
    """批次来源：平台批次（batches 表有记录）→ platform，否则命令行批次。"""
    try:
        row = store.query_one('SELECT name FROM batches WHERE name = ?', (name,))
    except Exception as exc:  # noqa: BLE001 - 数据库不可用时仍可查看命令行批次
        LOG.warning('读取平台批次失败（%s），按命令行批次处理：%s', name, exc)
        row = None
    return results.SOURCE_PLATFORM if row is not None else results.SOURCE_COMMAND


def _status_label(status) -> str:
    text = str(status or '')
    if text.startswith('http_'):
        return '接口错误 ' + text[5:]
    return results.RUN_STATUS_LABELS.get(text, text or '未执行')


def _path_label(path) -> str:
    return common.PATH_ZH.get(path, common.MODE_ZH.get(path, path or '—'))


def _capabilities_text(capabilities) -> str:
    items = [str(item) for item in capabilities or [] if item]
    return '、'.join(items) if items else '—'


def _actual_capabilities(response) -> list:
    """实际能力（未评分批次兜底）：优先结果能力，其次计划任务能力。"""
    caps = set()
    for result in (response or {}).get('results') or []:
        capability = result.get('capability') if isinstance(result, dict) else None
        if capability:
            caps.add(common.CAPABILITY_CODES.get(capability, capability))
    tasks = (((response or {}).get('plan') or {}).get('candidate_solution') or {}).get('tasks') or []
    for task in tasks:
        capability = task.get('capability') if isinstance(task, dict) else None
        if capability:
            caps.add(common.CAPABILITY_CODES.get(capability, capability))
    return sorted(item for item in caps if item)


# ------------------------------------------------------------------ 金标
def _load_frozen(dataset_sha256):
    """按批次执行时的冻结评测集指纹加载金标（找不到时退回当前冻结版本）。"""
    try:
        if dataset_sha256:
            manifest, cases = common.load_frozen_for(str(dataset_sha256))
        else:
            manifest, cases = common.load_frozen()
    except (common.ConfigError, OSError, ValueError) as exc:
        LOG.warning('读取冻结评测集金标失败：%s', exc)
        return {}, {}
    manifest = manifest if isinstance(manifest, dict) else {}
    return manifest, {str(case.get('id')): case for case in cases if isinstance(case, dict)}


def _gold_text(gold) -> str:
    """SQL 金标的标准结果文本（与离线看板口径一致）。"""
    compare = gold.get('compare')

    def row(cells):
        return ' | '.join('／'.join(str(option) for option in options) for options in cells)

    columns = ' | '.join(str(column) for column in gold.get('columns') or [])
    if compare == 'scalar':
        return f"标准值：{gold.get('value')}"
    if compare in ('rows', 'keyset'):
        head = '列：' + columns + ('（不要求顺序）' if compare == 'rows' else '（按条目集合比较，不要求顺序）')
        return '\n'.join([head] + [row(row_cells) for row_cells in (gold.get('rows') or [])[:20]])
    if compare == 'ordered':
        lines = ['列：' + columns + f"；取前 {gold.get('limit')} 行"
                 + ('（可多返回其余行，前几行须正确）' if gold.get('allow_extra_rows') else '')]
        lines += ['必须出现：' + row(row_cells) for row_cells in (gold.get('must_rows') or [])]
        pool = gold.get('tie_pool') or []
        lines += ['并列可选：' + row(row_cells) for row_cells in pool[:50]]
        if len(pool) > 50:
            lines.append(f'……其余 {len(pool) - 50} 行并列可选行未列出')
        if gold.get('tie_note'):
            lines.append(str(gold['tie_note']))
        return '\n'.join(lines)
    return ''


def _gold_sql_payload(gold) -> dict:
    payload = {
        'compare': gold.get('compare'),
        'columns': gold.get('columns') or [],
        'rows': (gold.get('rows') or [])[:_GOLD_ROWS_LIMIT],
        'value': gold.get('value'),
        'row_count': gold.get('row_count'),
        'reference_sql': gold.get('reference_sql'),
        'limit': gold.get('limit'),
        'tie_note': gold.get('tie_note'),
    }
    payload['text'] = _gold_text(gold)
    return payload


def _gold_rag_payload(gold) -> dict:
    groups = []
    for group in gold.get('groups') or []:
        if not isinstance(group, dict):
            continue
        any_of = [{'chunk': item.get('chunk'), 'text': item.get('text')}
                  for item in group.get('any_of') or [] if isinstance(item, dict)]
        groups.append({'point': group.get('point'), 'any_of': any_of})
    evidence_texts = [{'chunk': str(chunk), 'text': text}
                      for chunk, text in (gold.get('evidence_texts') or {}).items()]
    return {
        'retrieval_question': gold.get('retrieval_question'),
        'answer_points': gold.get('answer_points') or [],
        'forbidden': gold.get('forbidden') or [],
        'groups': groups,
        'evidence_texts': evidence_texts,
        'depends_on': gold.get('depends_on'),
    }


# ------------------------------------------------------------------ 逐目标结果
def _sql_target(target_id, gold, score_row) -> dict:
    score_row = score_row or {}
    gold = gold or {}
    return {
        'kind': 'sql',
        'target': target_id,
        'scored': bool(score_row),
        'correct': bool(score_row.get('correct')) if score_row else None,
        'reason': score_row.get('reason'),
        'node_zh': score_row.get('node_zh'),
        'requirement': score_row.get('requirement') or gold.get('requirement'),
        'gold': _gold_sql_payload(gold) if gold else None,
        'actual_sql': score_row.get('actual_sql') or [],
        'actual_rows': (score_row.get('actual_rows') or [])[:_SQL_ACTUAL_ROWS_LIMIT],
    }


def _rag_target(target_id, gold, score_row, judgment, manual) -> dict:
    score_row = score_row or {}
    gold = gold or {}
    judgment = judgment or {}
    output = judgment.get('output') if isinstance(judgment.get('output'), dict) else {}
    groups = score_row.get('groups')
    if not isinstance(groups, list) or not groups:
        groups = [{'point': group.get('point'), 'hit': False, 'hit_by': None}
                  for group in (gold.get('groups') or []) if isinstance(group, dict)]
    return {
        'kind': 'rag',
        'target': target_id,
        'scored': bool(score_row),
        'recall_at_5': score_row.get('recall_at_5'),
        'groups': groups,
        'top5_chunks': score_row.get('top5_chunks') or [],
        'final_score': score_row.get('final_score'),
        'model_score': score_row.get('model_score'),
        'raw_score': judgment.get('raw_score', score_row.get('raw_score')),
        'manual_review': score_row.get('manual_review'),
        'manual': ({'score': manual.get('score'), 'reviewer': manual.get('reviewer'),
                    'note': manual.get('note')} if isinstance(manual, dict) else None),
        'satisfaction_status': score_row.get('satisfaction_status'),
        'judge_model': score_row.get('judge_model') or judgment.get('judge_model'),
        'judge_reason': score_row.get('judge_reason') or output.get('reason'),
        'judge_error': score_row.get('judge_error') or judgment.get('error'),
        'node_zh': score_row.get('node_zh'),
        'refused': score_row.get('refused'),
        'illegal_citations': score_row.get('illegal_citations'),
        'point_checks': [item for item in output.get('point_checks') or [] if isinstance(item, dict)],
        'problems': [item for item in output.get('problems') or [] if isinstance(item, dict)],
        'judge_flags': {
            'major_fact_error': output.get('major_fact_error'),
            'fabricated_or_core_wrong': output.get('fabricated_or_core_wrong'),
            'refused_answerable': output.get('refused_answerable'),
        },
        'gold': _gold_rag_payload(gold) if gold else None,
    }


def _merge_targets(gold_turn, sql_rows, rag_rows, judgments, manual_reviews) -> list:
    """金标目标顺序为主，追加评分里存在但金标没有的目标（金标缺失时仍可展示评分）。"""
    sql_by_target = {str(row.get('target')): row for row in sql_rows}
    rag_by_target = {str(row.get('target')): row for row in rag_rows}
    targets = []
    used = set()
    for raw in (gold_turn or {}).get('targets') or []:
        if not isinstance(raw, dict):
            continue
        target_id, kind = raw.get('id'), raw.get('kind')
        gold = raw.get('gold') or {}
        if kind == 'sql':
            targets.append(_sql_target(target_id, gold, sql_by_target.get(str(target_id))))
        elif kind == 'rag':
            row = rag_by_target.get(str(target_id)) or {}
            target_key = row.get('target_key') or ''
            targets.append(_rag_target(
                target_id, gold, row,
                judgments.get(target_key) if target_key else None,
                manual_reviews.get(target_key) if target_key else None))
        else:
            continue
        used.add((kind, str(target_id)))
    for row in sql_rows:
        target_id = str(row.get('target'))
        if ('sql', target_id) not in used:
            targets.append(_sql_target(target_id, {}, row))
    for row in rag_rows:
        target_id = str(row.get('target'))
        if ('rag', target_id) not in used:
            target_key = str(row.get('target_key') or '')
            targets.append(_rag_target(
                target_id, {}, row, judgments.get(target_key) if target_key else None,
                manual_reviews.get(target_key) if target_key else None))
    return targets


# ------------------------------------------------------------------ 证据 / 回答 / 轨迹
def _evidence_item(item) -> dict:
    return {
        'n': item.get('n'),
        'chunk_id': item.get('chunk_id'),
        'doc_id': item.get('doc_id'),
        'title': item.get('title'),
        'doc_no': item.get('doc_no'),
        'issuer': item.get('issuer'),
        'citation': item.get('citation'),
        'snippet': item.get('snippet') or '',
        'relevance': item.get('relevance'),
        'rerank_score': item.get('rerank_score'),
    }


def _turn_evidence(response) -> list:
    """送入答案生成的证据：优先逐任务 results[].observation.evidence，按 chunk 去重。

    某次运行没有逐任务证据时，退回顶层 response.evidence（合并后的证据）。
    """
    evidence, seen = [], set()

    def add(items):
        for item in items or []:
            if not isinstance(item, dict):
                continue
            chunk = item.get('chunk_id')
            key = chunk or f"{item.get('title')}|{item.get('citation')}|{item.get('n')}"
            if key in seen:
                continue
            seen.add(key)
            evidence.append(_evidence_item(item))

    for result in (response or {}).get('results') or []:
        if isinstance(result, dict) and result.get('capability') == common.RAG_CAPABILITY:
            add((result.get('observation') or {}).get('evidence'))
    if not evidence:
        add((response or {}).get('evidence'))
    return evidence


def _turn_search(response):
    """RAG 检索元信息（证据数 / 召回模式 / 重排），多任务时汇总各任务证据数。"""
    items = []
    for result in (response or {}).get('results') or []:
        if not isinstance(result, dict) or result.get('capability') != common.RAG_CAPABILITY:
            continue
        data = (result.get('observation') or {}).get('data') or {}
        search = data.get('search') if isinstance(data.get('search'), dict) else None
        if not search:
            continue
        rerank = search.get('rerank') if isinstance(search.get('rerank'), dict) else {}
        items.append({
            'evidence_count': search.get('evidence_count'),
            'retrieval_mode': search.get('retrieval_mode'),
            'latency_ms': search.get('latency_ms'),
            'collection': search.get('collection'),
            'dense_hits': search.get('dense_hits'),
            'bm25_hits': search.get('bm25_hits'),
            'fused_hits': search.get('fused_hits'),
            'rerank': {'enabled': rerank.get('enabled'), 'model': rerank.get('model'),
                       'status': rerank.get('status'), 'returned': rerank.get('returned')},
        })
    if not items:
        return None
    return {
        'tasks': len(items),
        'evidence_count': sum(item.get('evidence_count') or 0 for item in items),
        'retrieval_mode': items[0].get('retrieval_mode'),
        'latency_ms': sum(item.get('latency_ms') or 0 for item in items) or None,
        'collection': items[0].get('collection'),
        'dense_hits': sum(item.get('dense_hits') or 0 for item in items) or None,
        'bm25_hits': sum(item.get('bm25_hits') or 0 for item in items) or None,
        'fused_hits': sum(item.get('fused_hits') or 0 for item in items) or None,
        'rerank': items[0].get('rerank'),
    }


# ------------------------------------------------------------------ 逐轮组装
def _route_view(response, gold_turn, route_row) -> dict:
    gold_route = (gold_turn or {}).get('route') or {}
    route_row = route_row or {}
    expected = route_row.get('expected_path') or (common.expected_tool_path(gold_turn) if gold_turn else None)
    if route_row.get('actual_path'):
        actual = route_row['actual_path']
    elif response:
        actual = common.infer_tool_path({'outcome': 'returned', 'status': response.get('status'),
                                         'response': response})
    else:
        actual = None
    expected_caps = route_row.get('expected_capabilities')
    if expected_caps is None:
        expected_caps = gold_route.get('capabilities') or []
    actual_caps = route_row.get('actual_capabilities')
    if actual_caps is None:
        actual_caps = _actual_capabilities(response)
    correct = route_row.get('correct') if route_row else None
    return {
        'expected': expected,
        'actual': actual,
        'expected_label': _path_label(expected),
        'actual_label': _path_label(actual),
        'expected_capabilities': list(expected_caps or []),
        'actual_capabilities': list(actual_caps or []),
        'correct': correct,
        'scored': bool(route_row),
    }


def _turn_cost(run_score, run) -> dict:
    """逐轮成本：优先 scores.jsonl 的 run 行，其次 runs.jsonl 原始行。"""
    run_score = run_score or {}
    run = run or {}
    return {
        'latency_s': run_score.get('latency_s', run.get('latency_s')),
        'throttle_wait_s': run_score.get('throttle_wait_s', run.get('throttle_wait_s')),
        'tokens_observed': run_score.get('llm_tokens_observed'),
        'tokens_prompt': run_score.get('llm_prompt_tokens'),
        'tokens_completion': run_score.get('llm_completion_tokens'),
        'tokens_complete': bool(run_score.get('tokens_complete')),
        'tokens_missing_routes': run_score.get('llm_usage_missing_routes') or [],
        'requests': run_score.get('requests') or {},
        'requests_total': run_score.get('requests_total'),
        'complete': bool(run_score.get('complete')) if run_score else None,
    }


def _build_turn(*, run, gold_turn, turn_no, route_row, sql_rows, rag_rows, failures,
                judgments, manual_reviews, history, repeat) -> dict:
    run = run or {}
    response = run.get('response') if isinstance(run.get('response'), dict) else {}
    question = run.get('question') or (gold_turn or {}).get('question') or ''
    answer = response.get('answer')
    route = _route_view(response, gold_turn, route_row)
    targets = _merge_targets(gold_turn, sql_rows, rag_rows, judgments, manual_reviews)
    # 运行明细（scores.jsonl 的 run 行）由调用方通过 _run_score 传入，避免额外读取。
    cost = _turn_cost(run.get('_run_score') or {}, run)
    status = run.get('status') or response.get('status') or ''
    complete = cost.get('complete')
    if complete is None:
        complete = status in ('succeeded', 'clarify')
    failed_metrics = set()
    for failure in failures:
        metric = failure.get('metric')
        if metric:
            failed_metrics.add(metric)
    if route.get('correct') is False:
        failed_metrics.add('路由准确率')
    if any(target.get('kind') == 'sql' and target.get('correct') is False for target in targets):
        failed_metrics.add('SQL准确率')
    if any(target.get('kind') == 'rag' and target.get('recall_at_5') is not None
           and target['recall_at_5'] < 1 for target in targets):
        failed_metrics.add('RAG证据召回')
    if any(target.get('kind') == 'rag' and target.get('final_score') is not None
           and target['final_score'] <= 2 for target in targets):
        failed_metrics.add('RAG答案满意度')
    if not complete and status not in ('succeeded', 'clarify'):
        failed_metrics.add('运行完成')
    evidence = _turn_evidence(response)
    trace = response.get('trace') if isinstance(response.get('trace'), list) else []
    return {
        'turn': turn_no,
        'repeat': repeat,
        'has_run': bool(run),
        'question': question,
        'answer': answer,
        'answer_empty': not (isinstance(answer, str) and answer.strip()),
        'history': history,
        'status': status,
        'status_label': _status_label(status),
        'outcome': run.get('outcome'),
        'http_status': run.get('http_status'),
        'started_at': run.get('started_at'),
        'ended_at': run.get('ended_at'),
        'run_id': run.get('returned_run_id') or run.get('run_id') or response.get('run_id'),
        'trace_id': run.get('trace_id') or response.get('trace_id'),
        'complete': complete,
        'cost': cost,
        'route': route,
        'targets': targets,
        'evidence': evidence,
        'evidence_count': len(evidence),
        'search': _turn_search(response),
        'trace_events': len(trace),
        'trace_collected': bool(trace),
        'failures': failures,
        'failed_metrics': sorted(failed_metrics, key=lambda item: _FAILURE_METRIC_ORDER.get(item, 99)),
        'failed': bool(failed_metrics),
        'gold_available': bool(gold_turn),
    }


# ------------------------------------------------------------------ 主入口
def case_detail(batch_name, case_id, repeat=None) -> dict:
    """单用例详情（只读）。未知批次 / 用例 / 重复次数 → CaseNotFoundError（404）。

    返回字段（页面与 API 共用）：
      * batch   批次元信息（名称、模式、评测集版本、评分时间、来源、失败记录数、完整性）
      * case    用例元信息（类别、子类、会话类型、轮数、可用重复次数、失败与失败指标）
      * turns   逐轮：问题 / 系统回答 / 此前对话 / 状态 / 时延 / tokens / 路由 /
                逐目标结果（SQL 与 RAG，含金标、召回、模型分、要点检查、问题摘录）/
                送入答案生成的证据 / 检索元信息 / 运行轨迹事件数 / 批次失败记录
      * review  人工复核（抽查样本命中、manual_reviews 记录与批次复核进度）
      * dataset 金标来源（冻结版本与指纹）
    """
    case_id = _check_case_id(case_id)
    repeat = _parse_repeat(repeat)
    directory = _batch_directory(batch_name)
    batch_name = directory.name
    runs_path = directory / RUNS_FILENAME
    if not runs_path.is_file():
        raise CaseNotFoundError(f'批次 {batch_name} 还没有运行记录（runs.jsonl 不存在）')

    report = _read_json(directory / REPORT_FILENAME)
    batch_doc = _read_json(directory / BATCH_DOC_FILENAME)
    dataset = (report or {}).get('dataset') or {}
    frozen = (batch_doc or {}).get('frozen_manifest') or {}
    dataset_sha256 = dataset.get('dataset_sha256') or frozen.get('dataset_sha256')
    manifest, frozen_cases = _load_frozen(dataset_sha256)
    gold_case = frozen_cases.get(case_id)

    # 1) runs.jsonl：流式过滤该用例，记录所有重复次数与实际选中的行。
    available_repeats = set()
    selected_turns = {}
    case_seen = False
    for row in _iter_jsonl(runs_path):
        if str(row.get('case_id')) != case_id:
            continue
        case_seen = True
        row_repeat = _as_int(row.get('repeat'), 1)
        available_repeats.add(row_repeat)
        if row_repeat != repeat:
            continue
        turn_no = _as_int(row.get('turn'), 1)
        selected_turns[turn_no] = row
    if not case_seen:
        raise CaseNotFoundError(f'批次 {batch_name} 中没有用例 {case_id}')
    if repeat not in available_repeats:
        repeats_text = '、'.join(str(item) for item in sorted(available_repeats)) or '无'
        raise CaseNotFoundError(
            f'批次 {batch_name} 的用例 {case_id} 没有第 {repeat} 次重复（可用：{repeats_text}）')

    # 2) scores.jsonl：该用例该重复的逐目标评分（流式过滤）。
    scores_by_turn = {}
    all_scores = []
    for row in _iter_jsonl(directory / SCORES_FILENAME):
        if str(row.get('case_id')) != case_id:
            continue
        if _as_int(row.get('repeat'), 1) != repeat:
            continue
        all_scores.append(row)
        turn_no = _as_int(row.get('turn'), 1)
        bucket = scores_by_turn.setdefault(turn_no, {'route': [], 'sql': [], 'rag': [], 'run': []})
        kind = row.get('kind')
        if kind in bucket:
            bucket[kind].append(row)

    # 3) judgments.jsonl / manual_reviews.jsonl：按 target_key 前缀过滤。
    target_prefix = f'{case_id}|r{repeat}|'
    judgments = {}
    for row in _iter_jsonl(directory / JUDGMENTS_FILENAME):
        key = str(row.get('target_key') or '')
        if key.startswith(target_prefix):
            judgments[key] = row
    manual_reviews = {}
    for row in _iter_jsonl(directory / MANUAL_REVIEWS_FILENAME):
        key = str(row.get('target_key') or '')
        if key.startswith(target_prefix):
            manual_reviews[key] = row

    # 4) report.json 失败记录：该用例该重复（中文节点、期望 / 实际）。
    failures_by_turn = {}
    batch_failures = []
    for failure in (report or {}).get('failures') or []:
        if not isinstance(failure, dict) or str(failure.get('case_id')) != case_id:
            continue
        if _as_int(failure.get('repeat'), 1) != repeat:
            continue
        item = {
            'metric': failure.get('metric'),
            'metric_short': FAILURE_METRIC_SHORT.get(failure.get('metric'), failure.get('metric')),
            'target': failure.get('target'),
            'node_zh': failure.get('node_zh'),
            'expected': failure.get('expected'),
            'actual': failure.get('actual'),
            'status': failure.get('status'),
            'run_id': failure.get('run_id'),
            'trace_id': failure.get('trace_id'),
        }
        batch_failures.append(item)
        failures_by_turn.setdefault(_as_int(failure.get('turn'), 1), []).append(item)

    # 5) 金标轮次（当前批次执行时冻结的评测集版本）。
    gold_turns = {}
    for index, turn in enumerate((gold_case or {}).get('turns') or []):
        if not isinstance(turn, dict):
            continue
        turn_no = _as_int(turn.get('turn'), index + 1)
        gold_turns[turn_no] = turn

    # 6) 逐轮组装（运行记录与金标轮次的并集；多轮题此前对话取前面轮次的系统真实回答）。
    turn_numbers = sorted(set(selected_turns) | set(gold_turns))
    if not turn_numbers:
        raise CaseNotFoundError(f'批次 {batch_name} 的用例 {case_id} 没有任何运行记录')
    turns = []
    history = []
    for turn_no in turn_numbers:
        run = selected_turns.get(turn_no) or {}
        score_rows = scores_by_turn.get(turn_no) or {}
        route_rows = score_rows.get('route') or []
        run_rows = score_rows.get('run') or []
        if run_rows:
            run = dict(run)
            run['_run_score'] = run_rows[0]
        turn = _build_turn(
            run=run, gold_turn=gold_turns.get(turn_no), turn_no=turn_no,
            route_row=route_rows[0] if route_rows else None,
            sql_rows=score_rows.get('sql') or [],
            rag_rows=score_rows.get('rag') or [],
            failures=failures_by_turn.get(turn_no) or [],
            judgments=judgments, manual_reviews=manual_reviews,
            history=[dict(item) for item in history], repeat=repeat)
        turns.append(turn)
        history.append({'turn': turn_no, 'question': turn['question'],
                        'answer': turn['answer'], 'status': turn['status'],
                        'status_label': turn['status_label'], 'has_run': turn['has_run']})

    # 7) 用例级汇总。
    route_rows = [row for row in all_scores if row.get('kind') == 'route']
    first_route = route_rows[0] if route_rows else {}
    report_question = next((turn['question'] for turn in turns if turn['question']), '')
    first_run = selected_turns.get(turn_numbers[0]) or {}
    category = ((gold_case or {}).get('category') or first_route.get('category')
                or first_run.get('category') or '')
    subcategory = ((gold_case or {}).get('subcategory') or first_route.get('subcategory')
                   or first_run.get('subcategory') or '')
    statuses = [turn['status'] for turn in turns if turn['has_run']]
    case_status = statuses[0] if statuses and all(item == statuses[0] for item in statuses) else (
        'partial' if statuses else '')
    failed_metrics = set()
    for turn in turns:
        failed_metrics.update(turn['failed_metrics'])
    for failure in batch_failures:
        if failure.get('metric'):
            failed_metrics.add(failure['metric'])
    failed_metrics = sorted(failed_metrics, key=lambda item: _FAILURE_METRIC_ORDER.get(item, 99))
    session = (gold_case or {}).get('session') or ('multi' if len(turns) > 1 else 'single')

    # 8) 人工复核：抽查样本是否命中该用例 + 本用例的人工复核记录。
    sample_hits, sample_total = [], 0
    for row in _iter_jsonl(directory / REVIEW_SAMPLE_FILENAME):
        if str(row.get('case_id')) != case_id:
            sample_total += 1
            continue
        sample_total += 1
        if _as_int(row.get('repeat'), 1) == repeat:
            sample_hits.append(str(row.get('target_key')))
    manual_total = 0
    for _row in _iter_jsonl(directory / MANUAL_REVIEWS_FILENAME):
        manual_total += 1

    source = _batch_source(batch_name)
    mode = (report or {}).get('mode') or (batch_doc or {}).get('mode')
    completeness = (report or {}).get('completeness') or {}
    review_meta = (report or {}).get('review') or {}
    environment = ((report or {}).get('system') or {}).get('transport')
    return {
        'batch': {
            'name': batch_name,
            'mode': mode,
            'mode_label': results.MODE_LABELS.get(mode, mode or '—'),
            'repeat': repeat,
            'available_repeats': sorted(available_repeats),
            'dataset_version': dataset.get('version') or frozen.get('version'),
            'dataset_sha256': dataset_sha256,
            'business_date': (dataset.get('freeze') or {}).get('business_date')
                             or (frozen.get('freeze') or {}).get('business_date'),
            'scored_at': (report or {}).get('scored_at'),
            'source': source,
            'source_label': results.SOURCE_LABELS.get(source, source),
            'report_available': report is not None,
            'failures_total': len((report or {}).get('failures') or []),
            'partial_report': bool(completeness.get('partial_report')),
            'completeness': {
                'expected_turns': completeness.get('expected_turns'),
                'recorded_turns': completeness.get('recorded_turns'),
                'missing_turns': len(completeness.get('missing_turns') or []),
                'satisfaction_pending': completeness.get('satisfaction_pending'),
            },
            'environment': environment,
        },
        'case': {
            'id': case_id,
            'category': category,
            'subcategory': subcategory,
            'session': session,
            'turn_count': len(turns),
            'question': report_question,
            'note': (gold_case or {}).get('note'),
            'evidence_gap': (gold_case or {}).get('evidence_gap'),
            'status': case_status,
            'status_label': _status_label(case_status),
            'repeat': repeat,
            'failed': bool(failed_metrics),
            'failed_metrics': failed_metrics,
            'failures': batch_failures,
        },
        'turns': turns,
        'review': {
            'sampled': bool(sample_hits),
            'sample_hits': sample_hits,
            'sample_total': sample_total,
            'manual': [{'target_key': str(row.get('target_key')), 'score': row.get('score'),
                        'reviewer': row.get('reviewer'), 'note': row.get('note')}
                       for row in manual_reviews.values()],
            'progress': {'reviewed': manual_total, 'total': sample_total},
            'sampling': {'random': review_meta.get('random'), 'targeted': review_meta.get('targeted'),
                         'seed': review_meta.get('seed')},
        },
        'dataset': {
            'version': manifest.get('version') or dataset.get('version') or frozen.get('version'),
            'dataset_sha256': manifest.get('dataset_sha256') or dataset_sha256,
            'business_date': (manifest.get('freeze') or {}).get('business_date'),
            'has_gold': bool(gold_case),
        },
    }


__all__ = ['CaseError', 'CaseNotFoundError', 'case_detail']

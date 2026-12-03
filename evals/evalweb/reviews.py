"""在线人工复核服务层。

职责：
  * 清单：合并 evals/runs/<批次>/review_sample.jsonl（随机 / 定向样本）与 scores.jsonl 的
    RAG 目标（「全部 RAG 目标」），给出随机、定向、全部三档复核进度（已复核 / 总数）；
  * 详情：问题与此前对话（多轮取前面轮次的系统真实回答）、系统回答、送入答案生成的证据、
    金标原文 / 答案要点 / 禁止断言 / 必要证据组命中、模型分与评分理由（judgments.jsonl 的
    point_checks / problems / reason）、历史复核记录（manual_reviews.jsonl 全部行）；
  * 写入：向 <批次>/manual_reviews.jsonl **追加**一行
    {"target_key", "score", "reviewer", "reviewed_at", "note"}，校验分数 1–5 整数、
    理由必填 ≤500 字、复核人必填 ≤64 字、目标必须属于该批次 RAG 目标；写入成功后自动提交
    jobs.submit('score', ...) 重新评分（复用 judgments 缓存，不新增评分模型调用）。

只读 / 写入边界：
  * 只读取 runs/ 下的 batch.json / report.json / scores.jsonl / judgments.jsonl /
    review_sample.jsonl / runs.jsonl 与冻结评测集金标；
  * 只追加 <批次>/manual_reviews.jsonl，不修改任何其他批次文件（重新评分由任务队列调用
    engine.score_batch 完成，产物由评测引擎自身写入）；
  * 不修改平台数据库结构、不引入第三方依赖、不做账号权限（本版无账号）。

错误语义：
  * 未知批次 / 批次没有评分报告 / 目标不属于该批次 RAG 目标 → ReviewNotFoundError（HTTP 404）；
  * 分数、理由、复核人、target_key、sample 参数不合法 → ReviewError（HTTP 400）。

返回的字典只含可 JSON 序列化的数据；页面渲染与全部转义在 ui.py 完成。日志只记录批次 /
目标 / 分数与任务编号，不记录理由全文与任何 Key。
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from pathlib import Path

from evalkit import common

from . import jobs, results, store

LOG = logging.getLogger('evalweb.reviews')

RUNS_ROOT = common.RUNS_ROOT
BATCH_DOC_FILENAME = 'batch.json'
REPORT_FILENAME = 'report.json'
SCORES_FILENAME = 'scores.jsonl'
JUDGMENTS_FILENAME = 'judgments.jsonl'
REVIEW_SAMPLE_FILENAME = 'review_sample.jsonl'
MANUAL_REVIEWS_FILENAME = 'manual_reviews.jsonl'
RUNS_FILENAME = 'runs.jsonl'

SAMPLE_CHOICES = ('random', 'targeted', 'all')
SAMPLE_TYPE_BY_CHOICE = {'random': '随机样本', 'targeted': '定向样本'}
SAMPLE_CHOICE_BY_TYPE = {'随机样本': 'random', '定向样本': 'targeted'}
SAMPLE_LABELS = {'random': '随机样本', 'targeted': '定向样本'}

SCORE_MIN, SCORE_MAX = 1, 5
NOTE_MAX_CHARS = 500
REVIEWER_MAX_CHARS = 64
TARGET_KEY_MAX_CHARS = 512

# 写 manual_reviews.jsonl 与提交重评任务需要串行，避免并发追加产生交错行。
_WRITE_LOCK = threading.Lock()
_CONTROL_CHARS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')


class ReviewError(RuntimeError):
    """人工复核可预期的业务错误：API 层据此映射 400 / 404 / 500。"""

    status = 400
    code = 'validation_error'

    def __init__(self, message, *, status=None, code=None):
        super().__init__(message)
        if status is not None:
            self.status = status
        if code is not None:
            self.code = code


class ReviewNotFoundError(ReviewError):
    """批次 / 报告 / 评分目标不存在（HTTP 404）。"""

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
        LOG.warning('人工复核读取到非法 JSON：%s', path)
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


def _text(value) -> str:
    return '' if value is None else str(value)


def _batch_context(batch_name) -> tuple[str, Path, dict]:
    """批次名 → (规范名, 目录, report.json)；未知批次 / 无报告 → ReviewNotFoundError（404）。"""
    if not isinstance(batch_name, str) or not batch_name.strip():
        raise ReviewNotFoundError('批次不存在：' + repr(batch_name)[:80])
    try:
        label = common.check_batch_name(batch_name.strip())
    except common.ConfigError:
        raise ReviewNotFoundError('批次不存在：' + repr(batch_name)[:80]) from None
    directory = RUNS_ROOT / label
    if not directory.is_dir():
        raise ReviewNotFoundError(f'批次不存在：{label}')
    report = _read_json(directory / REPORT_FILENAME)
    if report is None:
        raise ReviewNotFoundError(
            f'批次 {label} 还没有评分报告（report.json 不存在或不可读），暂时不能进行人工复核')
    return label, directory, report


def _batch_source(label) -> str:
    """批次来源：平台批次（batches 表有记录）→ platform，否则命令行批次。"""
    try:
        row = store.query_one('SELECT name FROM batches WHERE name = ?', (label,))
    except Exception as exc:  # noqa: BLE001 - 数据库不可用时仍可复核命令行批次
        LOG.warning('读取平台批次失败（%s），按命令行批次处理：%s', label, exc)
        row = None
    return results.SOURCE_PLATFORM if row is not None else results.SOURCE_COMMAND


# ------------------------------------------------------------------ 批次元信息
def _batch_meta(label, report) -> dict:
    dataset = report.get('dataset') or {}
    review = report.get('review') or {}
    satisfaction = report.get('rag_satisfaction') or {}
    mode = report.get('mode')
    source = _batch_source(label)
    return {
        'name': label,
        'mode': mode,
        'mode_label': results.MODE_LABELS.get(mode, mode or '—'),
        'repeat': report.get('repeat'),
        'scored_at': report.get('scored_at'),
        'dataset_version': dataset.get('version'),
        'dataset_sha256': dataset.get('dataset_sha256'),
        'business_date': (dataset.get('freeze') or {}).get('business_date'),
        'source': source,
        'source_label': results.SOURCE_LABELS.get(source, source),
        'sampling': {'random': review.get('random'), 'targeted': review.get('targeted'),
                     'seed': review.get('seed')},
        'satisfaction': {
            'targets': satisfaction.get('targets'),
            'scored': satisfaction.get('scored'),
            'pending': satisfaction.get('pending'),
            'mean_score': satisfaction.get('mean_score'),
            'distribution': satisfaction.get('distribution') or {},
            'manual_corrections': satisfaction.get('manual_corrections'),
            'judge_model': satisfaction.get('judge_model'),
        },
    }


# ------------------------------------------------------------------ RAG 目标 / 样本 / 复核记录
def _rag_rows(directory: Path) -> list[dict]:
    """scores.jsonl 的 RAG 目标行（保持文件顺序）。"""
    rows = []
    for row in _iter_jsonl(directory / SCORES_FILENAME):
        if row.get('kind') != 'rag' or not _text(row.get('target_key')).strip():
            continue
        rows.append(row)
    return rows


def _rag_index(directory: Path) -> dict[str, dict]:
    return {_text(row.get('target_key')): row for row in _rag_rows(directory)}


def _sample_rows(directory: Path) -> dict[str, dict]:
    """review_sample.jsonl 按 target_key 索引（同键以最后一行为准，与引擎一致）。"""
    sample = {}
    for row in _iter_jsonl(directory / REVIEW_SAMPLE_FILENAME):
        key = _text(row.get('target_key')).strip()
        if key:
            sample[key] = row
    return sample


def _manual_rows(directory: Path) -> list[dict]:
    """manual_reviews.jsonl 全部行（保持追加顺序）。"""
    return [row for row in _iter_jsonl(directory / MANUAL_REVIEWS_FILENAME)
            if _text(row.get('target_key')).strip()]


def _manual_by_key(rows) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        grouped.setdefault(_text(row.get('target_key')).strip(), []).append(row)
    return grouped


def _sample_choice(sample_row) -> str | None:
    """样本类型（随机 / 定向）；未知类型返回 None。"""
    if not isinstance(sample_row, dict):
        return None
    return SAMPLE_CHOICE_BY_TYPE.get(_text(sample_row.get('sample_type')))


def _review_view(row, index, effective=False) -> dict:
    return {
        'index': index,
        'score': row.get('score'),
        'reviewer': _text(row.get('reviewer')),
        'reviewed_at': row.get('reviewed_at'),
        'note': _text(row.get('note')),
        'effective': bool(effective),
    }


def _review_views(rows) -> list[dict]:
    """历史复核记录（追加顺序，最后一条为生效结论）。"""
    total = len(rows)
    return [_review_view(row, index + 1, index + 1 == total) for index, row in enumerate(rows)]


def _last_review(rows):
    if not rows:
        return None
    return _review_view(rows[-1], len(rows), True)


# ------------------------------------------------------------------ 进度
def _progress_entry(reviewed: int, total: int) -> dict:
    percent = round(100.0 * reviewed / total, 1) if total else 0.0
    return {
        'reviewed': reviewed,
        'total': total,
        'percent': percent,
        'complete': bool(total) and reviewed >= total,
        'pending': max(0, total - reviewed),
    }


def _progress(rag_rows, sample_rows, manual_by_key) -> dict:
    reviewed_keys = set(manual_by_key)
    entries = {}
    for choice in ('random', 'targeted'):
        keys = [key for key, row in sample_rows.items() if _sample_choice(row) == choice]
        entries[choice] = _progress_entry(sum(1 for key in keys if key in reviewed_keys), len(keys))
    all_keys = [_text(row.get('target_key')).strip() for row in rag_rows]
    if not all_keys:
        all_keys = list(sample_rows)
    entries['all'] = _progress_entry(sum(1 for key in all_keys if key in reviewed_keys), len(all_keys))
    return entries


def _samples_count(sample_rows) -> dict:
    random_count = sum(1 for row in sample_rows.values() if _sample_choice(row) == 'random')
    targeted_count = sum(1 for row in sample_rows.values() if _sample_choice(row) == 'targeted')
    return {'random': random_count, 'targeted': targeted_count, 'all': len(sample_rows)}


# ------------------------------------------------------------------ 清单
def _summary_item(row, sample_row, manual_rows, *, in_scores=True) -> dict:
    """清单条目：target_key / 用例 / 类别 / 问题 / 模型分 / 最终分 / 复核状态与最后复核人时间。"""
    key = _text(row.get('target_key')).strip()
    sample_type = _sample_choice(sample_row)
    last = _last_review(manual_rows)
    return {
        'target_key': key,
        'in_scores': bool(in_scores),
        'sample_type': sample_type,
        'sample_label': SAMPLE_LABELS.get(sample_type or '', ''),
        'why': (sample_row or {}).get('why'),
        'case_id': row.get('case_id'),
        'category': row.get('category'),
        'subcategory': row.get('subcategory'),
        'repeat': _as_int(row.get('repeat'), 1),
        'turn': _as_int(row.get('turn'), 1),
        'target': row.get('target'),
        'question': row.get('question'),
        'model_score': row.get('model_score'),
        'final_score': row.get('final_score'),
        'recall_at_5': row.get('recall_at_5'),
        'refused': row.get('refused'),
        'illegal_citations': row.get('illegal_citations'),
        'reviewed': bool(manual_rows),
        'review_count': len(manual_rows),
        'last_review': last,
    }


def _normalize_sample(value) -> str:
    text = _text(value).strip() or 'all'
    if text not in SAMPLE_CHOICES:
        raise ReviewError('sample 只能是 random / targeted / all：收到 ' + text[:20])
    return text


def list_reviews(batch_name, sample=None) -> dict:
    """人工复核清单与进度。

    sample = random（随机样本）/ targeted（定向样本）/ all（全部 RAG 目标，默认）。
    """
    sample = _normalize_sample(sample)
    label, directory, report = _batch_context(batch_name)
    rag_rows = _rag_rows(directory)
    sample_rows = _sample_rows(directory)
    manual_by_key = _manual_by_key(_manual_rows(directory))

    items, seen = [], set()
    if sample in ('random', 'targeted'):
        rag_index = {_text(row.get('target_key')).strip(): row for row in rag_rows}
        for key, sample_row in sample_rows.items():
            if _sample_choice(sample_row) != sample:
                continue
            score_row = rag_index.get(key)
            items.append(_summary_item(score_row or sample_row, sample_row, manual_by_key.get(key, []),
                                       in_scores=score_row is not None))
            seen.add(key)
    else:
        for row in rag_rows:
            key = _text(row.get('target_key')).strip()
            items.append(_summary_item(row, sample_rows.get(key), manual_by_key.get(key, [])))
            seen.add(key)
        # 抽查清单中存在、但评分明细缺失的历史目标：仍可在「全部」中看到并复核。
        for key, sample_row in sample_rows.items():
            if key in seen:
                continue
            items.append(_summary_item(sample_row, sample_row, manual_by_key.get(key, []), in_scores=False))

    return {
        'batch': _batch_meta(label, report),
        'sample': sample,
        'samples': _samples_count(sample_rows),
        'progress': _progress(rag_rows, sample_rows, manual_by_key),
        'items': items,
        'count': len(items),
        'manual_file': f'evals/runs/{label}/{MANUAL_REVIEWS_FILENAME}',
    }


# ------------------------------------------------------------------ 详情：回答 / 证据 / 金标
def _case_runs(directory: Path, case_id, repeat) -> dict[int, dict]:
    """runs.jsonl 中该用例该重复的逐轮记录（流式过滤）。"""
    turns = {}
    for row in _iter_jsonl(directory / RUNS_FILENAME):
        if _text(row.get('case_id')) != _text(case_id):
            continue
        if _as_int(row.get('repeat'), 1) != repeat:
            continue
        turn_no = _as_int(row.get('turn'), 1)
        if turn_no is not None:
            turns[turn_no] = row
    return turns


def _history_before(turns, turn_no) -> list[dict]:
    """此前对话：前面轮次的问题与系统真实回答（多轮题的上下文）。"""
    history = []
    for number in sorted(turns):
        if number >= turn_no:
            break
        run = turns[number] or {}
        response = run.get('response') if isinstance(run.get('response'), dict) else {}
        history.append({
            'turn': number,
            'question': run.get('question') or '',
            'answer': response.get('answer'),
        })
    return history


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


def _turn_evidence(response) -> list[dict]:
    """送入答案生成的证据：优先逐任务 results[].observation.evidence，按证据块去重。"""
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


def _gold_payload(directory: Path, report, case_id, turn_no, target_id) -> dict:
    """按批次执行时的冻结评测集读取该 RAG 目标金标；找不到时返回 available=False。"""
    batch_doc = _read_json(directory / BATCH_DOC_FILENAME) or {}
    dataset = report.get('dataset') or {}
    frozen = batch_doc.get('frozen_manifest') or {}
    dataset_sha256 = dataset.get('dataset_sha256') or frozen.get('dataset_sha256')
    try:
        if dataset_sha256:
            _manifest, cases = common.load_frozen_for(str(dataset_sha256))
        else:
            _manifest, cases = common.load_frozen()
    except (common.ConfigError, OSError, ValueError) as exc:
        LOG.warning('人工复核读取冻结评测集失败（%s）：%s', case_id, exc)
        return {'available': False, 'reason': '读取冻结评测集失败：' + str(exc)[:200]}
    case = next((item for item in cases if _text(item.get('id')) == _text(case_id)), None)
    if case is None:
        return {'available': False, 'reason': f'当前冻结评测集中没有用例 {case_id}（批次可能使用历史冻结版本）'}
    gold_turn = None
    for index, turn in enumerate(case.get('turns') or []):
        if _as_int(turn.get('turn'), index + 1) == turn_no:
            gold_turn = turn
            break
    if gold_turn is None:
        return {'available': False, 'reason': f'用例 {case_id} 没有第 {turn_no} 轮金标'}
    target = next((item for item in gold_turn.get('targets') or []
                   if _text(item.get('id')) == _text(target_id) and item.get('kind') == 'rag'), None)
    if target is None:
        return {'available': False, 'reason': f'第 {turn_no} 轮没有 RAG 目标 {target_id} 的金标'}
    gold = target.get('gold') or {}
    groups = []
    for group in gold.get('groups') or []:
        if not isinstance(group, dict):
            continue
        groups.append({
            'point': group.get('point'),
            'any_of': [{'chunk': item.get('chunk'), 'text': item.get('text')}
                       for item in group.get('any_of') or [] if isinstance(item, dict)],
        })
    evidence_texts = [{'chunk': _text(chunk), 'text': text}
                      for chunk, text in (gold.get('evidence_texts') or {}).items()]
    return {
        'available': True,
        'retrieval_question': gold.get('retrieval_question'),
        'answer_points': gold.get('answer_points') or [],
        'forbidden': gold.get('forbidden') or [],
        'groups': groups,
        'evidence_texts': evidence_texts,
        'depends_on': gold.get('depends_on'),
        'reason': '',
    }


def _merge_groups(gold_groups, score_groups) -> list[dict]:
    """必要证据组命中：金标组顺序为主，附 scores.jsonl 的 hit / hit_by；补充评分里多出的组。"""
    scored = {}
    for group in score_groups or []:
        if isinstance(group, dict):
            scored[_text(group.get('point'))] = group
    merged, used = [], set()
    for group in gold_groups or []:
        point = _text(group.get('point'))
        hit = scored.get(point) or {}
        merged.append({
            'point': group.get('point'),
            'any_of': [{'chunk': item.get('chunk'), 'text': item.get('text')}
                       for item in group.get('any_of') or [] if isinstance(item, dict)],
            'hit': hit.get('hit') if hit else None,
            'hit_by': [str(item) for item in hit.get('hit_by') or [] if item],
        })
        used.add(point)
    for point, hit in scored.items():
        if point in used:
            continue
        merged.append({
            'point': hit.get('point'),
            'any_of': [],
            'hit': hit.get('hit'),
            'hit_by': [str(item) for item in hit.get('hit_by') or [] if item],
        })
    return merged


def _judgment_for(directory: Path, target_key) -> dict | None:
    """judgments.jsonl 中该目标的评分记录（同键以最后一行为准，与引擎缓存一致）。"""
    found = None
    for row in _iter_jsonl(directory / JUDGMENTS_FILENAME):
        if _text(row.get('target_key')) == target_key:
            found = row
    return found


def _score_view(score_row, judgment, manual_rows) -> dict:
    judgment = judgment or {}
    output = judgment.get('output') if isinstance(judgment.get('output'), dict) else {}
    effective = manual_rows[-1].get('score') if manual_rows else score_row.get('final_score')
    flags = {
        'major_fact_error': output.get('major_fact_error'),
        'fabricated_or_core_wrong': output.get('fabricated_or_core_wrong'),
        'refused_answerable': output.get('refused_answerable'),
    }
    return {
        'model_score': score_row.get('model_score'),
        'raw_score': judgment.get('raw_score', score_row.get('raw_score')),
        'final_score': score_row.get('final_score'),
        'effective_score': effective,
        'manual_score': (manual_rows[-1].get('score') if manual_rows else None),
        'satisfaction_status': score_row.get('satisfaction_status'),
        'judge_model': score_row.get('judge_model') or judgment.get('judge_model'),
        'judge_reason': score_row.get('judge_reason') or output.get('reason'),
        'judge_error': score_row.get('judge_error') or judgment.get('error'),
        'node_zh': score_row.get('node_zh'),
        'refused': score_row.get('refused'),
        'illegal_citations': score_row.get('illegal_citations'),
        'judgment_available': bool(judgment),
        'judgment_status': judgment.get('status'),
        'judge_flags': flags,
        'point_checks': [item for item in output.get('point_checks') or [] if isinstance(item, dict)],
        'problems': [item for item in output.get('problems') or [] if isinstance(item, dict)],
    }


def _latest_score_job(label) -> dict | None:
    """该批次最近一次评分任务（供页面轮询重新评分进度；数据库不可用时返回 None）。"""
    try:
        page = jobs.list_jobs(limit=1, kind='score', target=label)
    except Exception as exc:  # noqa: BLE001 - 任务表不可用不影响查看复核详情
        LOG.warning('读取评分任务失败（%s）：%s', label, exc)
        return None
    items = page.get('items') or []
    if not items:
        return None
    job = items[0]
    return {
        'id': job.get('id'),
        'kind': job.get('kind'),
        'status': job.get('status'),
        'message': job.get('message'),
        'created_at': job.get('created_at'),
        'started_at': job.get('started_at'),
        'ended_at': job.get('ended_at'),
    }


def review_detail(batch_name, target_key) -> dict:
    """单个 RAG 目标的人工复核详情。未知批次 / 目标 → 404。"""
    label, directory, report = _batch_context(batch_name)
    key = _text(target_key).strip()
    if not key:
        raise ReviewNotFoundError('评分目标不存在：target_key 为空')
    rag_rows = _rag_rows(directory)
    score_row = next((row for row in rag_rows if _text(row.get('target_key')).strip() == key), None)
    if score_row is None:
        raise ReviewNotFoundError(f'评分目标不存在或不属于该批次的 RAG 目标：{key[:120]}')

    case_id = score_row.get('case_id')
    repeat = _as_int(score_row.get('repeat'), 1)
    turn_no = _as_int(score_row.get('turn'), 1)
    turns = _case_runs(directory, case_id, repeat)
    run = turns.get(turn_no) or {}
    response = run.get('response') if isinstance(run.get('response'), dict) else {}
    answer_text = response.get('answer')
    if not (isinstance(answer_text, str) and answer_text.strip()):
        answer_text = None

    sample_rows = _sample_rows(directory)
    sample_row = sample_rows.get(key)
    manual_rows = _manual_rows(directory)
    target_manual = _manual_by_key(manual_rows).get(key, [])
    judgment = _judgment_for(directory, key)
    gold = _gold_payload(directory, report, case_id, turn_no, score_row.get('target'))
    groups = _merge_groups(gold.get('groups') or [], score_row.get('groups') or [])
    score = _score_view(score_row, judgment, target_manual)
    status = run.get('status') or ''
    answer = {
        'question': score_row.get('question') or run.get('question') or '',
        'answer': answer_text,
        'history': _history_before(turns, turn_no),
        'has_run': bool(run),
        'status': status,
        'status_label': results.RUN_STATUS_LABELS.get(status, status or '未执行'),
        'run_id': run.get('returned_run_id') or run.get('run_id') or response.get('run_id'),
        'trace_id': run.get('trace_id') or response.get('trace_id'),
        'started_at': run.get('started_at'),
        'latency_s': run.get('latency_s'),
        'http_status': run.get('http_status'),
    }
    sample_type = _sample_choice(sample_row)
    target = {
        'target_key': key,
        'target': score_row.get('target'),
        'kind': 'rag',
        'case_id': case_id,
        'category': score_row.get('category'),
        'subcategory': score_row.get('subcategory'),
        'repeat': repeat,
        'turn': turn_no,
        'question': score_row.get('question') or run.get('question') or '',
        'sample_type': sample_type,
        'sample_label': SAMPLE_LABELS.get(sample_type or '', ''),
        'why': (sample_row or {}).get('why'),
        'recall_at_5': score_row.get('recall_at_5'),
        'groups': groups,
        'top5_chunks': score_row.get('top5_chunks') or [],
        **score,
    }
    batch_meta = _batch_meta(label, report)
    return {
        'batch': batch_meta,
        'target': target,
        'answer': answer,
        'evidence': _turn_evidence(response),
        'gold': gold,
        'reviews': _review_views(target_manual),
        'review': {
            'reviewed': bool(target_manual),
            'count': len(target_manual),
            'effective_score': target_manual[-1].get('score') if target_manual else None,
        },
        'progress': _progress(rag_rows, sample_rows, _manual_by_key(manual_rows)),
        'job': _latest_score_job(label),
        'links': {
            'list': f'/batches/{label}/reviews',
            'dashboard': f'/batches/{label}/dashboard',
            'case': f'/batches/{label}/cases/{case_id}?repeat={repeat}',
        },
        'manual_file': f'evals/runs/{label}/{MANUAL_REVIEWS_FILENAME}',
    }


# ------------------------------------------------------------------ 写入
def _required_text(value, field, max_chars) -> str:
    text = value.strip() if isinstance(value, str) else ''
    if not text:
        raise ReviewError(f'{field}不能为空')
    if len(text) > max_chars:
        raise ReviewError(f'{field}不能超过 {max_chars} 字（当前 {len(text)} 字）')
    if _CONTROL_CHARS.search(text):
        raise ReviewError(f'{field}包含不可见控制字符')
    return text


def _require_score(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ReviewError('评分必须是 1–5 的整数：收到 ' + repr(value)[:30])
    if not SCORE_MIN <= value <= SCORE_MAX:
        raise ReviewError(f'评分必须在 {SCORE_MIN}–{SCORE_MAX} 之间：收到 {value}')
    return value


def _append_review(directory: Path, record: dict) -> None:
    """向 manual_reviews.jsonl 追加一行（保持文件原有内容；必要时先补换行符）。"""
    path = directory / MANUAL_REVIEWS_FILENAME
    prefix = ''
    try:
        if path.exists() and path.stat().st_size > 0:
            with path.open('rb') as stream:
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b'\n':
                    prefix = '\n'
        with path.open('a', encoding='utf-8') as stream:
            stream.write(prefix + json.dumps(record, ensure_ascii=False) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        LOG.error('写入人工复核记录失败：%s（%s）', path, exc)
        raise ReviewError(f'写入人工复核记录失败：{exc}', status=500, code='internal_error') from None


def _rescore_params(label, report) -> dict:
    """重新评分的引擎参数：沿用批次报告里的抽查随机数与种子，保持 review_sample 稳定。"""
    params = {'batch': label}
    review = report.get('review') or {}
    random_count = review.get('random')
    if isinstance(random_count, int) and not isinstance(random_count, bool) and random_count >= 0:
        params['review_random'] = random_count
    seed = review.get('seed')
    if isinstance(seed, int) and not isinstance(seed, bool):
        params['seed'] = seed
    return params


def _submit_rescore(label, report) -> tuple[int | None, str]:
    """写入复核后提交 score 任务（复用评分缓存，不新增评分模型调用）。"""
    try:
        job_id = jobs.submit('score', target=label, params=_rescore_params(label, report))
    except Exception as exc:  # noqa: BLE001 - 复核已保存，任务提交失败要如实返回给页面
        LOG.exception('人工复核后自动重新评分任务提交失败：batch=%s', label)
        return None, f'{type(exc).__name__}: {str(exc)[:200]}'
    LOG.info('人工复核后已提交重新评分任务：batch=%s job=%d', label, job_id)
    return job_id, ''


def create_review(batch_name, payload) -> dict:
    """保存人工复核并自动重新评分。

    payload: {"target_key", "score", "note", "reviewer"}；返回记录、任务编号与最新进度。
    """
    label, directory, report = _batch_context(batch_name)
    if not isinstance(payload, dict):
        raise ReviewError('请求体必须是 JSON 对象')
    target_key = _required_text(payload.get('target_key'), 'target_key（评分目标）', TARGET_KEY_MAX_CHARS)
    score = _require_score(payload.get('score'))
    note = _required_text(payload.get('note'), '复核理由', NOTE_MAX_CHARS)
    reviewer = _required_text(payload.get('reviewer'), '复核人姓名', REVIEWER_MAX_CHARS)
    score_row = _rag_index(directory).get(target_key)
    if score_row is None:
        raise ReviewNotFoundError(f'评分目标不存在或不属于该批次的 RAG 目标：{target_key[:120]}')

    record = {
        'target_key': target_key,
        'score': score,
        'reviewer': reviewer,
        'reviewed_at': common.now_iso(),
        'note': note,
    }
    with _WRITE_LOCK:
        _append_review(directory, record)
        job_id, job_error = _submit_rescore(label, report)
    LOG.info('人工复核已保存：batch=%s target=%s score=%d job=%s',
             label, target_key, score, job_id if job_id is not None else '提交失败')

    rag_rows = _rag_rows(directory)
    sample_rows = _sample_rows(directory)
    manual_by_key = _manual_by_key(_manual_rows(directory))
    target_manual = manual_by_key.get(target_key, [])
    job = _latest_score_job(label) if job_id is not None else None
    return {
        'review': record,
        'target_key': target_key,
        'job_id': job_id,
        'job': job,
        'warning': (f'复核记录已保存，但自动重新评分任务提交失败：{job_error}' if job_error else ''),
        'reviews': _review_views(target_manual),
        'progress': _progress(rag_rows, sample_rows, manual_by_key),
        'batch': _batch_meta(label, report),
    }


__all__ = ['SAMPLE_CHOICES', 'ReviewError', 'ReviewNotFoundError', 'create_review',
           'list_reviews', 'review_detail']

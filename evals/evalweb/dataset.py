"""评测集浏览与冻结服务。

只读：概览、历史版本、用例浏览与完整金标。
写：冻结只提交持久化任务（jobs.submit('freeze', None, {})），由任务队列在后台调用
    engine.freeze_dataset；冻结前检查排队 / 执行中的批次与任务，冲突时抛 ConflictError（HTTP 409）。
    冻结的原子性与版本归档由引擎保证（临时目录 + 整体替换，上一版归档到 frozen/history/）。

数据来源（本模块不写评测集数据）：
  * evals/datasets/v1/frozen/manifest.json / readiness.json / cases.jsonl（当前冻结版本）
  * evals/datasets/v1/frozen/history/<冻结时间-指纹前12>/（历史版本）
  * evals/datasets/v1/dataset.yaml（唯一来源；只计算当前指纹，不修改）
  * 平台 SQLite 的 batches / jobs 表（活跃批次 / 任务、最近一次冻结任务）

需要重新冻结（DS-05）：dataset.yaml 当前 sha256 ≠ manifest.dataset_sha256。
活跃互斥（DS-03）：batches.status ∈ ACTIVE_BATCH_STATUSES 或 jobs.status ∈ ACTIVE_JOB_STATUSES
（含排队中的 freeze 任务本身），此时冻结返回 409。

错误：DatasetError 子类带 status / code，API 层映射为统一错误结构
{"error": {"code", "message"}}：参数错误 400、未知用例 404、活跃冲突 409。
日志只记录任务编号、版本与错误摘要，不记录金标正文与 Key。

模块级 API（页面与 HTTP 接口直接复用）：
    overview() -> dict
    history() -> dict
    list_cases(category=None, subcategory=None, q=None, limit=25, offset=0) -> dict
    case_detail(case_id) -> dict
    freeze() -> dict
    active_blockers() -> dict
    needs_refreeze(frozen_sha256, current_sha256) -> bool
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import math
import threading
from pathlib import Path

from evalkit import common

from . import batches, environments, jobs, store

LOG = logging.getLogger('evalweb.dataset')

CASE_PAGE_SIZE = 25               # 用例浏览默认每页条数
MAX_CASE_PAGE_SIZE = 100          # 单页上限（防止一次拉取全部金标）
MAX_QUERY_LENGTH = 200            # 关键词最大长度
MAX_CASE_ID_LENGTH = 64           # 用例编号最大长度
MAX_OFFSET = 1_000_000            # 分页偏移上限

# 活跃状态：与批次 / 任务服务保持一致（DRY：直接引用既有常量）。
ACTIVE_BATCH_STATUSES = tuple(batches.ACTIVE_STATUSES)
ACTIVE_JOB_STATUSES = tuple(environments.ACTIVE_JOB_STATUSES)
JOB_STATUS_LABELS = {
    'queued': '排队中', 'running': '执行中', 'succeeded': '成功', 'failed': '失败',
    'cancelled': '已取消', 'interrupted': '已中断',
}
JOB_KIND_LABELS = {'run': '执行', 'score': '评分', 'freeze': '冻结'}
COMPARE_LABELS = {'scalar': '标量', 'rows': '无序行集合', 'ordered': '有序行', 'keyset': '关键列集合'}

# 冻结提交串行化：避免两个请求同时通过活跃检查后各提交一个冻结任务。
_FREEZE_LOCK = threading.Lock()


# ------------------------------------------------------------------ errors
class DatasetError(RuntimeError):
    """评测集服务可预期的业务错误：API 层据此映射 400 / 404 / 409。"""

    status = 400
    code = 'validation_error'

    def __init__(self, message):
        super().__init__(message)


class ValidationError(DatasetError):
    """入参校验失败（HTTP 400）。"""

    status = 400
    code = 'validation_error'


class NotFoundError(DatasetError):
    """用例 / 评测集不存在（HTTP 404）。"""

    status = 404
    code = 'not_found'


class ConflictError(DatasetError):
    """存在排队或执行中的批次 / 任务，暂不能冻结（HTTP 409）。"""

    status = 409
    code = 'dataset_busy'


# ------------------------------------------------------------------ file helpers
def _read_json(path, default=None):
    """读取 JSON；文件缺失或内容损坏时返回 default（页面降级而不是 500）。"""
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def _read_cases():
    """读取当前冻结的 cases.jsonl；损坏时跳过无法解析的行。"""
    path = common.FROZEN_DIR / 'cases.jsonl'
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return []
    cases = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            case = json.loads(line)
        except ValueError:
            continue
        if isinstance(case, dict) and case.get('id'):
            cases.append(case)
    return cases


def _read_readiness():
    rows = _read_json(common.FROZEN_DIR / 'readiness.json', [])
    return [row for row in rows if isinstance(row, dict) and row.get('id')] if isinstance(rows, list) else []


def _current_dataset_sha256():
    """dataset.yaml 当前 sha256；文件缺失或不可读时返回 None。"""
    try:
        return common.sha256_file(common.DATASET_PATH)
    except OSError:
        return None


def _int_value(value):
    """整数化；None / 非数字返回 None（便于区分“未知”与 0）。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _short_sha(value):
    return str(value)[:12] if value else None


def _archive_time(name):
    """历史目录名 YYYYmmddHHMMSS-指纹 → ISO 时间；解析失败返回 None。"""
    prefix = str(name or '')[:14]
    if not prefix.isdigit():
        return None
    try:
        moment = dt.datetime.strptime(prefix, '%Y%m%d%H%M%S').astimezone()
    except ValueError:
        return None
    return moment.isoformat(timespec='seconds')


def needs_refreeze(frozen_sha256, current_sha256) -> bool:
    """dataset.yaml 在上次冻结后是否被修改（DS-05 的判定口径，可单独单测）。"""
    if not frozen_sha256:
        return True
    return current_sha256 != frozen_sha256


# ------------------------------------------------------------------ quota checks
def _quota_spec():
    """读取 dataset.yaml 的 quota 节；读取失败时返回 (None, 错误说明)。"""
    try:
        spec = common.load_dataset()
    except Exception as exc:  # noqa: BLE001 - 概览要给出可读原因，不能让整页 500
        return None, f'{type(exc).__name__}: {str(exc)[:200]}'
    quota = spec.get('quota') if isinstance(spec, dict) else None
    if not isinstance(quota, dict) or not quota:
        return None, 'dataset.yaml 缺少 quota 配额节'
    return quota, None


def _check_rows(actual, expected, fields):
    """把一份冻结分母与配额按字段逐一比对，返回 (rows, 差异说明)。"""
    rows, problems = [], []
    actual = actual if isinstance(actual, dict) else {}
    expected = expected if isinstance(expected, dict) else {}
    for key, label in fields:
        got = _int_value(actual.get(key))
        want = _int_value(expected.get(key))
        ok = got is not None and want is not None and got == want
        rows.append({'field': key, 'label': label, 'actual': got, 'expected': want, 'ok': ok})
        if not ok:
            shown = '—' if got is None else str(got)
            quota_shown = '—' if want is None else str(want)
            problems.append(f'{label}：冻结 {shown}，配额 {quota_shown}')
    return rows, problems


def _quota_checks(denominators, quota):
    """分母与配额核对：合计 4 项 + 路由分布 + 各类型的用例 / 轮次 / SQL / RAG。"""
    denominators = denominators if isinstance(denominators, dict) else {}
    quota = quota if isinstance(quota, dict) else {}
    total_fields = (('cases', '用例'), ('turns', '轮次'),
                    ('sql_targets', 'SQL 目标'), ('rag_targets', 'RAG 目标'))
    total_rows, total_problems = _check_rows(denominators, quota.get('total') or {}, total_fields)
    # 统一为页面 / 接口使用的字段名（类型行用 sql / rag，合计行用 sql_targets / rag_targets）。
    for row, field in zip(total_rows, ('cases', 'turns', 'sql', 'rag')):
        row['field'] = field

    routes_rows, route_problems = [], []
    actual_routes = denominators.get('routes') if isinstance(denominators.get('routes'), dict) else {}
    for mode, expected in (quota.get('routes') or {}).items():
        got = _int_value(actual_routes.get(mode))
        want = _int_value(expected)
        ok = got is not None and want is not None and got == want
        routes_rows.append({'field': mode, 'label': mode, 'label_zh': common.MODE_ZH.get(mode),
                            'actual': got, 'expected': want, 'ok': ok})
        if not ok:
            route_problems.append(f'路由 {mode}：冻结 {"—" if got is None else got}，'
                                  f'配额 {"—" if want is None else want}')

    actual_by_category = (denominators.get('by_category')
                          if isinstance(denominators.get('by_category'), dict) else {})
    categories, category_problems = [], []
    for category, expected in (quota.get('categories') or {}).items():
        # dataset.yaml 的类型配额用 sql_targets / rag_targets，manifest.by_category 用 sql / rag。
        expected = expected if isinstance(expected, dict) else {}
        normalized = {'cases': expected.get('cases'), 'turns': expected.get('turns'),
                      'sql': expected.get('sql_targets'), 'rag': expected.get('rag_targets')}
        fields = (('cases', '用例'), ('turns', '轮次'), ('sql', 'SQL 目标'), ('rag', 'RAG 目标'))
        rows, problems = _check_rows(actual_by_category.get(category) or {}, normalized, fields)
        categories.append({'label': category, 'rows': rows, 'ok': not problems})
        category_problems += [f'{category} {problem}' for problem in problems]
    mismatched = set(actual_by_category) - set((quota.get('categories') or {}))
    for category in sorted(mismatched):
        category_problems.append(f'{category}：冻结版本有该类型，dataset.yaml 配额未定义')

    mismatches = total_problems + route_problems + category_problems
    return {
        'ok': not mismatches,
        'total': {'label': '合计', 'rows': total_rows, 'ok': not total_problems},
        'routes': {'label': '路由分布', 'rows': routes_rows, 'ok': not route_problems},
        'categories': categories,
        'mismatches': mismatches,
    }


# ------------------------------------------------------------------ freeze job / blockers
def _compact_freeze_result(result):
    """冻结任务结果摘要：不把 manifest / readiness 全文带进页面。"""
    if not isinstance(result, dict):
        return None
    archived = result.get('archived')
    return {
        'status': result.get('status'),
        'exit_code': result.get('exit_code'),
        'ready_cases': _int_value(result.get('ready_cases')),
        'not_ready_cases': _int_value(result.get('not_ready_cases')),
        'formal_batch_allowed': bool(result.get('formal_batch_allowed')),
        'quota_problems': len(result.get('quota_problems') or []),
        'archived': Path(str(archived)).name if archived else None,
    }


def _compact_job(job):
    """任务行 → 页面 / 接口用的摘要（只保留冻结相关字段）。"""
    if not isinstance(job, dict):
        return None
    progress = job.get('progress') if isinstance(job.get('progress'), dict) else {}
    return {
        'id': job.get('id'),
        'kind': job.get('kind') or 'freeze',
        'status': job.get('status'),
        'status_label': JOB_STATUS_LABELS.get(str(job.get('status')), str(job.get('status') or '—')),
        'message': job.get('message') or '',
        'created_at': job.get('created_at'),
        'started_at': job.get('started_at'),
        'ended_at': job.get('ended_at'),
        'progress': {key: progress.get(key) for key in ('stage', 'message', 'done', 'total', 'percent')
                     if progress.get(key) is not None},
        'result': _compact_freeze_result(job.get('result')),
    }


def latest_freeze_job():
    """最近一次冻结任务（含状态与摘要）；没有时返回 None。"""
    data = jobs.list_jobs(limit=1, kind='freeze')
    items = data.get('items') or []
    return _compact_job(items[0]) if items else None


def active_blockers():
    """排队 / 执行中的批次与任务；冻结前用它判断互斥（DS-03）。"""
    batch_rows = store.query(
        f"SELECT name, status, created_at FROM batches WHERE status IN "
        f"({', '.join('?' for _ in ACTIVE_BATCH_STATUSES)}) ORDER BY created_at, name",
        ACTIVE_BATCH_STATUSES)
    job_rows = store.query(
        f"SELECT id, kind, target, status FROM jobs WHERE status IN "
        f"({', '.join('?' for _ in ACTIVE_JOB_STATUSES)}) ORDER BY id",
        ACTIVE_JOB_STATUSES)
    batch_names = {row['name'] for row in batch_rows}
    batch_items = [{'name': row['name'], 'status': row['status'],
                    'status_label': batches.STATUS_LABELS.get(row['status'], row['status'])}
                   for row in batch_rows]
    job_items = []
    for row in job_rows:
        # run / score 任务与其批次重复，批次列表已表达；冻结任务与无批次任务单独列出。
        if row['kind'] in ('run', 'score') and row['target'] in batch_names:
            continue
        job_items.append({'id': int(row['id']), 'kind': row['kind'],
                          'kind_label': JOB_KIND_LABELS.get(row['kind'], row['kind']),
                          'target': row['target'], 'status': row['status'],
                          'status_label': JOB_STATUS_LABELS.get(row['status'], row['status'])})
    parts = []
    if batch_items:
        parts.append('批次 ' + '、'.join(f'{item["name"]}（{item["status_label"]}）' for item in batch_items))
    if job_items:
        parts.append('任务 ' + '、'.join(
            f'#{item["id"]} {item["kind_label"]}（{item["status_label"]}）' for item in job_items))
    return {
        'busy': bool(batch_items or job_items),
        'batches': batch_items,
        'jobs': job_items,
        'message': '；'.join(parts),
    }


# ------------------------------------------------------------------ overview (DS-01 / DS-05)
def _not_ready_rows(readiness, cases):
    cases_by_id = {case.get('id'): case for case in cases}
    rows = []
    for row in readiness:
        if row.get('ready'):
            continue
        case = cases_by_id.get(row['id']) or {}
        rows.append({
            'id': row['id'],
            'category': case.get('category'),
            'subcategory': case.get('subcategory'),
            'problems': [str(problem) for problem in (row.get('problems') or [])],
        })
    return rows


def _empty_quota_checks():
    return {'ok': False, 'total': {'label': '合计', 'rows': [], 'ok': False},
            'routes': {'label': '路由分布', 'rows': [], 'ok': False},
            'categories': [], 'mismatches': []}


def overview():
    """评测集概览：版本 / 冻结时间 / 指纹 / 基准日 / 快照 / 切块 / 分母与配额 / 就绪 / 冻结任务。"""
    manifest = _read_json(common.FROZEN_DIR / 'manifest.json', None)
    current_sha = _current_dataset_sha256()
    freeze_job = latest_freeze_job()
    freezing = bool(freeze_job and freeze_job.get('status') in ('queued', 'running'))
    blockers = active_blockers()

    if not isinstance(manifest, dict):
        if current_sha is None:
            error = (f'评测集尚未冻结，且找不到 {common.DATASET_PATH.name}：'
                     '先运行 python3.12 evals/build.py')
        else:
            error = '评测集尚未冻结：先运行 python3.12 evals/build.py'
        return {
            'ok': False, 'available': False, 'error': error,
            'dataset': None, 'version': None, 'built_at': None,
            'dataset_sha256': None, 'dataset_sha256_short': None,
            'current_sha256': current_sha, 'current_sha256_short': _short_sha(current_sha),
            'needs_refreeze': True,
            'freeze': {}, 'business_snapshot': {}, 'corpus': {}, 'denominators': {},
            'counts': {'cases': 0, 'turns': 0, 'sql_targets': 0, 'rag_targets': 0},
            'quota_checks': _empty_quota_checks(), 'quota_ok': False, 'quota_problems': [],
            'ready_cases': 0, 'not_ready_cases': 0, 'total_cases': 0,
            'not_ready': [], 'formal_batch_allowed': False,
            'freeze_job': freeze_job, 'freezing': freezing, 'blockers': blockers,
            'warnings': [error],
        }

    denominators = manifest.get('denominators') if isinstance(manifest.get('denominators'), dict) else {}
    freeze = manifest.get('freeze') if isinstance(manifest.get('freeze'), dict) else {}
    corpus = manifest.get('corpus') if isinstance(manifest.get('corpus'), dict) else {}
    snapshot = (manifest.get('business_snapshot')
                if isinstance(manifest.get('business_snapshot'), dict) else {})
    frozen_sha = manifest.get('dataset_sha256')
    ready_cases = _int_value(manifest.get('ready_cases')) or 0
    not_ready_cases = _int_value(manifest.get('not_ready_cases')) or 0
    total_cases = _int_value(denominators.get('cases')) or 0

    readiness = _read_readiness()
    readiness_ready = sum(1 for row in readiness if row.get('ready'))
    readiness_not_ready = len(readiness) - readiness_ready
    cases = _read_cases() if not_ready_cases else []
    not_ready = _not_ready_rows(readiness, cases)

    quota, quota_error = _quota_spec()
    quota_checks = _quota_checks(denominators, quota) if quota is not None else _empty_quota_checks()
    manifest_quota_problems = [str(problem) for problem in (manifest.get('quota_problems') or [])]

    warnings = []
    if quota_error:
        warnings.append('无法核对配额：' + quota_error)
    if readiness and (readiness_ready != ready_cases or readiness_not_ready != not_ready_cases):
        warnings.append(f'readiness.json 与 manifest 计数不一致：readiness 就绪 {readiness_ready} / '
                        f'未就绪 {readiness_not_ready}，manifest 就绪 {ready_cases} / 未就绪 {not_ready_cases}')
    if not cases and not_ready_cases:
        warnings.append('未就绪用例的明细读取失败：cases.jsonl 缺失或无法解析')
    if manifest_quota_problems:
        warnings.append(f'冻结时发现的配额 / 结构问题 {len(manifest_quota_problems)} 项')
    if not quota_checks.get('ok') and not quota_error:
        warnings.append('当前冻结分母与 dataset.yaml 配额的核对结果不一致')

    refreshed = needs_refreeze(frozen_sha, current_sha)
    return {
        'ok': True, 'available': True, 'error': None,
        'dataset': manifest.get('dataset'),
        'version': manifest.get('version'),
        'built_at': manifest.get('built_at'),
        'dataset_sha256': frozen_sha,
        'dataset_sha256_short': _short_sha(frozen_sha),
        'current_sha256': current_sha,
        'current_sha256_short': _short_sha(current_sha),
        'needs_refreeze': refreshed,
        'freeze': freeze,
        'business_snapshot': snapshot,
        'corpus': corpus,
        'denominators': denominators,
        'counts': {'cases': total_cases, 'turns': _int_value(denominators.get('turns')) or 0,
                   'sql_targets': _int_value(denominators.get('sql_targets')) or 0,
                   'rag_targets': _int_value(denominators.get('rag_targets')) or 0},
        'quota_checks': quota_checks,
        'quota_ok': bool(quota_checks.get('ok')) and not manifest_quota_problems,
        'quota_problems': manifest_quota_problems,
        'ready_cases': ready_cases,
        'not_ready_cases': not_ready_cases,
        'total_cases': total_cases,
        'not_ready': not_ready,
        'formal_batch_allowed': bool(manifest.get('formal_batch_allowed')),
        'freeze_job': freeze_job,
        'freezing': freezing,
        'blockers': blockers,
        'warnings': warnings,
    }


# ------------------------------------------------------------------ history (DS-04)
def _history_item(archive, manifest):
    denominators = manifest.get('denominators') if isinstance(manifest.get('denominators'), dict) else {}
    sha = manifest.get('dataset_sha256')
    return {
        'archive': archive,
        'version': manifest.get('version'),
        'dataset': manifest.get('dataset'),
        'built_at': manifest.get('built_at'),
        'archived_at': _archive_time(archive),
        'dataset_sha256': sha,
        'dataset_sha256_short': _short_sha(sha),
        'cases': _int_value(denominators.get('cases')) or 0,
        'turns': _int_value(denominators.get('turns')) or 0,
        'ready_cases': _int_value(manifest.get('ready_cases')) or 0,
        'not_ready_cases': _int_value(manifest.get('not_ready_cases')) or 0,
        'formal_batch_allowed': bool(manifest.get('formal_batch_allowed')),
        'quota_problems_count': len(manifest.get('quota_problems') or []),
    }


def history():
    """历史版本列表（不含当前版本），按冻结时间倒序。"""
    items = []
    root = Path(common.FROZEN_HISTORY)
    if root.is_dir():
        for directory in root.iterdir():
            if not directory.is_dir():
                continue
            manifest = _read_json(directory / 'manifest.json', None)
            if isinstance(manifest, dict):
                items.append(_history_item(directory.name, manifest))
    items.sort(key=lambda item: (str(item.get('built_at') or ''), item['archive']), reverse=True)
    return {'history': items, 'count': len(items)}


# ------------------------------------------------------------------ cases (DS-02)
def _facets(cases, quota):
    """类型 / 子类筛选项与计数；排序优先取 dataset.yaml 配额中的顺序。"""
    quota_categories = (quota.get('categories') if isinstance(quota, dict) else None) or {}
    category_order = {name: index for index, name in enumerate(quota_categories)}
    subcategory_order = {
        name: {sub: index for index, sub in enumerate((info or {}).get('subcategories') or {})}
        for name, info in quota_categories.items()
    }
    counts, sub_counts, first_seen, sub_first_seen = {}, {}, {}, {}
    for index, case in enumerate(cases):
        category = str(case.get('category') or '未分类')
        subcategory = str(case.get('subcategory') or '')
        counts[category] = counts.get(category, 0) + 1
        first_seen.setdefault(category, index)
        key = (category, subcategory)
        sub_counts[key] = sub_counts.get(key, 0) + 1
        sub_first_seen.setdefault(key, index)
    categories = []
    for category in sorted(counts, key=lambda name: (category_order.get(name, len(category_order)),
                                                     first_seen.get(name, 0), name)):
        subs = []
        order = subcategory_order.get(category, {})
        keys = [key for key in sub_counts if key[0] == category]
        for key in sorted(keys, key=lambda item: (order.get(item[1], len(order)),
                                                  sub_first_seen.get(item, 0), item[1])):
            subs.append({'name': key[1], 'count': sub_counts[key]})
        categories.append({'name': category, 'count': counts[category], 'subcategories': subs})
    return categories


def _case_search_text(case):
    """关键词搜索范围：用例编号、各轮问题、RAG 检索问题与答案要点（DS-02）。"""
    parts = [str(case.get('id') or '')]
    for turn in case.get('turns') or []:
        if not isinstance(turn, dict):
            continue
        parts.append(str(turn.get('question') or ''))
        for target in turn.get('targets') or []:
            gold = target.get('gold') if isinstance(target, dict) else None
            if not isinstance(gold, dict):
                continue
            parts.append(str(gold.get('retrieval_question') or ''))
            parts.extend(str(point) for point in (gold.get('answer_points') or []))
    return '\n'.join(parts).lower()


def _summarize_question(text, limit=110):
    collapsed = ' '.join(str(text or '').split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[:limit].rstrip() + '…'


def _case_item(case, readiness_map):
    turns = [turn for turn in (case.get('turns') or []) if isinstance(turn, dict)]
    targets = [target for turn in turns for target in (turn.get('targets') or [])
               if isinstance(target, dict)]
    modes = []
    for turn in turns:
        route = turn.get('route') if isinstance(turn.get('route'), dict) else {}
        mode = route.get('mode')
        if mode and mode not in modes:
            modes.append(mode)
    question = str(turns[0].get('question') or '') if turns else ''
    row = readiness_map.get(case.get('id')) or {}
    return {
        'id': case.get('id'),
        'category': case.get('category'),
        'subcategory': case.get('subcategory'),
        'session': case.get('session') or ('multi' if len(turns) > 1 else 'single'),
        'turns': len(turns),
        'question': question,
        'question_summary': _summarize_question(question),
        'routes': modes,
        'route_text': ' → '.join(modes),
        'targets': len(targets),
        'sql_targets': sum(1 for target in targets if target.get('kind') == 'sql'),
        'rag_targets': sum(1 for target in targets if target.get('kind') == 'rag'),
        'ready': bool(row.get('ready', True)),
        'problems': [str(problem) for problem in (row.get('problems') or [])],
    }


def _clean_text(value, label, max_length):
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    text = value.strip()
    if not text:
        return None
    if len(text) > max_length:
        raise ValidationError(f'{label}过长：最多 {max_length} 个字符')
    return text


def _int_param(value, name, *, default, minimum, maximum):
    if value is None or value == '':
        return default
    if isinstance(value, bool):
        raise ValidationError(f'{name} 必须是整数')
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValidationError(f'{name} 必须是整数：{value}') from None
    if number < minimum or number > maximum:
        raise ValidationError(f'{name} 超出范围（{minimum}–{maximum}）：{number}')
    return number


def list_cases(category=None, subcategory=None, q=None, limit=None, offset=None):
    """用例浏览：类型 / 子类过滤 + 关键词搜索 + 分页（默认 25 条 / 页）。"""
    category = _clean_text(category, '用例类型', MAX_CASE_ID_LENGTH)
    subcategory = _clean_text(subcategory, '用例子类', MAX_CASE_ID_LENGTH)
    keyword = _clean_text(q, '关键词', MAX_QUERY_LENGTH)
    limit = _int_param(limit, 'limit', default=CASE_PAGE_SIZE, minimum=1, maximum=MAX_CASE_PAGE_SIZE)
    offset = _int_param(offset, 'offset', default=0, minimum=0, maximum=MAX_OFFSET)

    manifest = _read_json(common.FROZEN_DIR / 'manifest.json', None)
    manifest = manifest if isinstance(manifest, dict) else {}
    cases = _read_cases()
    quota, _quota_error = _quota_spec()
    facets = _facets(cases, quota) if cases else []

    category_names = [item['name'] for item in facets]
    if category and category not in category_names:
        raise ValidationError(f'未知用例类型：{category}')
    if subcategory:
        allowed = {sub['name'] for item in facets
                   if not category or item['name'] == category
                   for sub in item['subcategories']}
        if subcategory not in allowed:
            scope = f'类型「{category}」下' if category else ''
            raise ValidationError(f'{scope}未知用例子类：{subcategory}')

    selected = []
    for case in cases:
        if category and case.get('category') != category:
            continue
        if subcategory and case.get('subcategory') != subcategory:
            continue
        if keyword and keyword.lower() not in _case_search_text(case):
            continue
        selected.append(case)

    readiness = _read_readiness()
    readiness_map = {row['id']: row for row in readiness}
    total = len(selected)
    items = [_case_item(case, readiness_map) for case in selected[offset:offset + limit]]
    pages = max(1, math.ceil(total / limit)) if total else 0
    page = offset // limit + 1 if limit else 1
    if pages:
        page = min(page, pages)
    available = bool(cases) or bool(manifest)
    error = None
    if not available:
        error = '评测集尚未冻结：先运行 python3.12 evals/build.py'
    return {
        'cases': items,
        'total': total,
        'all_total': len(cases),
        'ready_total': sum(1 for case in cases if (readiness_map.get(case.get('id')) or {}).get('ready', True)),
        'not_ready_total': sum(1 for case in cases if not (readiness_map.get(case.get('id')) or {}).get('ready', True)),
        'limit': limit,
        'offset': offset,
        'page': page,
        'pages': pages,
        'has_prev': offset > 0,
        'has_next': offset + limit < total,
        'prev_offset': max(0, offset - limit),
        'next_offset': offset + limit,
        'filters': {'category': category, 'subcategory': subcategory, 'q': keyword},
        'facets': {'categories': facets, 'total': len(cases)},
        'dataset': {'version': manifest.get('version'), 'built_at': manifest.get('built_at'),
                    'dataset_sha256': manifest.get('dataset_sha256'),
                    'dataset_sha256_short': _short_sha(manifest.get('dataset_sha256'))},
        'available': available,
        'error': error,
    }


def _detail_target(target):
    gold = target.get('gold') if isinstance(target.get('gold'), dict) else {}
    kind = target.get('kind')
    return {
        'id': target.get('id'),
        'kind': kind,
        'kind_label': 'SQL' if kind == 'sql' else ('RAG' if kind == 'rag' else str(kind or '')),
        'gold': gold,
        'compare': gold.get('compare'),
        'compare_label': COMPARE_LABELS.get(gold.get('compare'), gold.get('compare')),
    }


def case_detail(case_id):
    """用例详情：完整金标（路由、SQL 口径 / 参考 SQL / 标准结果、RAG 证据组 / 答案要点 / 禁止断言）。"""
    case_id = _clean_text(case_id, '用例编号', MAX_CASE_ID_LENGTH)
    if not case_id:
        raise ValidationError('用例编号不能为空')
    cases = _read_cases()
    case = next((item for item in cases if item.get('id') == case_id), None)
    if case is None:
        if not cases:
            raise NotFoundError('评测集尚未冻结或没有用例：先运行 python3.12 evals/build.py')
        raise NotFoundError(f'用例不存在：{case_id}')

    readiness_map = {row['id']: row for row in _read_readiness()}
    ready_row = readiness_map.get(case_id) or {}
    turns = []
    for index, turn in enumerate(case.get('turns') or [], 1):
        if not isinstance(turn, dict):
            continue
        route = turn.get('route') if isinstance(turn.get('route'), dict) else {}
        mode = route.get('mode')
        targets = [_detail_target(target) for target in (turn.get('targets') or [])
                   if isinstance(target, dict)]
        turns.append({
            'turn': turn.get('turn') or index,
            'question': turn.get('question') or '',
            'route': {
                'mode': mode,
                'mode_label': common.MODE_ZH.get(mode, mode),
                'capabilities': list(route.get('capabilities') or []),
            },
            'targets': targets,
        })
    all_targets = [target for turn in turns for target in turn['targets']]
    manifest = _read_json(common.FROZEN_DIR / 'manifest.json', {})
    manifest = manifest if isinstance(manifest, dict) else {}
    return {
        'id': case.get('id'),
        'category': case.get('category'),
        'subcategory': case.get('subcategory'),
        'session': case.get('session') or ('multi' if len(turns) > 1 else 'single'),
        'ready': bool(ready_row.get('ready', True)),
        'problems': [str(problem) for problem in (ready_row.get('problems') or [])],
        'note': case.get('note'),
        'evidence_gap': case.get('evidence_gap'),
        'turns': turns,
        'targets': len(all_targets),
        'sql_targets': sum(1 for target in all_targets if target['kind'] == 'sql'),
        'rag_targets': sum(1 for target in all_targets if target['kind'] == 'rag'),
        'dataset': {
            'version': manifest.get('version'),
            'built_at': manifest.get('built_at'),
            'dataset_sha256': manifest.get('dataset_sha256'),
            'dataset_sha256_short': _short_sha(manifest.get('dataset_sha256')),
            'business_date': (manifest.get('freeze') or {}).get('business_date'),
        },
    }


# ------------------------------------------------------------------ freeze (DS-03)
def freeze():
    """提交冻结任务：有排队 / 执行中的批次或任务时抛 ConflictError（409）。"""
    with _FREEZE_LOCK:
        blockers = active_blockers()
        if blockers['busy']:
            raise ConflictError('存在排队或执行中的批次 / 任务，暂不能冻结评测集：'
                                + blockers['message'] + '。请等批次或任务结束后重试。')
        job_id = jobs.submit('freeze', None, {})
    LOG.info('评测集冻结任务已提交：id=%d', job_id)
    job = jobs.get(job_id) or {'id': job_id, 'kind': 'freeze', 'status': 'queued'}
    return {
        'job': _compact_job(job),
        'message': f'冻结任务 #{job_id} 已提交（排队中）。任务完成后刷新概览即可看到新的冻结时间；'
                   '上一版会自动归档到历史版本。',
    }


__all__ = [
    'ACTIVE_BATCH_STATUSES', 'ACTIVE_JOB_STATUSES', 'CASE_PAGE_SIZE', 'COMPARE_LABELS',
    'ConflictError', 'DatasetError', 'MAX_CASE_PAGE_SIZE', 'MAX_QUERY_LENGTH',
    'NotFoundError', 'ValidationError',
    'active_blockers', 'case_detail', 'freeze', 'history', 'latest_freeze_job', 'list_cases',
    'needs_refreeze', 'overview',
]

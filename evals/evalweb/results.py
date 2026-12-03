"""评测结果数据服务层。

职责：
  * 合并平台批次（SQLite batches 表）与命令行批次（evals/runs/ 下由 run.py/score.py 生成的批次），
    按评测集版本分组，生成结果首页所需的批次摘要、7 项指标、完整性/复核进度与默认版本；
  * 生成批次看板结构化数据：直接读取 evals/runs/<批次>/report.json 与 scores.jsonl，
    给出分类型结果、路由混淆矩阵、满意度分布、时延分布、tokens/成本与逐题明细；
  * 版本优先级：report.json -> dataset.version；没有报告时取 batch.json -> frozen_manifest.version；
  * 平台批次的来源标记为「平台」，命令行批次标记为「命令行」并显示 transport 的地址作为环境。

只读约定：
  * 不修改 evals/runs/ 下的任何文件（真实批次只读；验收用临时副本由调用方自行创建/删除）；
  * 不修改 evals/datasets/ 下的冻结评测集，只读取 manifest.json 取版本与冻结时间；
  * 不写平台数据库，批次状态/进度只从 batches 表读取。

页面渲染不在这里：ui.py 只接收本模块返回的字典（全部动态文本在渲染时转义）。
"""
from __future__ import annotations

import json
import logging
import math
import re
from pathlib import Path

from evalkit import common

from . import batches, store

LOG = logging.getLogger('evalweb.results')

RUNS_ROOT = common.RUNS_ROOT
REPORT_FILENAME = 'report.json'
BATCH_DOC_FILENAME = 'batch.json'
SCORES_FILENAME = 'scores.jsonl'

SOURCE_PLATFORM = 'platform'
SOURCE_COMMAND = 'command'
SOURCE_LABELS = {SOURCE_PLATFORM: '平台', SOURCE_COMMAND: '命令行'}

# 状态与模式中文名：与平台批次（batches.py）保持一致，命令行批次补一个“未评分”状态。
STATUS_LABELS = dict(batches.STATUS_LABELS)
STATUS_LABELS.setdefault('partial', '部分报告')
STATUS_LABELS.setdefault('unknown', '状态未知')
MODE_LABELS = dict(batches.MODE_LABELS)
MODE_ZH = dict(common.MODE_ZH)

# 逐轮运行的终态（与离线看板一致）。
RUN_STATUS_LABELS = {
    'succeeded': '完成', 'failed': '失败', 'clarify': '澄清', 'partial': '部分完成',
    'cancelled': '已取消', 'budget_exceeded': '预算耗尽', 'client_timeout': '客户端超时',
    'connection_error': '连接失败', 'exception': '异常', 'aborted': '已中止',
}
# 失败记录里的指标名到短的列标签（逐题明细“是否失败”展示用）。
FAILURE_METRIC_LABELS = {
    '路由准确率': '路由',
    'SQL准确率': 'SQL',
    'RAG证据召回': '召回',
    'RAG答案满意度': '满意度',
    '运行完成': '运行',
}
_TRANSPORT_URL_RE = re.compile(r'(https?://[^\s]+)')

# 结果首页趋势图的指标：取每批次报告里直接给出的口径。
TREND_METRICS = (
    ('routing', '路由准确率（工具路径）', 'accuracy_pct', '%', 0, 100),
    ('sql', 'SQL 准确率', 'accuracy_pct', '%', 0, 100),
    ('rag_recall', 'RAG 证据召回 Recall@5', 'mean_recall_at_5', '', 0, 1),
    ('rag_satisfaction', 'RAG 答案满意度', 'mean_score', '', 0, 5),
)


class ResultError(RuntimeError):
    """结果服务可预期的业务错误：API 层据此映射 400 / 404。"""

    status = 400
    code = 'validation_error'

    def __init__(self, message):
        super().__init__(message)


class NotFoundError(ResultError):
    """批次（或报告）不存在（HTTP 404）。"""

    status = 404
    code = 'not_found'


# ------------------------------------------------------------------ 基础读取
def _read_json(path: Path):
    """读取 JSON 文件；不存在或损坏时返回 None（结果页对坏文件容错）。"""
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return None
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        LOG.warning('结果文件不是合法 JSON：%s', path)
        return None
    return data if isinstance(data, dict) else None


def _read_jsonl(path: Path) -> list:
    """读取 JSONL（逐行容错：坏行跳过），不修改文件。"""
    rows = []
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return rows
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _parse_json(text, default=None):
    """JSON 文本 -> 对象；空值/损坏时返回 default（只读复用，不抛异常）。"""
    if text is None or text == '':
        return default
    if isinstance(text, (dict, list)):
        return text
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _count_lines(path: Path) -> int:
    try:
        return sum(1 for line in path.read_text(encoding='utf-8').splitlines() if line.strip())
    except OSError:
        return 0


def _safe_name(name) -> str:
    """批次名合法性检查（防路径穿越：与平台批次同规则）。"""
    if not isinstance(name, str) or not name.strip():
        raise NotFoundError(f'批次不存在：{name!r}')
    text = name.strip()
    try:
        return common.check_batch_name(text)
    except common.ConfigError:
        raise NotFoundError(f'批次不存在：{name!r}') from None


def _transport_address(transport) -> str:
    """从 transport 文本（如 ``HTTP POST http://127.0.0.1:18000/v1/agent/run``）取地址。"""
    match = _TRANSPORT_URL_RE.search(str(transport or ''))
    if not match:
        return ''
    url = match.group(1).rstrip('/')
    for suffix in ('/v1/agent/run', '/agent/run'):
        if url.endswith(suffix):
            url = url[: -len(suffix)]
            break
    return url


def _progress(done, total, *, status=None) -> dict:
    done = int(done or 0)
    total = int(total or 0)
    if total > 0:
        percent = round(100.0 * min(done, total) / total, 1)
    else:
        percent = 100.0 if status == 'completed' else 0.0
    return {'done': done, 'total': total, 'percent': percent}


def _empty_metrics() -> dict:
    """没有报告时的指标占位（页面显示「—」）。"""
    return {
        'routing': {'correct': None, 'total': None, 'accuracy_pct': None},
        'sql': {'correct': None, 'total': None, 'accuracy_pct': None},
        'rag_recall': {'targets': None, 'mean_recall_at_5': None, 'full_hit_targets': None},
        'rag_satisfaction': {'targets': None, 'scored': None, 'pending': None, 'mean_score': None,
                             'distribution': {}},
        'cost': {'runs': None, 'metered_runs': None, 'metering_coverage_pct': None,
                 'mean_llm_tokens_per_run': None, 'observed_llm_tokens_lower_bound': None,
                 'mean_requests_per_run': None},
        'latency': {'single_mean_s': None, 'single_p50_s': None, 'single_p95_s': None,
                    'multi_mean_s': None, 'multi_p50_s': None, 'multi_p95_s': None,
                    'multi_group_mean_s': None, 'multi_group_p50_s': None, 'multi_group_p95_s': None},
    }


def _report_metrics(report) -> dict:
    """report.json 的 7 项指标摘要（字段名与报告一致，页面直接展示）。"""
    if not isinstance(report, dict):
        return _empty_metrics()
    routing = report.get('routing') or {}
    sql = report.get('sql') or {}
    recall = report.get('rag_recall') or {}
    satisfaction = report.get('rag_satisfaction') or {}
    cost = report.get('cost') or {}
    latency = report.get('latency') or {}
    single = latency.get('single') or {}
    multi_per_turn = latency.get('multi_per_turn') or {}
    multi_group = latency.get('multi_group') or {}
    return {
        'routing': {'correct': routing.get('correct'), 'total': routing.get('total'),
                    'accuracy_pct': routing.get('accuracy_pct')},
        'sql': {'correct': sql.get('correct'), 'total': sql.get('total'),
                'accuracy_pct': sql.get('accuracy_pct')},
        'rag_recall': {'targets': recall.get('targets'),
                       'mean_recall_at_5': recall.get('mean_recall_at_5'),
                       'full_hit_targets': recall.get('full_hit_targets'),
                       'zero_hit_targets': recall.get('zero_hit_targets')},
        'rag_satisfaction': {'targets': satisfaction.get('targets'), 'scored': satisfaction.get('scored'),
                             'pending': satisfaction.get('pending'),
                             'mean_score': satisfaction.get('mean_score'),
                             'distribution': satisfaction.get('distribution') or {},
                             'judge_model': satisfaction.get('judge_model')},
        'cost': {'runs': cost.get('runs'), 'metered_runs': cost.get('metered_runs'),
                 'metering_coverage_pct': cost.get('metering_coverage_pct'),
                 'mean_llm_tokens_per_run': cost.get('mean_llm_tokens_per_run'),
                 'observed_llm_tokens_lower_bound': cost.get('observed_llm_tokens_lower_bound'),
                 'mean_requests_per_run': cost.get('mean_requests_per_run')},
        'latency': {'single_mean_s': single.get('mean_s'), 'single_p50_s': single.get('p50_s'),
                    'single_p95_s': single.get('p95_s'),
                    'multi_mean_s': multi_per_turn.get('mean_s'),
                    'multi_p50_s': multi_per_turn.get('p50_s'),
                    'multi_p95_s': multi_per_turn.get('p95_s'),
                    'multi_group_mean_s': multi_group.get('mean_s'),
                    'multi_group_p50_s': multi_group.get('p50_s'),
                    'multi_group_p95_s': multi_group.get('p95_s')},
    }


def _review_progress(name) -> dict | None:
    """人工复核进度：已复核 / 抽查清单总数（文件不存在时返回 None）。"""
    directory = RUNS_ROOT / name
    sample_path = directory / 'review_sample.jsonl'
    if not sample_path.exists():
        return None
    sample = _read_jsonl(sample_path)
    reviewed = 0
    manual_path = directory / 'manual_reviews.jsonl'
    if manual_path.exists():
        reviewed = len({row.get('target_key') for row in _read_jsonl(manual_path) if row.get('target_key')})
    return {'reviewed': reviewed, 'total': len(sample)}


def _files(name) -> dict:
    directory = RUNS_ROOT / name
    return {
        'batch_json': (directory / BATCH_DOC_FILENAME).exists(),
        'runs_jsonl': (directory / 'runs.jsonl').exists(),
        'report_json': (directory / REPORT_FILENAME).exists(),
        'report_md': (directory / 'report.md').exists(),
        'dashboard_html': (directory / 'dashboard.html').exists(),
        'review_sample_jsonl': (directory / 'review_sample.jsonl').exists(),
    }




# ------------------------------------------------------------------ 冻结版本元信息
def _frozen_version_index() -> dict:
    """评测集版本 -> 冻结信息（built_at / business_date / dataset_sha256）。

    同时读取当前冻结版本与 frozen/history/ 下的历史版本 manifest；
    同一版本出现多次时取 built_at 最新的一份（当前冻结优先于历史归档）。
    """
    index = {}
    try:
        directories = common.frozen_versions()
    except Exception:  # noqa: BLE001 - 读不到冻结集不影响历史结果展示
        directories = []
    for directory in directories:
        manifest_path = Path(directory) / 'manifest.json'
        try:
            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(manifest, dict):
            continue
        version = manifest.get('version')
        if not version:
            continue
        built_at = manifest.get('built_at') or ''
        current = index.get(version)
        if current is None or str(built_at) >= str(current.get('built_at') or ''):
            index[version] = {
                'version': version,
                'built_at': manifest.get('built_at'),
                'dataset_sha256': manifest.get('dataset_sha256'),
                'business_date': (manifest.get('freeze') or {}).get('business_date'),
                'dataset': manifest.get('dataset'),
            }
    return index


# ------------------------------------------------------------------ 批次摘要
def _business_date(report, batch_doc) -> str | None:
    dataset = (report or {}).get('dataset') or {}
    freeze = dataset.get('freeze') or {}
    frozen = (batch_doc or {}).get('frozen_manifest') or {}
    frozen_freeze = frozen.get('freeze') or {}
    return freeze.get('business_date') or frozen_freeze.get('business_date')


def _report_version(report, batch_doc) -> str | None:
    """版本优先级：report.json -> dataset.version；无报告 -> batch.json 冻结清单。"""
    dataset = (report or {}).get('dataset') or {}
    if dataset.get('version'):
        return dataset.get('version')
    frozen = (batch_doc or {}).get('frozen_manifest') or {}
    return frozen.get('version')


def _finalize_summary(summary) -> dict:
    """补状态中文名、进度百分比与排序时间。"""
    summary['status_label'] = STATUS_LABELS.get(str(summary.get('status') or ''), summary.get('status') or '—')
    summary['mode_label'] = MODE_LABELS.get(str(summary.get('mode') or ''), summary.get('mode') or '—')
    summary['source_label'] = SOURCE_LABELS.get(summary.get('source'), summary.get('source') or '—')
    summary['progress'] = _progress(summary.get('progress_done'), summary.get('progress_total'),
                                    status=summary.get('status'))
    summary['sort_time'] = (summary.get('started_at') or summary.get('scored_at')
                            or summary.get('created_at') or '')
    return summary


def _summarize_run(name) -> dict:
    """命令行批次摘要：从 evals/runs/<批次>/ 的 batch.json / report.json 读取（只读）。"""
    directory = RUNS_ROOT / name
    report = _read_json(directory / REPORT_FILENAME)
    batch_doc = _read_json(directory / BATCH_DOC_FILENAME) or {}
    completeness = (report or {}).get('completeness') or {}
    review = (report or {}).get('review') or {}
    transport = ((report or {}).get('system') or {}).get('transport') or batch_doc.get('transport')
    address = _transport_address(transport)
    if report is not None:
        status = 'completed'
        done = completeness.get('recorded_turns') or 0
        total = completeness.get('expected_turns') or 0
    else:
        status = 'interrupted'
        done = _count_lines(directory / 'runs.jsonl')
        total = len(batch_doc.get('selected_cases') or []) * int(batch_doc.get('repeat') or 1)
    summary = {
        'name': name,
        'source': SOURCE_COMMAND,
        'source_label': SOURCE_LABELS[SOURCE_COMMAND],
        'status': status,
        'mode': (report or {}).get('mode') or batch_doc.get('mode'),
        'dataset_version': _report_version(report, batch_doc),
        'dataset_sha256': (((report or {}).get('dataset') or {}).get('dataset_sha256')
                           or ((batch_doc.get('frozen_manifest') or {}).get('dataset_sha256'))),
        'business_date': _business_date(report, batch_doc),
        'environment': {'id': None, 'name': '', 'base_url': address, 'transport': transport or ''},
        'progress_done': done,
        'progress_total': total,
        'created_at': batch_doc.get('started_at'),
        'started_at': batch_doc.get('started_at'),
        'ended_at': batch_doc.get('ended_at'),
        'scored_at': (report or {}).get('scored_at'),
        'repeat': int((report or {}).get('repeat') or batch_doc.get('repeat') or 1),
        'report_available': report is not None,
        'dashboard_available': report is not None,
        'partial_report': bool(completeness.get('partial_report')),
        'completeness': {
            'expected_turns': completeness.get('expected_turns'),
            'recorded_turns': completeness.get('recorded_turns'),
            'missing_turns': len(completeness.get('missing_turns') or []),
            'satisfaction_pending': completeness.get('satisfaction_pending'),
        },
        'review': {'random': review.get('random'), 'targeted': review.get('targeted'),
                   'seed': review.get('seed')},
        'metrics': _report_metrics(report),
        'review_progress': _review_progress(name),
        'files': _files(name),
        'detached': not (RUNS_ROOT / name).is_dir(),
    }
    return _finalize_summary(summary)


def _summarize_db(name, row) -> dict:
    """平台批次摘要：状态/进度/环境快照取 batches 表，报告/指标取 runs 目录（若有）。"""
    directory = RUNS_ROOT / name
    report = _read_json(directory / REPORT_FILENAME)
    batch_doc = _read_json(directory / BATCH_DOC_FILENAME) or {}
    snapshot = _parse_json(row.get('environment_snapshot'), {}) or {}
    if not isinstance(snapshot, dict):
        snapshot = {}
    transport = ((report or {}).get('system') or {}).get('transport') or batch_doc.get('transport')
    completeness = (report or {}).get('completeness') or {}
    review = (report or {}).get('review') or {}
    version = _report_version(report, batch_doc) or row.get('dataset_version')
    summary = {
        'name': name,
        'source': SOURCE_PLATFORM,
        'source_label': SOURCE_LABELS[SOURCE_PLATFORM],
        'status': row.get('status'),
        'mode': row.get('mode') or (report or {}).get('mode'),
        'dataset_version': version,
        'dataset_sha256': (((report or {}).get('dataset') or {}).get('dataset_sha256')
                           or ((batch_doc.get('frozen_manifest') or {}).get('dataset_sha256'))),
        'business_date': _business_date(report, batch_doc),
        'environment': {'id': snapshot.get('id'), 'name': snapshot.get('name') or '',
                        'base_url': snapshot.get('base_url') or _transport_address(transport),
                        'transport': transport or ''},
        'progress_done': int(row.get('progress_done') or 0),
        'progress_total': int(row.get('progress_total') or 0),
        'created_at': row.get('created_at'),
        'started_at': row.get('started_at'),
        'ended_at': row.get('ended_at'),
        'scored_at': (report or {}).get('scored_at'),
        'repeat': int((report or {}).get('repeat') or row.get('repeat') or 1),
        'report_available': report is not None,
        'dashboard_available': report is not None,
        'partial_report': bool(completeness.get('partial_report')),
        'completeness': {
            'expected_turns': completeness.get('expected_turns'),
            'recorded_turns': completeness.get('recorded_turns'),
            'missing_turns': len(completeness.get('missing_turns') or []),
            'satisfaction_pending': completeness.get('satisfaction_pending'),
        },
        'review': {'random': review.get('random'), 'targeted': review.get('targeted'),
                   'seed': review.get('seed')},
        'metrics': _report_metrics(report),
        'review_progress': _review_progress(name),
        'files': _files(name),
        'detached': not directory.is_dir(),
    }
    return _finalize_summary(summary)


def _run_dir_names() -> list[str]:
    """evals/runs/ 下可识别的真实命令行批次目录（有 batch.json 或 report.json）。"""
    try:
        entries = [entry for entry in RUNS_ROOT.iterdir() if entry.is_dir()]
    except OSError:
        return []
    names = []
    for directory in entries:
        if not ((directory / BATCH_DOC_FILENAME).exists() or (directory / REPORT_FILENAME).exists()):
            continue
        try:
            common.check_batch_name(directory.name)
        except common.ConfigError:
            continue
        names.append(directory.name)
    return sorted(names)


def _db_rows() -> dict:
    """平台批次行（按名称索引）；数据库不可用时返回空（只展示命令行批次）。"""
    try:
        rows = store.query('SELECT * FROM batches ORDER BY created_at')
    except Exception as exc:  # noqa: BLE001 - 结果页优先保证可用（批次数会在页面提示）
        LOG.warning('读取平台批次失败，仅展示命令行批次：%s', exc)
        return {}
    return {row['name']: row for row in rows}


def collect_batches() -> list[dict]:
    """合并平台批次与命令行批次（同名以平台批次为准，报告/文件信息仍取 runs 目录）。"""
    rows = _db_rows()
    items = [_summarize_db(name, row) for name, row in rows.items()]
    for name in _run_dir_names():
        if name in rows:
            continue
        items.append(_summarize_run(name))
    items.sort(key=lambda item: (item.get('sort_time') or '', item.get('name') or ''), reverse=True)
    return items


# ------------------------------------------------------------------ 版本分组
def _version_sort_key(version) -> tuple:
    parts = re.findall(r'\d+', str(version or ''))
    if parts:
        return (1, tuple(int(part) for part in parts))
    return (0, ())


def _default_version(items) -> str | None:
    """默认版本 = 该版本最近一次正式批次所在的版本（没有正式批次时取最近批次）。"""
    def latest(candidates):
        return max(candidates, key=lambda item: (item.get('sort_time') or '', item.get('name') or ''))['dataset_version']

    formals = [item for item in items if item.get('mode') == 'formal' and item.get('report_available')]
    if formals:
        return latest(formals)
    if items:
        return latest(items)
    return None


def version_groups(items) -> list[dict]:
    """按评测集版本分组（版本降序；组内按时间降序）。"""
    frozen = _frozen_version_index()
    buckets = {}
    for item in items:
        version = item.get('dataset_version') or '未标注'
        buckets.setdefault(version, []).append(item)
    groups = []
    for version, group in buckets.items():
        group.sort(key=lambda item: (item.get('sort_time') or '', item.get('name') or ''), reverse=True)
        meta = frozen.get(version) or {}
        formals = [item for item in group if item.get('mode') == 'formal' and item.get('report_available')]
        latest_formal = max(formals, key=lambda item: (item.get('sort_time') or '')) if formals else None
        business_dates = [item.get('business_date') for item in group if item.get('business_date')]
        groups.append({
            'version': version,
            'freeze_time': meta.get('built_at'),
            'business_date': (meta.get('business_date') or (business_dates[0] if business_dates else None)),
            'batch_count': len(group),
            'formal_count': sum(1 for item in group if item.get('mode') == 'formal'),
            'debug_count': sum(1 for item in group if item.get('mode') == 'debug'),
            'latest_formal': latest_formal['name'] if latest_formal else None,
            'latest_formal_scored_at': latest_formal.get('scored_at') if latest_formal else None,
            'latest_batch_at': max((item.get('sort_time') or '' for item in group), default=None),
            'batch_names': [item['name'] for item in group],
            'batches': group,
        })
    groups.sort(key=lambda group: _version_sort_key(group['version']), reverse=True)
    return groups


def results_payload(version=None) -> dict:
    """GET /api/results 与 /results 页面共用的数据：版本分组 + 当前版本批次摘要 + 默认版本。

    version 支持：
      * None      默认版本（该版本最近一次正式批次所在的版本）
      * 'all'     全部版本的全部批次
      * 具体版本  该版本下的批次（不存在的版本返回空列表，页面给出提示）
    """
    items = collect_batches()
    groups = version_groups(items)
    default_version = _default_version(items)
    known = {group['version'] for group in groups}
    if version is not None and str(version).strip():
        selected_version = str(version).strip()
    else:
        selected_version = default_version if default_version in known else (groups[0]['version'] if groups else None)
    if selected_version == 'all':
        selected_batches = list(items)
    else:
        selected_batches = next((group['batches'] for group in groups
                                 if group['version'] == selected_version), [])
    # API 契约：versions 的每组同时给出该版本下的批次摘要（batch 摘要引用同一批字典），
    # 顶层 batches 为当前所选版本的批次摘要（页面直接使用它，避免重复遍历）。
    versions = [{**group} for group in groups]
    return {
        'generated_at': common.now_iso(),
        'default_version': default_version,
        'selected_version': selected_version,
        'selected_version_valid': selected_version in known or selected_version == 'all',
        'total_batches': len(items),
        'source_counts': {
            'platform': sum(1 for item in items if item.get('source') == SOURCE_PLATFORM),
            'command': sum(1 for item in items if item.get('source') == SOURCE_COMMAND),
        },
        'batch_count': len(selected_batches),
        'versions': versions,
        'batches': selected_batches,
        'trend_metrics': [{'key': key, 'field': field, 'label': label, 'unit': unit,
                           'min': low, 'max': high} for key, label, field, unit, low, high in TREND_METRICS],
    }


# ------------------------------------------------------------------ 批次看板数据
def _turn_order(category) -> int:
    try:
        return batches.CATEGORY_ORDER.index(category)
    except ValueError:
        return len(batches.CATEGORY_ORDER)


def _index_scores(scores) -> dict:
    by_kind = {'route': [], 'sql': [], 'rag': [], 'run': []}
    for row in scores:
        kind = row.get('kind')
        if kind in by_kind:
            by_kind[kind].append(row)
    index = {}
    for kind, rows in by_kind.items():
        bucket = {}
        for row in rows:
            key = (str(row.get('case_id') or ''), int(row.get('repeat') or 1), int(row.get('turn') or 1))
            bucket.setdefault(key, []).append(row)
        index[kind] = bucket
    return index


def _status_label(status) -> str:
    text = str(status or '')
    if text.startswith('http_'):
        return f'接口错误 {text[5:]}'
    return RUN_STATUS_LABELS.get(text, text or '未执行')


def _build_turns(scores, report) -> list[dict]:
    """逐轮明细：路由 / SQL 目标 / RAG 目标的得分与终态（供逐题明细表与用例聚合）。"""
    index = _index_scores(scores)
    failures = {}
    for failure in (report or {}).get('failures') or []:
        if not isinstance(failure, dict):
            continue
        key = (str(failure.get('case_id') or ''), int(failure.get('repeat') or 1),
               int(failure.get('turn') or 1))
        metric = failure.get('metric') or ''
        if metric:
            failures.setdefault(key, set()).add(metric)

    keys = sorted(index['route'], key=lambda key: (_turn_order((index['route'][key][0] or {}).get('category')),
                                                   key[0], key[1], key[2]))
    turns = []
    for key in keys:
        route = index['route'][key][0]
        run_row = (index['run'].get(key) or [{}])[0]
        sql_rows = index['sql'].get(key, [])
        rag_rows = index['rag'].get(key, [])
        status = run_row.get('status') or route.get('status') or ''
        failed_metrics = failures.get(key, set())
        route_correct = bool(route.get('correct'))
        sql_ok = sum(1 for row in sql_rows if row.get('correct'))
        recalls = [row.get('recall_at_5') for row in rag_rows if row.get('recall_at_5') is not None]
        final_scores = [row.get('final_score') for row in rag_rows if row.get('final_score') is not None]
        complete = bool(run_row.get('complete'))
        if not route_correct:
            failed_metrics = failed_metrics | {'路由准确率'}
        if sql_rows and sql_ok < len(sql_rows):
            failed_metrics = failed_metrics | {'SQL准确率'}
        if recalls and min(recalls) < 1:
            failed_metrics = failed_metrics | {'RAG证据召回'}
        if final_scores and min(final_scores) <= 2:
            failed_metrics = failed_metrics | {'RAG答案满意度'}
        if not complete and status not in ('succeeded', 'clarify'):
            failed_metrics = failed_metrics | {'运行完成'}
        turns.append({
            'key': '|'.join(str(part) for part in key),
            'case': key[0],
            'repeat': key[1],
            'turn': key[2],
            'category': route.get('category') or '',
            'subcategory': route.get('subcategory') or '',
            'question': route.get('question') or '',
            'status': status,
            'status_label': _status_label(status),
            'complete': complete,
            'latency_s': run_row.get('latency_s'),
            'tokens': run_row.get('llm_tokens_observed'),
            'run_id': route.get('run_id') or run_row.get('run_id'),
            'trace_id': route.get('trace_id') or run_row.get('trace_id'),
            'route': {
                'expected': route.get('expected_path') or route.get('expected_mode') or '',
                'actual': route.get('actual_path') or route.get('actual_mode') or '',
                'expected_label': (common.PATH_ZH.get(route.get('expected_path'))
                                   or MODE_ZH.get(route.get('expected_mode')) or '—'),
                'actual_label': (common.PATH_ZH.get(route.get('actual_path'))
                                 or MODE_ZH.get(route.get('actual_mode')) or '—'),
                'expected_capabilities': route.get('expected_capabilities') or [],
                'actual_capabilities': route.get('actual_capabilities') or [],
                'tool_calls': route.get('tool_calls') or [],
                'correct': route_correct,
            },
            'sql_correct': sql_ok,
            'sql_total': len(sql_rows),
            'sql_targets': [{'target': row.get('target'), 'correct': bool(row.get('correct')),
                             'node': row.get('node_zh')} for row in sql_rows],
            'recall': min(recalls) if recalls else None,
            'satisfaction': min(final_scores) if final_scores else None,
            'rag_targets': [{'target': row.get('target'), 'recall_at_5': row.get('recall_at_5'),
                             'final_score': row.get('final_score'),
                             'model_score': row.get('model_score'),
                             'manual_review': row.get('manual_review')} for row in rag_rows],
            'failed_metrics': sorted(failed_metrics, key=lambda item: list(FAILURE_METRIC_LABELS).index(item)
                                     if item in FAILURE_METRIC_LABELS else 99),
            'failed': bool(failed_metrics),
        })
    return turns


def _build_cases(turns) -> list[dict]:
    """用例级汇总（逐题明细的下钻单位；多轮用例合并为一条）。"""
    cases = {}
    for turn in turns:
        case = cases.setdefault(turn['case'], {
            'case': turn['case'], 'category': turn['category'], 'subcategory': turn['subcategory'],
            'question': turn['question'], 'turn_count': 0, 'repeat': turn['repeat'],
            'route_correct': 0, 'route_total': 0, 'sql_correct': 0, 'sql_total': 0,
            'recalls': [], 'satisfactions': [], 'latencies': [], 'tokens': [],
            'failed': False, 'failed_metrics': set(), 'statuses': [],
            'run_ids': [], 'trace_ids': [],
        })
        case['turn_count'] += 1
        if turn['turn'] == 1:
            case['question'] = turn['question']
        case['route_total'] += 1
        case['route_correct'] += int(turn['route']['correct'])
        case['sql_correct'] += turn['sql_correct']
        case['sql_total'] += turn['sql_total']
        if turn['recall'] is not None:
            case['recalls'].append(turn['recall'])
        if turn['satisfaction'] is not None:
            case['satisfactions'].append(turn['satisfaction'])
        if turn['latency_s'] is not None:
            case['latencies'].append(turn['latency_s'])
        if turn['tokens'] is not None:
            case['tokens'].append(turn['tokens'])
        case['statuses'].append(turn['status'])
        case['failed'] = case['failed'] or turn['failed']
        case['failed_metrics'].update(turn['failed_metrics'])
        if turn['run_id']:
            case['run_ids'].append(turn['run_id'])
        if turn['trace_id']:
            case['trace_ids'].append(turn['trace_id'])
    order = {name: index for index, name in enumerate(batches.CATEGORY_ORDER)}
    rows = []
    for case in cases.values():
        statuses = case.pop('statuses')
        status = statuses[0] if statuses and all(item == statuses[0] for item in statuses) else 'partial'
        metrics = sorted(case.pop('failed_metrics'),
                          key=lambda item: list(FAILURE_METRIC_LABELS).index(item)
                          if item in FAILURE_METRIC_LABELS else 99)
        rows.append({
            'case': case['case'],
            'category': case['category'],
            'subcategory': case['subcategory'],
            'question': case['question'],
            'turn_count': case['turn_count'],
            'repeat': case['repeat'],
            'status': status,
            'status_label': _status_label(status),
            'route_correct': case['route_correct'],
            'route_total': case['route_total'],
            'sql_correct': case['sql_correct'],
            'sql_total': case['sql_total'],
            'recall': min(case['recalls']) if case['recalls'] else None,
            'satisfaction': min(case['satisfactions']) if case['satisfactions'] else None,
            'latency_s': max(case['latencies']) if case['latencies'] else None,
            'tokens': sum(case['tokens']) if case['tokens'] else None,
            'failed': case['failed'],
            'failed_metrics': metrics,
            'run_ids': case['run_ids'],
            'trace_ids': case['trace_ids'],
        })
    rows.sort(key=lambda row: (order.get(row['category'], len(order)), row['case']))
    return rows


def _mean(values):
    values = [value for value in values if value is not None]
    return round(sum(values) / len(values), 6) if values else None


def _p50(values):
    values = sorted(value for value in values if value is not None)
    if not values:
        return None
    return round(values[math.ceil(0.5 * len(values)) - 1], 6)


def _p95(values):
    values = sorted(value for value in values if value is not None)
    if not values:
        return None
    return round(values[math.ceil(0.95 * len(values)) - 1], 6)


def _build_categories(turns, scores) -> list[dict]:
    """分类型结果：各指标使用各自的分母（与离线看板口径一致）。"""
    categories = []
    names = []
    for turn in turns:
        if turn['category'] not in names:
            names.append(turn['category'])
    names.sort(key=lambda name: (_turn_order(name), name))
    by_kind = {'run': {}, 'rag': {}}
    for row in scores:
        kind = row.get('kind')
        if kind not in by_kind:
            continue
        key = (str(row.get('case_id') or ''), int(row.get('repeat') or 1), int(row.get('turn') or 1))
        by_kind[kind].setdefault(key, []).append(row)
    for name in names:
        group = [turn for turn in turns if turn['category'] == name]
        run_rows = [by_kind['run'].get((turn['case'], turn['repeat'], turn['turn']), [{}])[0]
                    for turn in group]
        rag_rows = [row for turn in group
                    for row in by_kind['rag'].get((turn['case'], turn['repeat'], turn['turn']), [])]
        done_latencies = [row.get('latency_s') for row in run_rows
                          if row.get('complete') and row.get('latency_s') is not None]
        metered = [row for row in run_rows if row.get('tokens_complete')]
        final_scores = [row.get('final_score') for row in rag_rows if row.get('final_score') is not None]
        category = {
            'name': name,
            'cases': len({turn['case'] for turn in group}),
            'turns': len(group),
            'route_ok': sum(1 for turn in group if turn['route']['correct']),
            'route_n': len(group),
            'sql_ok': sum(turn['sql_correct'] for turn in group),
            'sql_n': sum(turn['sql_total'] for turn in group),
            'rag_n': len(rag_rows),
            'recall': _mean([row.get('recall_at_5') for row in rag_rows]),
            'satisfaction': _mean(final_scores) if len(final_scores) == len(rag_rows) and rag_rows else None,
            'satisfaction_scored': len(final_scores),
            'tokens': (_mean([row.get('llm_tokens_observed') for row in run_rows])
                       if run_rows and len(metered) == len(run_rows) else None),
            'tokens_lower': sum(row.get('llm_tokens_observed') or 0 for row in run_rows),
            'requests': _mean([row.get('requests_total') or 0 for row in run_rows]),
            'latency_mean_s': _mean(done_latencies),
            'latency_p50_s': _p50(done_latencies),
            'latency_p95_s': _p95(done_latencies),
            'latency_n': len(done_latencies),
            'runs': len(run_rows),
        }
        categories.append(category)
    return categories


def _build_confusion(routing) -> dict:
    """路由混淆矩阵：行 = 金标工具路径，列 = 实际工具路径（旧报告按模式兜底）。"""
    confusion = (routing or {}).get('confusion') or {}
    path_keys = set(common.ROUTE_PATHS)
    use_paths = any(key in path_keys for key in confusion)
    order = common.ROUTE_PATHS if use_paths else tuple(common.MODES)
    labels = common.PATH_ZH if use_paths else MODE_ZH
    expected = [key for key in order if key in confusion]
    actual = list(order)
    for row in confusion.values():
        if not isinstance(row, dict):
            continue
        for key in row:
            if key not in actual:
                actual.append(key)
    rows = []
    for key in expected:
        row = confusion.get(key) or {}
        total = sum(value for value in row.values() if isinstance(value, (int, float)))
        cells = []
        for col in actual:
            count = row.get(col) or 0
            share = (count / total) if total else 0.0
            level = 0 if not count else min(5, max(1, math.ceil(share * 5)))
            cells.append({'mode': col, 'label': labels.get(col, col), 'count': count,
                          'share_pct': round(share * 100, 1), 'level': level})
        rows.append({'mode': key, 'label': labels.get(key, key), 'total': total, 'cells': cells})
    return {
        'rows': rows,
        'columns': [{'mode': col, 'label': labels.get(col, col)} for col in actual],
        'correct': (routing or {}).get('correct'),
        'total': (routing or {}).get('total'),
        'accuracy_pct': (routing or {}).get('accuracy_pct'),
        'by_path': (routing or {}).get('by_path') or {},
        'by_mode': (routing or {}).get('legacy_by_mode') or (routing or {}).get('by_mode') or {},
    }


def _build_satisfaction(satisfaction) -> dict:
    satisfaction = satisfaction or {}
    distribution = satisfaction.get('distribution') or {}
    bars = [{'score': score, 'label': f'{score} 分', 'count': int(distribution.get(str(score)) or 0)}
            for score in (1, 2, 3, 4, 5)]
    return {
        'targets': satisfaction.get('targets'),
        'scored': satisfaction.get('scored'),
        'pending': satisfaction.get('pending'),
        'mean_score': satisfaction.get('mean_score'),
        'mean_score_scored_only': satisfaction.get('mean_score_scored_only'),
        'manual_corrections': satisfaction.get('manual_corrections'),
        'judge_model': satisfaction.get('judge_model'),
        'judge_prompt_version': satisfaction.get('judge_prompt_version'),
        'bars': bars,
        'max_count': max([bar['count'] for bar in bars], default=0),
    }


def _build_latency(report, turns) -> dict:
    latency = (report or {}).get('latency') or {}
    single = latency.get('single') or {}
    multi_per_turn = latency.get('multi_per_turn') or {}
    multi_group = latency.get('multi_group') or {}
    rounds = [{'case': turn['case'], 'turn': turn['turn'], 'repeat': turn['repeat'],
               'category': turn['category'], 'latency_s': turn['latency_s'],
               'complete': turn['complete'], 'status': turn['status'],
               'status_label': turn['status_label']}
              for turn in turns if turn['latency_s'] is not None]
    return {
        'single': single,
        'multi_per_turn': multi_per_turn,
        'multi_group': multi_group,
        'throttle_wait_total_s': latency.get('throttle_wait_total_s'),
        'missing_timing': latency.get('missing_timing'),
        'rounds': rounds,
        'max_s': max([row['latency_s'] for row in rounds], default=0.0),
    }


def _build_tokens(cost) -> dict:
    cost = cost or {}
    by_type = cost.get('by_type') or {}
    rows = [{'name': name, 'runs': value.get('runs'), 'metered_runs': value.get('metered_runs'),
             'mean_llm_tokens': value.get('mean_llm_tokens'),
             'observed_tokens_lower_bound': value.get('observed_tokens_lower_bound'),
             'mean_requests': value.get('mean_requests')}
            for name, value in by_type.items() if isinstance(value, dict)]
    return {
        'runs': cost.get('runs'),
        'metered_runs': cost.get('metered_runs'),
        'metering_coverage_pct': cost.get('metering_coverage_pct'),
        'mean_llm_tokens_per_run': cost.get('mean_llm_tokens_per_run'),
        'observed_llm_tokens_lower_bound': cost.get('observed_llm_tokens_lower_bound'),
        'mean_requests_per_run': cost.get('mean_requests_per_run'),
        'mean_requests_by_kind': cost.get('mean_requests_by_kind') or {},
        'usage_missing_runs': cost.get('usage_missing_runs'),
        'by_type': rows,
        'max_mean_tokens': max([row['mean_llm_tokens'] or 0 for row in rows], default=0),
    }


def _batch_summary(name) -> dict:
    """单个批次摘要（优先平台批次语义，其次命令行批次）。"""
    row = None
    try:
        row = store.query_one('SELECT * FROM batches WHERE name = ?', (name,))
    except Exception as exc:  # noqa: BLE001 - 数据库不可用时仍可查看命令行批次
        LOG.warning('读取平台批次失败（%s），按命令行批次处理：%s', name, exc)
    if row is not None:
        return _summarize_db(name, row)
    if (RUNS_ROOT / name).is_dir():
        return _summarize_run(name)
    raise NotFoundError(f'批次不存在：{name}')


def batch_report(name) -> dict:
    """批次看板结构化数据（只读 runs/<批次>/report.json 与 scores.jsonl）。

    返回字段：
      * summary     批次摘要（来源/状态/环境/进度/7 项指标）
      * meta        批次与报告元信息（模式、重复次数、评分时间、评测集版本、配置指纹等）
      * report      报告原文的指标小节（routing / sql / rag_recall / rag_satisfaction / cost / latency）
      * categories  分类型结果
      * confusion   路由混淆矩阵
      * satisfaction 满意度分布
      * latency     各轮时延分布（含逐轮点）
      * tokens      tokens 与模型请求成本
      * cases / turns  逐题明细（用例级 / 逐轮级）
      * failures / review / completeness / files
    """
    label = _safe_name(name)
    directory = RUNS_ROOT / label
    if not directory.is_dir():
        raise NotFoundError(f'批次不存在：{label}')
    report = _read_json(directory / REPORT_FILENAME)
    if report is None:
        raise NotFoundError(f'批次 {label} 还没有评分报告（report.json 不存在或不可读），暂时没有看板数据')
    summary = _batch_summary(label)
    scores = _read_jsonl(directory / SCORES_FILENAME)
    turns = _build_turns(scores, report)
    completeness = report.get('completeness') or {}
    review = report.get('review') or {}
    dataset = report.get('dataset') or {}
    system = report.get('system') or {}
    return {
        'summary': summary,
        'meta': {
            'name': label,
            'batch': report.get('batch') or label,
            'mode': report.get('mode') or summary.get('mode'),
            'mode_label': MODE_LABELS.get(report.get('mode') or summary.get('mode'),
                                          report.get('mode') or summary.get('mode') or '—'),
            'repeat': report.get('repeat'),
            'scored_at': report.get('scored_at'),
            'dataset_version': dataset.get('version') or summary.get('dataset_version'),
            'dataset_sha256': dataset.get('dataset_sha256'),
            'business_date': (dataset.get('freeze') or {}).get('business_date'),
            'fingerprint': system.get('fingerprint'),
            'transport': system.get('transport') or (summary.get('environment') or {}).get('transport'),
            'address': _transport_address(system.get('transport')) or (summary.get('environment') or {}).get('base_url'),
            'judge_model': (report.get('rag_satisfaction') or {}).get('judge_model'),
            'source': summary.get('source'),
            'source_label': summary.get('source_label'),
        },
        'report': {
            'routing': report.get('routing') or {},
            'sql': report.get('sql') or {},
            'rag_recall': report.get('rag_recall') or {},
            'rag_satisfaction': report.get('rag_satisfaction') or {},
            'cost': report.get('cost') or {},
            'latency': report.get('latency') or {},
        },
        'completeness': completeness,
        'categories': _build_categories(turns, scores),
        'confusion': _build_confusion(report.get('routing')),
        'satisfaction': _build_satisfaction(report.get('rag_satisfaction')),
        'latency': _build_latency(report, turns),
        'tokens': _build_tokens(report.get('cost')),
        'cases': _build_cases(turns),
        'turns': turns,
        'failures': [failure for failure in report.get('failures') or [] if isinstance(failure, dict)],
        'review': {'random': review.get('random'), 'targeted': review.get('targeted'),
                   'seed': review.get('seed'),
                   'progress': _review_progress(label)},
        'files': _files(label),
        'scores_recorded': len(scores),
    }


def case_exists(name, case_id) -> bool:
    """用例是否在该批次的评分明细中出现（用例详情页的 404 判断用）。"""
    try:
        label = _safe_name(name)
    except NotFoundError:
        return False
    text = str(case_id or '').strip()
    if not text or '/' in text:
        return False
    for row in _read_jsonl(RUNS_ROOT / label / SCORES_FILENAME):
        if row.get('kind') == 'route' and str(row.get('case_id')) == text:
            return True
    return False


__all__ = ['NotFoundError', 'ResultError', 'batch_report', 'case_exists',
           'collect_batches', 'results_payload', 'version_groups']

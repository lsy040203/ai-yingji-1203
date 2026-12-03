"""批次对比数据服务。

职责：
  * 批次选择：解析 ``?batches=a,b,c``（2–6 个，逗号分隔，去重前校验），来源为
    results.collect_batches() 合并后的平台批次 + 命令行批次；未知批次给出明确错误；
  * 并排指标：路由准确率、SQL 准确率、RAG 证据召回 Recall@5、RAG 答案满意度、
    平均业务 LLM tokens、平均模型请求数、时延（单轮 / 多轮每轮 / 多轮整组），
    数值直接取各批次 ``report.json``，分母口径与该文件一致；
  * 分类型结果：SQL 分类型（SQL单轮 / 多轮对话 / 组合单轮）与路由分路径
    （simple_sql / simple_rag / complex / clarify / unsupported）；
  * 可比性检查：dataset_version、dataset_sha256、mode、selected_cases 集合、repeat、
    business_date、partial_report，另外补充实际评测口径（轮次 / SQL 目标 / RAG 目标）；
    任一不同 → comparable=false 并逐项给出差异；
  * 各环境最新正式批次：平台批次按 environment 快照（id / name / base_url）分组，
    命令行批次按 transport 地址近似分组，取每组最近一次 mode=formal 且已评分的批次；
    没有正式批次的环境标注「暂无正式批次」。

只读约定：
  * 只读 evals/runs/<批次>/report.json、batch.json，不写任何文件与数据库；
  * 不修改评测结果、批次状态或评分缓存；页面渲染不在这里（ui.py 接收本模块的字典）。

可预期的业务错误 CompareValidationError（400）与 CompareNotFoundError（404）由 API 层映射。
"""
from __future__ import annotations

import json
import logging
import re

from evalkit import common

from . import results

LOG = logging.getLogger('evalweb.compare')

MIN_BATCHES = 2
MAX_BATCHES = 6

SOURCE_PLATFORM = results.SOURCE_PLATFORM
SOURCE_COMMAND = results.SOURCE_COMMAND
SOURCE_LABELS = results.SOURCE_LABELS
MODE_LABELS = results.MODE_LABELS
PATH_ZH = common.PATH_ZH

# 分类型表的固定顺序（与 report.json 的 sql.by_category 顺序一致）。
SQL_CATEGORY_ORDER = ('SQL单轮', '多轮对话', '组合单轮')
PATH_ORDER = tuple(common.ROUTE_PATHS)

# 时延的九项字段（report.json -> latency -> single / multi_per_turn / multi_group）。
LATENCY_PARTS = (
    ('single_mean_s', '单轮均值', 'single', 'mean_s'),
    ('single_p50_s', '单轮 P50', 'single', 'p50_s'),
    ('single_p95_s', '单轮 P95', 'single', 'p95_s'),
    ('multi_mean_s', '多轮每轮均值', 'multi_per_turn', 'mean_s'),
    ('multi_p50_s', '多轮每轮 P50', 'multi_per_turn', 'p50_s'),
    ('multi_p95_s', '多轮每轮 P95', 'multi_per_turn', 'p95_s'),
    ('multi_group_mean_s', '多轮整组均值', 'multi_group', 'mean_s'),
    ('multi_group_p50_s', '多轮整组 P50', 'multi_group', 'p50_s'),
    ('multi_group_p95_s', '多轮整组 P95', 'multi_group', 'p95_s'),
)

_SEPARATOR_RE = re.compile(r'[,，]')


class CompareError(RuntimeError):
    """对比服务可预期的业务错误：API 层据此映射 400 / 404。"""

    status = 400
    code = 'validation_error'

    def __init__(self, message):
        super().__init__(message)


class CompareValidationError(CompareError):
    """参数缺失、格式错误或超出 2–6 个范围（HTTP 400）。"""

    status = 400
    code = 'validation_error'


class CompareNotFoundError(CompareError):
    """批次不存在（HTTP 404）。"""

    status = 404
    code = 'not_found'


# ------------------------------------------------------------------ 基础读取 / 格式化
def _read_json(path):
    """读取 JSON 文件；不存在或损坏时返回 None（对比页对坏文件容错）。"""
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return None
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        LOG.warning('对比读取结果文件不是合法 JSON：%s', path)
        return None
    return data if isinstance(data, dict) else None


def _number(value, digits=2):
    """数值格式化（None / 布尔 → —）；返回纯文本，由页面转义。"""
    if isinstance(value, bool) or value is None:
        return '—'
    if isinstance(value, int):
        return str(value)
    try:
        return f'{float(value):.{digits}f}'
    except (TypeError, ValueError):
        return '—'


def _int_text(value):
    if isinstance(value, bool) or value is None:
        return '—'
    try:
        return f'{int(round(float(value))):,}'
    except (TypeError, ValueError):
        return '—'


def _pct_text(value):
    """百分比：保留最多 2 位小数并去掉多余的 0（92.31%、100%）。"""
    if isinstance(value, bool) or value is None:
        return '—'
    try:
        text = f'{float(value):.2f}'.rstrip('0').rstrip('.')
    except (TypeError, ValueError):
        return '—'
    return f'{text}%'


def _ratio_display(correct, total, accuracy_pct):
    """准确率展示：``12 / 13 · 92.31%``；没有分母时返回 —。"""
    if isinstance(total, bool) or total is None:
        return '—'
    try:
        total = int(total)
        correct = int(correct or 0)
    except (TypeError, ValueError):
        return '—'
    if total <= 0:
        return f'{correct} / 0 · —'
    if accuracy_pct is None:
        accuracy_pct = 100.0 * correct / total
    return f'{correct} / {total} · {_pct_text(accuracy_pct)}'


def _seconds(value):
    if isinstance(value, bool) or value is None:
        return '—'
    try:
        return f'{float(value):.2f}s'
    except (TypeError, ValueError):
        return '—'


def _short_sha(value, length=12):
    text = str(value or '').strip()
    if not text:
        return '—'
    return f'{text[:length]}…' if len(text) > length else text


def _preview(items, limit=3):
    names = [str(item) for item in (items or [])]
    if not names:
        return '—'
    text = '、'.join(names[:limit])
    return f'{text} 等 {len(names)} 项' if len(names) > limit else text


def _all_same(values):
    """逐项比较（列表按集合语义、字典按键比较）；None 视为同一个值。"""
    def normalize(value):
        if isinstance(value, list):
            return ('__list__', tuple(sorted(str(item) for item in value)))
        if isinstance(value, dict):
            return ('__dict__', tuple(sorted((str(key), normalize(val)) for key, val in value.items())))
        return value

    if not values:
        return True
    first = normalize(values[0])
    return all(normalize(value) == first for value in values[1:])


# ------------------------------------------------------------------ 批次选择
def split_names(raw):
    """``a,b,c`` → 批次名列表（保留输入顺序；格式错误抛 400）。"""
    text = '' if raw is None else str(raw).strip()
    if not text:
        raise CompareValidationError(
            '缺少 batches 参数：格式为 ?batches=批次1,批次2（2–6 个已评分批次）')
    names = []
    for token in _SEPARATOR_RE.split(text):
        name = token.strip()
        if not name:
            raise CompareValidationError(
                '批次列表格式错误：存在空项（格式为 ?batches=批次1,批次2）')
        try:
            common.check_batch_name(name)
        except common.ConfigError as exc:
            raise CompareValidationError(f'批次名不合法：{name!r}（{exc}）') from None
        if name in names:
            raise CompareValidationError(f'批次重复：{name}')
        names.append(name)
    return names


def parse_selection(raw):
    """解析并校验对比批次（2–6 个）；返回保留顺序的批次名列表。"""
    names = split_names(raw)
    if len(names) < MIN_BATCHES:
        raise CompareValidationError(
            f'至少需要 {MIN_BATCHES} 个批次进行对比（当前 {len(names)} 个）')
    if len(names) > MAX_BATCHES:
        raise CompareValidationError(
            f'最多支持 {MAX_BATCHES} 个批次同时对比（当前 {len(names)} 个）')
    return names


def _lenient_names(raw):
    """页面回显用：尽力拆分批次名（不抛异常），用于参数错误时仍展示当前选择。"""
    text = '' if raw is None else str(raw).strip()
    if not text:
        return []
    names = []
    for token in _SEPARATOR_RE.split(text):
        name = token.strip()
        if name and name not in names:
            names.append(name)
    return names


# ------------------------------------------------------------------ 批次上下文
def _context(summary):
    """单个对比批次：摘要 + report.json / batch.json 中可比性检查所需字段。"""
    name = str(summary.get('name') or '')
    directory = results.RUNS_ROOT / name
    report = _read_json(directory / results.REPORT_FILENAME)
    batch_doc = _read_json(directory / results.BATCH_DOC_FILENAME) or {}
    dataset = (report or {}).get('dataset') or {}
    freeze = dataset.get('freeze') or {}
    frozen = batch_doc.get('frozen_manifest') or {}
    frozen_freeze = frozen.get('freeze') or {}
    completeness = (report or {}).get('completeness') or {}

    selected = batch_doc.get('selected_cases')
    selected_cases = [str(case) for case in selected] if isinstance(selected, list) else None

    mode = (report or {}).get('mode') or batch_doc.get('mode') or summary.get('mode')
    repeat = (report or {}).get('repeat') or batch_doc.get('repeat') or summary.get('repeat') or 1
    try:
        repeat = int(repeat)
    except (TypeError, ValueError):
        repeat = 1
    expected_turns = completeness.get('expected_turns')
    recorded_turns = completeness.get('recorded_turns')
    sql_targets = ((report or {}).get('sql') or {}).get('total')
    rag_targets = ((report or {}).get('rag_recall') or {}).get('targets')

    return {
        'name': name,
        'summary': summary,
        'report': report,
        'batch_doc': batch_doc,
        'dataset_version': (dataset.get('version') or frozen.get('version')
                            or summary.get('dataset_version')),
        'dataset_sha256': (dataset.get('dataset_sha256') or frozen.get('dataset_sha256')
                           or summary.get('dataset_sha256')),
        'business_date': (freeze.get('business_date') or frozen_freeze.get('business_date')
                          or summary.get('business_date')),
        'mode': mode,
        'repeat': repeat,
        'selected_cases': selected_cases,
        'partial_report': (bool(completeness.get('partial_report'))
                           if report is not None else None),
        'expected_turns': expected_turns,
        'recorded_turns': recorded_turns,
        'sql_targets': sql_targets,
        'rag_targets': rag_targets,
    }


def _items_index():
    """results.collect_batches() 的批次摘要索引（保持合并后的时间倒序）。"""
    items = results.collect_batches()
    return items, {str(item.get('name')): item for item in items}


def _contexts_for(names):
    items, index = _items_index()
    missing = [name for name in names if name not in index]
    if missing:
        available = '、'.join(item.get('name') or '' for item in items) or '无'
        raise CompareNotFoundError(
            f"批次不存在：{'、'.join(missing)}（可用批次：{available}）")
    return items, [_context(index[name]) for name in names]


# ------------------------------------------------------------------ 并排指标
def _accuracy_value(context, section):
    data = (context['report'] or {}).get(section) or {}
    correct, total = data.get('correct'), data.get('total')
    return {
        'batch': context['name'],
        'value': data.get('accuracy_pct'),
        'correct': correct,
        'total': total,
        'display': _ratio_display(correct, total, data.get('accuracy_pct')),
        'missing': context['report'] is None or (correct is None and total is None),
    }


def _metrics(contexts):
    """7 项指标（每项一行 × 批次列）；数值直接来自 report.json。"""
    routing, sql, recall, satisfaction, tokens, requests, latency = [], [], [], [], [], [], []
    for context in contexts:
        report = context['report'] or {}
        routing.append(_accuracy_value(context, 'routing'))
        sql.append(_accuracy_value(context, 'sql'))

        recall_data = report.get('rag_recall') or {}
        recall_value = recall_data.get('mean_recall_at_5')
        recall.append({
            'batch': context['name'],
            'value': recall_value,
            'targets': recall_data.get('targets'),
            'display': _number(recall_value, 3),
            'note': (f"目标 {recall_data.get('targets') if recall_data.get('targets') is not None else '—'}"
                     f" · 全命中 {recall_data.get('full_hit_targets') if recall_data.get('full_hit_targets') is not None else '—'}"),
            'missing': context['report'] is None,
        })

        satisfaction_data = report.get('rag_satisfaction') or {}
        score = satisfaction_data.get('mean_score')
        scored = satisfaction_data.get('scored')
        pending = satisfaction_data.get('pending')
        satisfaction.append({
            'batch': context['name'],
            'value': score,
            'scored': scored,
            'pending': pending,
            'display': _number(score, 2),
            'note': (f"已评 {scored if scored is not None else '—'}"
                     f" / 待评 {pending if pending is not None else '—'}"),
            'missing': context['report'] is None,
        })

        cost = report.get('cost') or {}
        mean_tokens = cost.get('mean_llm_tokens_per_run')
        tokens.append({
            'batch': context['name'],
            'value': mean_tokens,
            'display': _int_text(mean_tokens),
            'note': (f"运行 {cost.get('runs') if cost.get('runs') is not None else '—'}"
                     f" · 计量覆盖 {_number(cost.get('metering_coverage_pct'), 1)}%"),
            'missing': context['report'] is None,
        })
        mean_requests = cost.get('mean_requests_per_run')
        requests.append({
            'batch': context['name'],
            'value': mean_requests,
            'display': _number(mean_requests, 2),
            'missing': context['report'] is None,
        })

        latency_data = report.get('latency') or {}
        parts = []
        for key, label, group, field in LATENCY_PARTS:
            value = (latency_data.get(group) or {}).get(field)
            parts.append({'key': key, 'label': label, 'value': value, 'display': _seconds(value)})
        single = latency_data.get('single') or {}
        multi = latency_data.get('multi_per_turn') or {}
        group = latency_data.get('multi_group') or {}
        latency.append({
            'batch': context['name'],
            'value': single.get('mean_s'),
            'parts': parts,
            'lines': [
                f"单轮 {_seconds(single.get('mean_s'))} / {_seconds(single.get('p50_s'))} / {_seconds(single.get('p95_s'))}",
                f"多轮每轮 {_seconds(multi.get('mean_s'))} / {_seconds(multi.get('p50_s'))} / {_seconds(multi.get('p95_s'))}",
                f"多轮整组 {_seconds(group.get('mean_s'))} / {_seconds(group.get('p50_s'))} / {_seconds(group.get('p95_s'))}",
            ],
            'display': (f"单轮 {_seconds(single.get('mean_s'))} / {_seconds(single.get('p50_s'))} / {_seconds(single.get('p95_s'))}；"
                        f"多轮每轮 {_seconds(multi.get('mean_s'))} / {_seconds(multi.get('p50_s'))} / {_seconds(multi.get('p95_s'))}；"
                        f"多轮整组 {_seconds(group.get('mean_s'))} / {_seconds(group.get('p50_s'))} / {_seconds(group.get('p95_s'))}"),
            'note': (f"单轮 n={single.get('n') if single.get('n') is not None else '—'} · "
                     f"多轮 {multi.get('n') if multi.get('n') is not None else '—'} 轮 · "
                     f"整组 {group.get('n') if group.get('n') is not None else '—'} 组"),
            'missing': context['report'] is None,
        })

    return [
        {'key': 'routing', 'label': '路由准确率（工具路径）', 'unit': '%', 'digits': 2,
         'note': '按实际执行的工具调用推断路径，与金标路径比较；分母为总轮次', 'values': routing},
        {'key': 'sql', 'label': 'SQL 准确率', 'unit': '%', 'digits': 2,
         'note': 'SQL 目标正确数 / 目标总数；分母与 report.json 一致', 'values': sql},
        {'key': 'rag_recall', 'label': 'RAG 证据召回 Recall@5', 'unit': '', 'digits': 3,
         'note': '目标平均 Recall@5（0–1）', 'values': recall},
        {'key': 'rag_satisfaction', 'label': 'RAG 答案满意度', 'unit': '分', 'digits': 2,
         'note': '1–5 分均值；同时给出已评 / 待评目标数', 'values': satisfaction},
        {'key': 'cost_tokens', 'label': '平均业务 LLM tokens', 'unit': 'tokens', 'digits': 0,
         'note': '每次运行的平均计量 tokens', 'values': tokens},
        {'key': 'cost_requests', 'label': '平均模型请求数', 'unit': '次', 'digits': 2,
         'note': '每次运行的平均模型请求次数', 'values': requests},
        {'key': 'latency', 'label': '时延', 'unit': 's', 'digits': 2,
         'note': '均值 / P50 / P95；单轮、多轮每轮与多轮整组分别统计', 'values': latency},
    ]


# ------------------------------------------------------------------ 分类型结果
def _category_value(context, stats):
    stats = stats or {}
    correct = stats.get('correct')
    total = stats.get('total')
    accuracy = stats.get('accuracy_pct')
    if accuracy is None and isinstance(total, (int, float)) and not isinstance(total, bool) and total:
        try:
            accuracy = round(100.0 * float(correct or 0) / float(total), 2)
        except (TypeError, ValueError):
            accuracy = None
    return {
        'batch': context['name'],
        'value': accuracy,
        'correct': correct,
        'total': total,
        'display': _ratio_display(correct, total, accuracy),
        'missing': not stats,
    }


def _sql_categories(contexts):
    names = []
    for context in contexts:
        by_category = ((context['report'] or {}).get('sql') or {}).get('by_category') or {}
        for name in by_category:
            if name not in names:
                names.append(name)
    ordered = [name for name in SQL_CATEGORY_ORDER if name in names]
    ordered.extend(name for name in names if name not in SQL_CATEGORY_ORDER)
    rows = []
    for name in ordered:
        values = []
        for context in contexts:
            stats = (((context['report'] or {}).get('sql') or {}).get('by_category') or {}).get(name)
            values.append(_category_value(context, stats))
        rows.append({'key': name, 'label': name, 'values': values})
    return {'key': 'sql', 'label': 'SQL 分类型准确率', 'rows': rows}


def _routing_categories(contexts):
    rows = []
    for path in PATH_ORDER:
        values = []
        for context in contexts:
            stats = (((context['report'] or {}).get('routing') or {}).get('by_path') or {}).get(path)
            values.append(_category_value(context, stats))
        rows.append({
            'key': path,
            'label': PATH_ZH.get(path, path),
            'mode': path,
            'mode_label': PATH_ZH.get(path, path),
            'values': values,
        })
    return {'key': 'routing', 'label': '路由分路径准确率', 'rows': rows}


# ------------------------------------------------------------------ 可比性检查
def _selected_display(context):
    cases = context['selected_cases']
    if cases is None:
        return '未记录'
    return f'{len(cases)} 项（{_preview(cases)}）'


def _scope_display(context):
    if context['report'] is None:
        return '未评分'
    turns = context['expected_turns']
    if turns is None:
        turns = context['recorded_turns']
    return (f"轮次 {turns if turns is not None else '—'} · "
            f"SQL {context['sql_targets'] if context['sql_targets'] is not None else '—'} · "
            f"RAG {context['rag_targets'] if context['rag_targets'] is not None else '—'}")


def _selected_explain(contexts):
    sets = [set(context['selected_cases'] or []) for context in contexts]
    common_cases = set.intersection(*sets) if sets else set()
    parts = [f'共同 {len(common_cases)} 项']
    for context, cases in zip(contexts, sets):
        only = cases - common_cases
        if only:
            parts.append(f"{context['name']} 独有 {len(only)} 项（{_preview(sorted(only))}）")
    return ('用例集合不一致：' + '；'.join(parts) +
            '。分母不同，同名指标不可直接比较。')


def _comparability(contexts):
    """逐项对比可比性字段；任一不同 → comparable=false。"""
    checks = []
    differences = []

    def add(field, label, severity, extract, display, explain):
        values = []
        for context in contexts:
            raw = extract(context)
            values.append({'batch': context['name'], 'value': raw,
                           'display': display(context, raw)})
        same = _all_same([item['value'] for item in values])
        checks.append({
            'field': field,
            'label': label,
            'ok': same,
            'severity': severity,
            'values': [{'batch': item['batch'], 'display': item['display']} for item in values],
        })
        if not same:
            text = explain(contexts) if callable(explain) else explain
            differences.append({
                'field': field,
                'label': label,
                'severity': severity,
                'values': values,
                'explain': text,
            })

    add('dataset_version', '评测集版本', 'critical',
        lambda context: context['dataset_version'],
        lambda context, value: value or '—',
        '评测集版本不同：题目、金标与冻结口径可能不同，指标不可直接比较。')
    add('dataset_sha256', '评测集指纹', 'critical',
        lambda context: context['dataset_sha256'],
        lambda context, value: _short_sha(value),
        '评测集文件指纹不同：说明题目 / 金标集合已变化，指标不可直接比较。')
    add('mode', '批次类型', 'critical',
        lambda context: context['mode'],
        lambda context, value: MODE_LABELS.get(str(value or ''), value or '—'),
        '批次类型不同（正式 / 调试）：调试批次通常只覆盖部分用例，不能与正式批次直接比较。')
    add('selected_cases', '用例集合', 'critical',
        lambda context: context['selected_cases'],
        lambda context, value: _selected_display(context),
        _selected_explain)
    add('repeat', '重复次数', 'warning',
        lambda context: context['repeat'],
        lambda context, value: f'{value} 次' if value is not None else '—',
        '重复次数不同：均值与时延的抽样波动、分母都不同，指标不宜直接比较。')
    add('business_date', '业务基准日', 'critical',
        lambda context: context['business_date'],
        lambda context, value: value or '—',
        '业务基准日不同：SQL 结果对应的业务数据快照不同，SQL 准确率不可直接比较。')
    add('partial_report', '报告完整性', 'warning',
        lambda context: context['partial_report'],
        lambda context, value: ('未评分' if value is None else
                                ('是（部分报告）' if value else
                                 f"否（{context['recorded_turns'] if context['recorded_turns'] is not None else '—'}"
                                 f" / {context['expected_turns'] if context['expected_turns'] is not None else '—'} 轮）")),
        '报告完整性不同：部分报告缺少轮次或满意度待评分，指标不完整。')
    add('evaluated_scope', '实际评测口径（分母）', 'critical',
        lambda context: {
            'turns': context['expected_turns'],
            'sql_targets': context['sql_targets'],
            'rag_targets': context['rag_targets'],
        },
        lambda context, value: _scope_display(context),
        '实际评测分母不同（轮次 / SQL 目标 / RAG 目标），同名指标的分子与分母都不同，不可直接比较。')

    return {
        'comparable': not differences,
        'checks': checks,
        'differences': differences,
    }


def _warnings(contexts, comparability):
    warnings = []
    for context in contexts:
        if context['report'] is None:
            warnings.append(f"批次「{context['name']}」还没有评分报告，指标显示为 —，不参与比较结论。")
    for context in contexts:
        if context['partial_report']:
            warnings.append(
                f"批次「{context['name']}」是部分报告（记录 "
                f"{context['recorded_turns'] if context['recorded_turns'] is not None else '—'} / 应有 "
                f"{context['expected_turns'] if context['expected_turns'] is not None else '—'} 轮），指标可能不完整。")
    for context in contexts:
        if context['selected_cases'] is None:
            warnings.append(f"批次「{context['name']}」未记录用例集合，无法确认与其它批次口径一致。")
    if not comparability['comparable']:
        labels = '、'.join(item['label'] for item in comparability['differences'])
        warnings.append(f'检测到口径差异（{labels}），指标不可直接比较。')
    return warnings


# ------------------------------------------------------------------ 汇总
def _batch_view(context):
    view = dict(context['summary'])
    cases = context['selected_cases']
    view['case_count'] = len(cases) if cases is not None else None
    view['selected_cases_count'] = len(cases) if cases is not None else None
    view['expected_turns'] = context['expected_turns']
    view['recorded_turns'] = context['recorded_turns']
    view['scored'] = context['report'] is not None
    view['dataset_version'] = context['dataset_version']
    view['dataset_sha256'] = context['dataset_sha256']
    view['business_date'] = context['business_date']
    view['repeat'] = context['repeat']
    view['mode'] = context['mode']
    view['partial_report'] = bool(context['partial_report'])
    return view


def compare(names):
    """生成对比数据（names 为已校验的 2–6 个批次名）。"""
    _items, contexts = _contexts_for(names)
    comparability = _comparability(contexts)
    return {
        'generated_at': common.now_iso(),
        'selection': list(names),
        'batches': [_batch_view(context) for context in contexts],
        'metrics': _metrics(contexts),
        'categories': {
            'sql': _sql_categories(contexts),
            'routing': _routing_categories(contexts),
        },
        'comparability': comparability,
        'warnings': _warnings(contexts, comparability),
    }


def compare_payload(raw):
    """API 入口：解析 batches 参数并返回对比数据（参数错误 400、未知批次 404）。"""
    return compare(parse_selection(raw))


# ------------------------------------------------------------------ 各环境最新正式批次
def _latest_time(batch_item):
    return str(batch_item.get('scored_at') or batch_item.get('sort_time') or '')


def _environment_entry_keys(batch_item):
    """批次所属的对比环境：平台按 environment 快照，命令行按 transport 地址近似。"""
    environment = batch_item.get('environment') or {}
    base_url = str(environment.get('base_url') or '').strip()
    source = batch_item.get('source')
    if source == SOURCE_PLATFORM:
        identity = environment.get('id') or base_url or environment.get('name') or 'unknown'
        return (f'platform:{identity}',
                environment.get('name') or base_url or '平台环境',
                base_url,
                SOURCE_PLATFORM)
    return (f'command:{base_url or "unknown"}',
            base_url or '命令行（未标注环境）',
            base_url,
            SOURCE_COMMAND)


def latest_formal_payload(items=None):
    """各环境最近一次 mode=formal 且已评分的批次；没有正式批次的环境明确标注。"""
    if items is None:
        items, index = _items_index()
    else:
        index = {str(item.get('name')): item for item in items}
    environments = {}
    for item in items:
        key, name, base_url, source = _environment_entry_keys(item)
        entry = environments.setdefault(key, {
            'key': key,
            'name': name,
            'base_url': base_url,
            'source': source,
            'source_label': SOURCE_LABELS.get(source, source or '—'),
            'batch': None,
            'latest_formal_at': None,
            'batch_count': 0,
            'formal_count': 0,
            'latest_batch_at': None,
            'note': '',
        })
        entry['batch_count'] += 1
        latest = _latest_time(item)
        if latest and (not entry['latest_batch_at'] or latest > entry['latest_batch_at']):
            entry['latest_batch_at'] = latest
        if item.get('mode') != 'formal' or not item.get('report_available'):
            continue
        entry['formal_count'] += 1
        if not entry['latest_formal_at'] or latest > str(entry['latest_formal_at']):
            entry['batch'] = item.get('name')
            entry['latest_formal_at'] = latest or None

    ordered = sorted(
        environments.values(),
        key=lambda entry: ({SOURCE_PLATFORM: 0, SOURCE_COMMAND: 1}.get(entry['source'], 9),
                           entry.get('base_url') or '', entry.get('key') or ''))
    for entry in ordered:
        if not entry['batch']:
            entry['note'] = '暂无正式批次'
        elif entry['formal_count'] > 1:
            entry['note'] = f"共 {entry['formal_count']} 次正式批次，取最近一次"
        else:
            entry['note'] = '该环境最近一次正式批次'

    batches = []
    seen = set()
    for entry in ordered:
        name = entry.get('batch')
        if not name or name in seen or name not in index:
            continue
        seen.add(name)
        summary = dict(index[name])
        batch_doc = _read_json(results.RUNS_ROOT / name / results.BATCH_DOC_FILENAME) or {}
        selected = batch_doc.get('selected_cases')
        summary['case_count'] = len(selected) if isinstance(selected, list) else None
        batches.append(summary)
    return {
        'generated_at': common.now_iso(),
        'environments': ordered,
        'batches': batches,
        'count': len(batches),
    }


# ------------------------------------------------------------------ 页面数据
def _candidates(items):
    """页面选择器：已评分批次（report.json 可读）。"""
    rows = []
    for item in items:
        if not item.get('report_available'):
            continue
        environment = item.get('environment') or {}
        rows.append({
            'name': item.get('name'),
            'source': item.get('source'),
            'source_label': item.get('source_label'),
            'mode': item.get('mode'),
            'mode_label': item.get('mode_label'),
            'dataset_version': item.get('dataset_version'),
            'business_date': item.get('business_date'),
            'scored_at': item.get('scored_at'),
            'partial_report': bool(item.get('partial_report')),
            'environment': {'name': environment.get('name') or '',
                            'base_url': environment.get('base_url') or ''},
        })
    return rows


def page_payload(raw):
    """GET /compare 页面数据：选择器候选、当前选择回显、对比结果与环境列表。

    参数不足 / 格式错误不抛 400，而是返回 notice 供页面提示；未知批次仍抛 404。
    """
    items, _index = _items_index()
    selection = []
    notice = None
    comparison = None
    if raw is not None and str(raw).strip():
        try:
            selection = split_names(raw)
            if len(selection) < MIN_BATCHES:
                notice = {'kind': 'error',
                          'text': f'至少需要 {MIN_BATCHES} 个批次进行对比（当前 {len(selection)} 个）。'}
            elif len(selection) > MAX_BATCHES:
                notice = {'kind': 'error',
                          'text': f'最多支持 {MAX_BATCHES} 个批次同时对比（当前 {len(selection)} 个）。'}
            else:
                comparison = compare(selection)
        except CompareValidationError as exc:
            selection = _lenient_names(raw)
            notice = {'kind': 'error', 'text': str(exc)}
    return {
        'generated_at': common.now_iso(),
        'selection': selection,
        'notice': notice,
        'comparison': comparison,
        'candidates': _candidates(items),
        'latest_formal': latest_formal_payload(items),
        'min_batches': MIN_BATCHES,
        'max_batches': MAX_BATCHES,
    }


__all__ = ['CompareError', 'CompareNotFoundError', 'CompareValidationError',
           'MAX_BATCHES', 'MIN_BATCHES', 'compare', 'compare_payload',
           'latest_formal_payload', 'page_payload', 'parse_selection', 'split_names']

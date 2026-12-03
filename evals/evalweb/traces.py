"""运行轨迹数据服务层。

职责（全部只读）：
  * 从 evals/runs/<批次>/runs.jsonl **流式过滤**目标用例与重复次数，读取每轮
    response.trace（事件数组），按事件类型把实际字段拆成「输入」与「输出」；
  * 每个步骤给出：步骤位置 step、原始事件序号 seq、中文节点 node_zh、事件名 event、
    阶段 phase、相对时间 t_ms、耗时 latency_ms、输入 / 输出字段条目、单行摘要
    （≤120 字）、白名单原始字段 JSON（raw / raw_json）、是否出错与错误信息；
  * 缺失时给出明确标注：该步未记录输入 / 该步未记录输出 / 该轮无运行轨迹记录；
  * 统计：每轮事件数、出错步数、轨迹跨度（最后事件 t_ms）、节点分组计数；
  * 安全：只为每个事件类型取白名单字段，并二次过滤 caller / key / authorization /
    bearer / password / secret / token 等敏感字段名，任何 Key 与口令都不会离开本模块。

边界：
  * 不修改 evals/runs/ 下任何真实批次文件，不写平台数据库；
  * 不引入第三方依赖，不做账号权限；
  * 返回字典只含可 JSON 序列化的数据，页面渲染与全部转义在 ui.py 完成。
"""
from __future__ import annotations

import json
import logging
import re

from . import cases as case_store

LOG = logging.getLogger('evalweb.traces')

DISPLAY_LIMIT = 200          # 结构化字段列表里单字段的展示长度
SUMMARY_VALUE_LIMIT = 48     # 单行摘要里单字段的展示长度
SUMMARY_LIMIT = 120          # 每步摘要单行上限（≤120 字）
FULL_LIMIT = 4000            # 单字段「展开全文」上限（防止极端字段撑爆页面）
RAW_LEAF_LIMIT = 1000        # raw JSON 里单个字符串值的上限
MISSING_INPUT = '该步未记录输入'
MISSING_OUTPUT = '该步未记录输出'
NO_TRACE = '该轮无运行轨迹记录'

# 已知敏感字段：即使白名单误配也不会输出（Key / 口令 / 认证头 / 调用方身份）。
_SENSITIVE_KEYS = frozenset({
    'caller', 'key', 'api_key', 'apikey', 'key_id', 'key_secret', 'secret', 'password',
    'passwd', 'authorization', 'auth', 'bearer', 'token', 'access_token', 'refresh_token',
    'auth_token', 'cookie', 'set-cookie', 'credential', 'credentials', 'session_token',
})
_SENSITIVE_MARKERS = ('api_key', 'apikey', 'key_secret', 'secret', 'password', 'passwd',
                      'authorization', 'bearer', 'access_token', 'refresh_token', 'auth_token',
                      'credential', 'cookie')

# 字段中文名（页面与 API 共用；缺省回退字段名本身）。
FIELD_LABELS = {
    'question': '问题',
    'task_question': '任务问题',
    'original_question': '原问题',
    'previous_question': '上轮问题',
    'previous_intent': '上轮意图',
    'rewritten_question': '改写后问题',
    'clarification_question': '澄清问题',
    'intent': '意图',
    'sub_intents': '子意图',
    'confidence': '置信度',
    'needs_decomposition': '需要拆解',
    'reason_codes': '原因码',
    'decision_source': '决策来源',
    'skill_version': '技能版本',
    'mode': '模式',
    'capability': '能力',
    'task_id': '任务编号',
    'inputs': '任务输入',
    'bound_from': '参数来源',
    'loop': '循环轮次',
    'retry': '重试次数',
    'route': '模型环节',
    'model': '模型',
    'requested_model': '请求模型',
    'actual_model': '实际模型',
    'backend': '后端',
    'budget_s': '剩余预算（秒）',
    'budget': '运行预算',
    'entry_reason': '入口原因',
    'execution_mode': '执行模式',
    'task_count': '任务数',
    'payload': '规划结果',
    'bypassed': '跳过规划',
    'decision': '决策',
    'reason': '原因',
    'overridden': '覆盖项',
    'status': '状态',
    'task_status': '任务状态',
    'error': '错误',
    'latency_ms': '耗时（ms）',
    'usage': 'tokens 用量',
    'fallback_used': '使用备用模型',
    'adopted': '采用',
    'validation_kind': '校验类型',
    'validation_passed': '校验通过',
    'semantic_adopted': '语义校验采用',
    'skill': '技能',
    'label': '时间标签',
    'model_range': '模型时间范围',
    'rule_range': '规则校正后范围',
    'metric': '指标',
    'slot': '槽位',
    'terms': '同义词',
    'value': '值',
    'note': '说明',
    'row_count': '结果行数',
    'truncated': '结果被截断',
    'executor': '执行器',
    'tool_name': '工具',
    'transport': '传输方式',
    'timeout_ms': '超时（ms）',
    'retrieval_mode': '检索模式',
    'evidence_count': '证据数',
    'generate_backend': '生成后端',
    'fallback_reason': '降级原因',
    'rerank_status': '重排状态',
    'rerank_model': '重排模型',
    'candidates': '候选数',
    'returned': '返回数',
    'provided_ids': '提供的引用编号',
    'actual_ids': '实际引用编号',
    'illegal_ids': '非法引用编号',
    'missing_citations': '缺失引用',
    'loop_count': '循环次数',
    'compose_backend': '整合后端',
    'elapsed_ms': '总耗时（ms）',
    'incomplete': '采集不完整',
    'dropped_events': '丢弃事件数',
    'pending_events': '待写入事件数',
    'is_follow_up': '是否追问',
    'metric_name': '指标名',
    'retry_count': '重试次数',
    'style': '风格',
    'summary': '结果摘要',
}

# 事件类型 → (输入字段, 输出字段)。只列真实存在且适合展示的字段：
#   * 任务问题 / 槽位参数 / 子问题 / 上下文等归入「输入」；
#   * 决策与理由 / 执行结果摘要 / 模型与 tokens / 错误与状态归入「输出」。
#   事件里的 run_id / trace_id / attempt_id / node_span_id 等内部编号与 references、
#   caller 等字段一律不取（既减小页面体积，也保证不泄露 Key 与调用方身份）。
EVENT_IO = {
    'agent.loop.started': (
        ['question', 'entry_reason', 'execution_mode', 'budget'], []),
    'llm.attempt.started': (
        ['route', 'model', 'requested_model', 'backend', 'retry', 'budget_s', 'task_id'], []),
    'llm.called': (
        ['route', 'model', 'requested_model', 'backend', 'retry', 'task_id'],
        ['status', 'actual_model', 'latency_ms', 'usage', 'fallback_used', 'adopted']),
    'llm.output.validated': (
        ['route', 'validation_kind'], ['validation_passed', 'semantic_adopted']),
    'skill.model.validated': (
        ['skill', 'route'], ['semantic_adopted', 'status']),
    'skill.slots.validated': (
        ['decision_source'], ['adopted']),
    'skill.time_range_corrected': (
        ['label', 'model_range'], ['rule_range']),
    'skill.term_filter': (
        ['metric', 'slot', 'terms'], ['value', 'note']),
    'frontdoor.completed': (
        [],
        ['mode', 'intent', 'sub_intents', 'confidence', 'is_follow_up', 'decision_source',
         'reason_codes', 'rewritten_question', 'clarification_question', 'latency_ms']),
    'intent.completed': (
        [],
        ['intent', 'sub_intents', 'confidence', 'needs_decomposition',
         'clarification_question', 'reason_codes', 'skill_version', 'decision_source',
         'latency_ms']),
    'intent.follow_up': (
        ['original_question', 'previous_question', 'previous_intent'],
        ['intent', 'rewritten_question', 'reason', 'decision_source']),
    'routing.completed': (
        [],
        ['task_count', 'payload', 'mode', 'bypassed', 'latency_ms']),
    'routing.follow_up': (
        ['original_question', 'previous_question', 'previous_intent', 'capability'],
        ['rewritten_question', 'reason', 'overridden']),
    'agent.decision': (
        ['task_id'], ['decision', 'reason']),
    'agent.action.selected': (
        ['task_question', 'capability', 'inputs', 'bound_from', 'loop', 'retry'],
        ['task_id']),
    'task.attempt.started': (
        ['capability', 'task_id'], []),
    'task.actual.finished': (
        ['capability', 'task_id'], []),
    'agent.observation.received': (
        ['capability', 'task_id'],
        ['status', 'task_status', 'latency_ms', 'retry_count', 'backend', 'error', 'summary']),
    'sql.execution.started': (
        ['metric_name', 'executor'], []),
    'sql.executed': (
        ['metric_name', 'executor'], ['row_count', 'truncated', 'latency_ms']),
    'sql.validation.failed': (
        [], ['status']),
    'rag.domain.called': (
        ['tool_name', 'transport', 'timeout_ms'], []),
    'rag.domain.completed': (
        ['tool_name'],
        ['status', 'latency_ms', 'retrieval_mode', 'evidence_count', 'generate_backend',
         'fallback_reason', 'rerank_status', 'rerank_model']),
    'rag.recall.completed': ([], []),
    'rag.candidates': ([], []),
    'rag.rerank.completed': ([], []),
    'rag.selection.completed': ([], []),
    'rag.evidence.selected': ([], []),
    'rag.rerank': (
        ['model', 'style', 'candidates'], ['status', 'returned', 'latency_ms']),
    'rag.citations.validated': (
        ['provided_ids'],
        ['actual_ids', 'illegal_ids', 'missing_citations', 'semantic_adopted']),
    'rag.answer.failed': (
        ['route'], ['reason']),
    'compose.template': ([], []),
    'compose.validation': (
        [], ['adopted', 'reason']),
    'compose.rejected': (
        [], ['reason']),
    'answer.completed': (
        [],
        ['status', 'loop_count', 'reason', 'compose_backend', 'fallback_reason',
         'evidence_count', 'elapsed_ms', 'execution_mode']),
    'trace.collection.error': (
        [], ['incomplete', 'dropped_events', 'pending_events', 'reason']),
}

# 只记录「事件发生时刻」、事件里确实没有业务字段的类型（页面额外解释一句）。
_RECORD_ONLY_EVENTS = frozenset({
    'rag.recall.completed', 'rag.candidates', 'rag.rerank.completed',
    'rag.selection.completed', 'rag.evidence.selected', 'compose.template',
})

_ERROR_STATUSES = frozenset({'failed', 'error', 'timeout', 'aborted', 'cancelled',
                             'refused', 'invalid', 'rejected'})
_TURN_RE = re.compile(r'[0-9]{1,6}')


# ------------------------------------------------------------------ 安全过滤
def _is_sensitive(key) -> bool:
    """字段名是否敏感：命中已知 Key / 口令 / 认证头 / 调用方身份字段。"""
    if not isinstance(key, str):
        return True
    name = key.strip().lower()
    if name in _SENSITIVE_KEYS:
        return True
    return any(marker in name for marker in _SENSITIVE_MARKERS)


def _json_safe(value):
    """转成可 JSON 序列化的副本（只读数据本身来自 JSON，异常值用 str 兜底）。"""
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return str(value)


def _raw_value(value, depth=0):
    """raw JSON 里的字段值：保留结构，超长字符串截断并留标记。"""
    if depth > 6:
        return str(value)[:RAW_LEAF_LIMIT]
    if isinstance(value, str):
        if len(value) > RAW_LEAF_LIMIT:
            return value[:RAW_LEAF_LIMIT] + '…（已截断）'
        return value
    if isinstance(value, dict):
        return {str(key): _raw_value(item, depth + 1) for key, item in value.items()
                if not _is_sensitive(key)}
    if isinstance(value, (list, tuple)):
        return [_raw_value(item, depth + 1) for item in value]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)


# ------------------------------------------------------------------ 基础格式化
def _num(value):
    """数字字段：int / float（非布尔）原样返回，其余返回 None。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _clip(text, limit):
    """截断文本：返回 (显示文本, 是否被截断)。limit 为允许的最大字符数。"""
    if not isinstance(text, str):
        text = '' if text is None else str(text)
    if len(text) <= limit:
        return text, False
    return text[:max(1, limit - 1)] + '…', True


def _value_text(value, *, limit=FULL_LIMIT):
    """字段值的展示文本：字符串原样，dict / list 用 JSON 表示；超长截断。"""
    if isinstance(value, str):
        text = value
    elif isinstance(value, (dict, list)):
        try:
            text = json.dumps(value, ensure_ascii=False, indent=1, default=str)
        except (TypeError, ValueError):
            text = str(value)
    elif isinstance(value, bool):
        text = '是' if value else '否'
    elif value is None:
        text = '—'
    else:
        text = str(value)
    return _clip(text, limit)


def _compact_text(value, *, limit=SUMMARY_VALUE_LIMIT):
    """单行摘要用：dict / list 压成一行 JSON，字符串去换行。"""
    if isinstance(value, str):
        text = ' '.join(value.split())
    elif isinstance(value, (dict, list)):
        try:
            text = json.dumps(value, ensure_ascii=False, separators=(',', ':'), default=str)
        except (TypeError, ValueError):
            text = str(value)
    elif isinstance(value, bool):
        text = '是' if value else '否'
    elif value is None:
        text = '—'
    else:
        text = str(value)
    return _clip(text, limit)[0]


def _field_item(key, value) -> dict:
    """单个输入 / 输出字段：中文名、摘要、展示文本、展开全文与原始值。"""
    full, full_truncated = _value_text(value)
    display, truncated = _clip(full, DISPLAY_LIMIT)
    return {
        'field': str(key),
        'label': FIELD_LABELS.get(key, str(key)),
        'summary': _compact_text(value),
        'display': display,
        'full': full,
        'truncated': bool(truncated or full_truncated),
        'full_truncated': bool(full_truncated),
        'value': _json_safe(value),
    }


def _field_items(event, keys) -> list:
    items = []
    for key in keys or []:
        if _is_sensitive(key) or key not in event:
            continue
        value = event.get(key)
        if value is None:
            continue
        items.append(_field_item(key, value))
    return items


def _summarize(items, missing_text, limit=SUMMARY_LIMIT) -> str:
    """单行摘要：字段中文名 + 短值，用「；」连接；无字段时返回缺失标注。

    按「完整字段」为边界截断（避免在字段中间切出半截并以省略号收尾），超出 limit 时用「…」结尾。
    """
    if not items:
        return missing_text
    parts = [f'{item["label"]} {item["summary"]}' for item in items
             if item.get('summary') not in ('', None)]
    result = ''
    for part in parts:
        candidate = part if not result else result + '；' + part
        if len(candidate) <= limit:
            result = candidate
            continue
        if not result:
            return _clip(part, limit)[0]
        remaining = limit - len(result) - 2
        if remaining >= 8:
            result = result + '；' + _clip(part, remaining)[0]
        else:
            result = _clip(result, limit)[0]
        return result
    return result or missing_text


# ------------------------------------------------------------------ 错误识别
def _error_text(event) -> str | None:
    """从事件字段推断错误信息（只读取事件本来的状态 / 错误 / 原因字段）。"""
    name = event.get('event')
    parts = []
    error = event.get('error')
    if error not in (None, '', [], {}):
        parts.append('错误：' + _clip(' '.join(str(error).split()), 200)[0])
    status = event.get('status')
    if isinstance(status, str) and status.strip().lower() in _ERROR_STATUSES:
        parts.append('状态：' + status.strip())
    reason = event.get('reason')
    if name == 'compose.rejected':
        parts.append('拒绝整合回答' + (('：' + str(reason)) if reason else ''))
    elif name == 'rag.answer.failed':
        parts.append('法规回答生成失败' + (('：' + str(reason)) if reason else ''))
    elif name == 'sql.validation.failed':
        parts.append('查询条件校验未通过')
    elif name == 'trace.collection.error':
        hint = '观测采集不完整'
        if event.get('pending_events'):
            hint += f"（待写入 {event.get('pending_events')} 个事件）"
        if reason:
            hint += '：' + str(reason)
        parts.append(hint)
    if event.get('validation_passed') is False:
        parts.append('结构化输出校验未通过')
    if name == 'compose.validation' and event.get('adopted') is False:
        parts.append('润色结果未被采用' + (('：' + str(reason)) if reason else ''))
    if name == 'rag.citations.validated':
        illegal = event.get('illegal_ids')
        if illegal not in (None, [], ()):
            parts.append('引用校验未通过：非法引用 ' + _compact_text(illegal, limit=80))
        if event.get('semantic_adopted') is False:
            parts.append('引用语义校验未采用')
    if not parts:
        return None
    return _clip('；'.join(dict.fromkeys(parts)), 300)[0]


# ------------------------------------------------------------------ 步骤组装
def _raw_fields(event, keys) -> dict:
    """白名单原始字段 JSON（保留原字段值；再次过滤敏感字段）。"""
    raw = {}
    for key in keys or []:
        if _is_sensitive(key) or key not in event or event.get(key) is None:
            continue
        raw[str(key)] = _raw_value(event.get(key))
    phase = event.get('phase')
    if isinstance(phase, str) and phase:
        raw['phase'] = phase
    return raw


def build_step(event, position) -> dict:
    """单个轨迹事件 → 步骤（输入 / 输出 / 摘要 / raw / 错误 / 时间与耗时）。"""
    event = event if isinstance(event, dict) else {}
    name = str(event.get('event') or event.get('name') or event.get('type') or 'unknown')
    node_zh = str(event.get('node_zh') or '').strip() or name
    input_keys, output_keys = EVENT_IO.get(name, ([], []))
    inputs = _field_items(event, input_keys)
    outputs = _field_items(event, output_keys)
    input_summary = _summarize(inputs, MISSING_INPUT)
    output_summary = _summarize(outputs, MISSING_OUTPUT)
    note = None
    if not inputs and not outputs and name in _RECORD_ONLY_EVENTS:
        note = '该步未记录输入/输出（该事件只记录发生时刻与内部编号，业务明细未写入 trace）'
    error = _error_text(event)
    seq = event.get('seq')
    t_ms = _num(event.get('t_ms'))
    latency_ms = _num(event.get('latency_ms'))
    raw = _raw_fields(event, list(input_keys) + list(output_keys))
    return {
        'step': position,
        'seq': seq if isinstance(seq, int) and not isinstance(seq, bool) else position,
        'event': name,
        'node_zh': node_zh,
        'phase': event.get('phase') if isinstance(event.get('phase'), str) else None,
        't_ms': t_ms,
        'latency_ms': latency_ms,
        'duration_ms': latency_ms,
        'is_error': bool(error),
        'error': error,
        'input': inputs,
        'output': outputs,
        'input_keys': [item['field'] for item in inputs],
        'output_keys': [item['field'] for item in outputs],
        'has_input': bool(inputs),
        'has_output': bool(outputs),
        'input_summary': input_summary,
        'output_summary': output_summary,
        'summary': _clip(f'输入：{input_summary}；输出：{output_summary}', SUMMARY_LIMIT)[0],
        'note': note,
        'raw': raw,
        'raw_json': json.dumps(raw, ensure_ascii=False, indent=1),
    }


def _node_counts(steps) -> dict:
    counts = {}
    for step in steps:
        node = step.get('node_zh') or step.get('event') or '未知节点'
        counts[node] = counts.get(node, 0) + 1
    return counts


def _turn_duration(steps):
    """轨迹跨度：最后一个事件（最大 t_ms）相对起点的毫秒数。"""
    values = [step.get('t_ms') for step in steps if _num(step.get('t_ms')) is not None]
    return max(values) if values else None


def build_turn(turn_no, run) -> dict:
    """一轮运行记录 → 轨迹（步骤数组 + 统计 + 元信息）。"""
    run = run if isinstance(run, dict) else {}
    response = run.get('response') if isinstance(run.get('response'), dict) else {}
    trace = response.get('trace') if isinstance(response.get('trace'), list) else []
    steps = [build_step(event, index + 1) for index, event in enumerate(trace)]
    return {
        'turn': turn_no,
        'has_run': bool(run),
        'has_trace': bool(steps),
        'trace_id': run.get('trace_id') or response.get('trace_id'),
        'question': run.get('question') or response.get('question') or '',
        'status': run.get('status') or response.get('status'),
        'latency_s': run.get('latency_s'),
        'event_count': len(steps),
        'error_count': sum(1 for step in steps if step.get('is_error')),
        'duration_ms': _turn_duration(steps),
        'node_counts': _node_counts(steps),
        'steps': steps,
    }


def empty_turn(turn_no) -> dict:
    """没有运行记录的轮次（页面用于「该轮无运行轨迹记录」提示）。"""
    return {
        'turn': turn_no, 'has_run': False, 'has_trace': False, 'trace_id': None,
        'question': '', 'status': None, 'latency_s': None, 'event_count': 0,
        'error_count': 0, 'duration_ms': None, 'node_counts': {}, 'steps': [],
    }


# ------------------------------------------------------------------ 参数与读取
def _parse_turn(value) -> int:
    """轮次参数：None / 空 → 1；非正整数 → CaseError（API 400）。"""
    if value is None:
        return 1
    text = str(value).strip()
    if not text:
        return 1
    if not _TURN_RE.fullmatch(text):
        raise case_store.CaseError('轮次必须是正整数：' + text[:20])
    turn = int(text)
    if turn < 1:
        raise case_store.CaseError('轮次必须大于等于 1：' + text[:20])
    return turn


def _load_case_turns(batch_name, case_id, repeat):
    """校验批次 / 用例 / 重复次数并读取该重复下各轮的运行记录（只读、流式）。"""
    case_id = case_store._check_case_id(case_id)
    repeat = case_store._parse_repeat(repeat)
    directory = case_store._batch_directory(batch_name)
    batch_name = directory.name
    runs_path = directory / case_store.RUNS_FILENAME
    if not runs_path.is_file():
        raise case_store.CaseNotFoundError(f'批次 {batch_name} 还没有运行记录（runs.jsonl 不存在）')

    available_repeats = set()
    selected_turns = {}
    case_seen = False
    for row in case_store._iter_jsonl(runs_path):
        if str(row.get('case_id')) != case_id:
            continue
        case_seen = True
        row_repeat = case_store._as_int(row.get('repeat'), 1)
        available_repeats.add(row_repeat)
        if row_repeat != repeat:
            continue
        turn_no = case_store._as_int(row.get('turn'), 1)
        selected_turns[turn_no] = row
    if not case_seen:
        raise case_store.CaseNotFoundError(f'批次 {batch_name} 中没有用例 {case_id}')
    if repeat not in available_repeats:
        repeats_text = '、'.join(str(item) for item in sorted(available_repeats)) or '无'
        raise case_store.CaseNotFoundError(
            f'批次 {batch_name} 的用例 {case_id} 没有第 {repeat} 次重复（可用：{repeats_text}）')
    if not selected_turns:
        raise case_store.CaseNotFoundError(
            f'批次 {batch_name} 的用例 {case_id} 第 {repeat} 次重复没有任何运行记录')
    turns = [build_turn(turn_no, selected_turns[turn_no]) for turn_no in sorted(selected_turns)]
    return batch_name, case_id, repeat, turns


def _trace_payload(batch_name, case_id, repeat, turns, current) -> dict:
    """轨迹 API 的公共返回结构：目标坐标 + 各轮步骤 + 选中轮次的统计。"""
    return {
        'batch': batch_name,
        'case': case_id,
        'repeat': repeat,
        'turn': current['turn'],
        'available_turns': [item['turn'] for item in turns],
        'turn_count': len(turns),
        'has_trace': current['has_trace'],
        'trace_id': current['trace_id'],
        'event_count': current['event_count'],
        'error_count': current['error_count'],
        'duration_ms': current['duration_ms'],
        'node_counts': current['node_counts'],
        'turns': turns,
    }


def case_trace(batch_name, case_id, repeat=None, turn=None) -> dict:
    """单用例运行轨迹（只读）。未知批次 / 用例 / 重复次数 / 轮次 → CaseNotFoundError（404）。

    返回：
      * batch / case / repeat / turn        目标坐标（turn 为选中的轮次）
      * available_turns / turn_count        该用例有运行记录的轮次
      * event_count / error_count / duration_ms / node_counts / trace_id
        选中轮次的统计（便于调用方直接读取）
      * turns                               每一轮：{turn, has_run, has_trace, trace_id,
        question, status, latency_s, event_count, error_count, duration_ms, node_counts,
        steps:[{step, seq, event, node_zh, phase, t_ms, latency_ms, is_error, error,
                input[], output[], input_keys[], output_keys[], input_summary,
                output_summary, summary, note, raw{}, raw_json}]}
    """
    turn = _parse_turn(turn)
    batch_name, case_id, repeat, turns = _load_case_turns(batch_name, case_id, repeat)
    current = next((item for item in turns if item['turn'] == turn), None)
    if current is None:
        turns_text = '、'.join(str(item['turn']) for item in turns) or '无'
        raise case_store.CaseNotFoundError(
            f'批次 {batch_name} 的用例 {case_id} 没有第 {turn} 轮的运行记录（可用轮次：{turns_text}）')
    return _trace_payload(batch_name, case_id, repeat, turns, current)


def case_trace_page(batch_name, case_id, repeat=None) -> dict:
    """用例详情页用的轨迹数据：不指定轮次，默认选中第一条有运行记录的轮次。

    与 case_trace 的区别：页面按用例全部轮次展示（含没有运行记录的轮次由页面按详情轮次补），
    因此不因「第 1 轮无运行记录」而 404；批次 / 用例 / 重复次数不存在仍为 404。
    """
    batch_name, case_id, repeat, turns = _load_case_turns(batch_name, case_id, repeat)
    return _trace_payload(batch_name, case_id, repeat, turns, turns[0])


__all__ = ['MISSING_INPUT', 'MISSING_OUTPUT', 'NO_TRACE', 'EVENT_IO', 'FIELD_LABELS',
           'build_step', 'build_turn', 'empty_turn', 'case_trace', 'case_trace_page']

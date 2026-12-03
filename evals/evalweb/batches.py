"""批次发起与执行监控服务层。

职责：
  * 发起批次：校验参数、生成/校验批次名、同步执行前置检查（评测集指纹、选中用例就绪、
    业务数据快照、被测系统 /v1/status 的角色/数据范围/模型环节/法规切块、正式批次全部用例）；
    检查不通过时把批次记为 refused 并逐条返回原因，不提交任务；
  * 数据落库：batches 表写批次字段 + environment_id + dataset_version + check_result +
    config_fingerprint；environment_snapshot 只存 {id, name, base_url}，绝不存 Key；
  * 任务参数：jobs.params 只放 {batch, mode, selected_cases, repeat, case_timeout_s,
    environment_id}（续跑再加 resume=True）；执行时由 jobs 用 environments.runtime_connection
    解析连接参数，Key 只存在于服务端进程内存；
  * 状态机：queued → running → scoring → completed；异常分支 refused / aborted / stopped /
    interrupted / failed / cancelled；run 任务成功后自动提交 score 任务，score 成功后 completed；
    批次表 progress_done / progress_total / message 随 jobs 事件同步；
  * 操作：停止（当前用例后停，状态 stopped，可续跑）、取消（排队中）、续跑（resume=True，
    未完成的多轮组整组重跑，不产生重复轮）、重新评分（复用 judgments.jsonl 缓存）；
  * 日志：执行日志逐行写入 evals/var/logs/batches/<批次>.log，详情接口返回最近 50 条；
    日志只含用例编号、阶段、状态、耗时与路径，不含 Key 与业务正文。

边界：不实现账号权限；不直接调用被测系统以外的东西；只调用 evals/evalkit 的公开函数，
不复制评测逻辑。运行日志不写 Key、不写 jobs.params 原文。
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import shutil
import sqlite3
import time
from pathlib import Path

from evalkit import common, engine

from . import environments, jobs, store

LOG = logging.getLogger('evalweb.batches')

# 批次状态：排队 / 执行中 / 评分中 / 已完成 / 已停止 / 已中断 / 已中止 / 拒绝执行 / 失败 / 已取消
BATCH_STATUSES = ('queued', 'running', 'scoring', 'completed', 'stopped', 'interrupted',
                  'aborted', 'refused', 'failed', 'cancelled')
ACTIVE_STATUSES = ('queued', 'running', 'scoring')
RESUMABLE_STATUSES = ('stopped', 'interrupted', 'failed')
STATUS_LABELS = {
    'queued': '排队中', 'running': '执行中', 'scoring': '评分中', 'completed': '已完成',
    'stopped': '已停止', 'interrupted': '已中断', 'aborted': '已中止', 'refused': '拒绝执行',
    'failed': '失败', 'cancelled': '已取消',
}
MODE_LABELS = {'formal': '正式', 'debug': '调试'}
MODES = ('formal', 'debug')

# 参数边界（BAT-01）：名称为 common.check_batch_name 规则；其余为工程可读性约束。
REPEAT_MIN, REPEAT_MAX = 1, 10
TIMEOUT_MIN_S, TIMEOUT_MAX_S = 10.0, 3600.0
REVIEW_RANDOM_MIN, REVIEW_RANDOM_MAX = 0, 200
RESERVED_NAMES = ('new',)          # /batches/new 是页面路由，批次名不能占用
MESSAGE_MAX = 500
LOG_TAIL = 50
LOG_FILE_MAX_BYTES = 256 * 1024
LOG_FILE_KEEP_LINES = 1000
RUNS_ROOT = common.RUNS_ROOT
LOG_DIR = common.EVAL_ROOT / 'var' / 'logs' / 'batches'

# 任务参数里不允许出现这些键（含 Key 的连接参数只能由 jobs 在服务端解析）
_FORBIDDEN_PARAM_KEYS = ('api_key', 'environment', 'base_url')


class BatchError(RuntimeError):
    """批次服务可预期的业务错误：API 层据此映射 400 / 404 / 409。"""

    status = 400
    code = 'validation_error'

    def __init__(self, message):
        super().__init__(message)


class ValidationError(BatchError):
    """入参校验失败（HTTP 400）。"""

    status = 400
    code = 'validation_error'


class NotFoundError(BatchError):
    """批次不存在（HTTP 404）。"""

    status = 404
    code = 'not_found'


class ConflictError(BatchError):
    """批次当前状态不允许该操作（HTTP 409）。"""

    status = 409
    code = 'batch_state_conflict'


# ------------------------------------------------------------------ JSON / row helpers
def _parse_json(text, default=None):
    if text is None or text == '':
        return default
    if isinstance(text, (dict, list)):
        return text
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _dump_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _coerce_name(name) -> str:
    if not isinstance(name, str) or not name.strip():
        raise NotFoundError(f'批次不存在：{name!r}')
    text = name.strip()
    try:
        return common.check_batch_name(text)
    except common.ConfigError:
        raise NotFoundError(f'批次不存在：{name!r}') from None


def _fetch_row(name) -> dict:
    text = _coerce_name(name)
    row = store.query_one('SELECT * FROM batches WHERE name = ?', (text,))
    if row is None:
        raise NotFoundError(f'批次不存在：{text}')
    return row


def _batch_row(name) -> dict | None:
    try:
        text = _coerce_name(name)
    except NotFoundError:
        return None
    return store.query_one('SELECT * FROM batches WHERE name = ?', (text,))


def _mode_label(mode) -> str:
    return MODE_LABELS.get(str(mode), str(mode or ''))


def _status_label(status) -> str:
    return STATUS_LABELS.get(str(status), str(status or ''))


def _environment_snapshot(row) -> dict:
    snapshot = _parse_json(row.get('environment_snapshot'), {}) or {}
    if not isinstance(snapshot, dict):
        snapshot = {}
    return {'id': snapshot.get('id'), 'name': snapshot.get('name') or '',
            'base_url': snapshot.get('base_url') or ''}


def _progress_view(row) -> dict:
    done = int(row.get('progress_done') or 0)
    total = int(row.get('progress_total') or 0)
    if total > 0:
        percent = round(100.0 * min(done, total) / total, 1)
    else:
        percent = 100.0 if row.get('status') == 'completed' else 0.0
    return {'done': done, 'total': total, 'percent': percent, 'message': row.get('message') or ''}


def _elapsed_seconds(row) -> float | None:
    started = row.get('started_at')
    if not started:
        return None
    end = row.get('ended_at')
    try:
        begin = dt.datetime.fromisoformat(str(started))
        finish = dt.datetime.fromisoformat(str(end)) if end else dt.datetime.now().astimezone()
        return round(max(0.0, (finish - begin).total_seconds()), 1)
    except (TypeError, ValueError):
        return None


def _to_public(row: dict) -> dict:
    """batches 行 → 对外结构（不含 Key；环境只含名称与地址快照）。"""
    view = {
        'name': row['name'],
        'status': row['status'],
        'status_label': _status_label(row['status']),
        'mode': row['mode'],
        'mode_label': _mode_label(row['mode']),
        'environment': _environment_snapshot(row),
        'environment_id': row.get('environment_id'),
        'dataset_version': row.get('dataset_version'),
        'selected_cases': _parse_json(row.get('selected_cases'), None),
        'repeat': int(row.get('repeat') or 1),
        'case_timeout_s': float(row.get('case_timeout_s') or 180.0),
        'review_random': int(row.get('review_random') or 0),
        'progress_done': int(row.get('progress_done') or 0),
        'progress_total': int(row.get('progress_total') or 0),
        'message': row.get('message') or '',
        'created_by': row.get('created_by') or '',
        'created_at': row.get('created_at'),
        'started_at': row.get('started_at'),
        'ended_at': row.get('ended_at'),
        'config_fingerprint': row.get('config_fingerprint'),
    }
    view['progress'] = _progress_view(row)
    view['elapsed_s'] = _elapsed_seconds(row)
    view['check'] = _parse_json(row.get('check_result'), {}) or {}
    return view


# ------------------------------------------------------------------ log files
def _log_path(name) -> Path:
    return LOG_DIR / f'{name}.log'


def _append_log(name, line) -> None:
    """把一行执行日志追加到 evals/var/logs/batches/<批次>.log（不含 Key / 业务正文）。"""
    text = str(line or '').strip()
    if not text:
        return
    text = ' '.join(text.split())[:MESSAGE_MAX]
    path = _log_path(name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a', encoding='utf-8') as stream:
            stream.write(f'{store.now_iso()} {text}\n')
        if path.stat().st_size > LOG_FILE_MAX_BYTES:
            lines = path.read_text(encoding='utf-8').splitlines()[-LOG_FILE_KEEP_LINES:]
            path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    except OSError:
        LOG.warning('写入批次日志失败：%s', name)


def _read_logs(name, limit=LOG_TAIL) -> list[str]:
    path = _log_path(name)
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except OSError:
        return []
    return [line for line in lines[-limit:] if line.strip()]


def _remove_log(name) -> None:
    try:
        _log_path(name).unlink()
    except OSError:
        pass


# ------------------------------------------------------------------ payload validation
def _int_field(value, *, name, default, minimum, maximum) -> int:
    if value is None or value == '':
        return default
    if isinstance(value, bool):
        raise ValidationError(f'{name}必须是整数')
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValidationError(f'{name}必须是整数') from None
    if not minimum <= number <= maximum:
        raise ValidationError(f'{name}必须在 {minimum}–{maximum} 之间')
    return number


def _timeout_field(value) -> float:
    if value is None or value == '':
        return 180.0
    if isinstance(value, bool):
        raise ValidationError('客户端单轮超时必须是数字（秒）')
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise ValidationError('客户端单轮超时必须是数字（秒）') from None
    if not TIMEOUT_MIN_S <= seconds <= TIMEOUT_MAX_S:
        raise ValidationError(f'客户端单轮超时必须在 {int(TIMEOUT_MIN_S)}–{int(TIMEOUT_MAX_S)} 秒之间')
    return round(seconds, 3)


def _environment_id_field(value) -> int:
    if isinstance(value, bool) or value is None or value == '':
        raise ValidationError('必须选择被测环境（environment_id）')
    try:
        environment_id = int(value)
    except (TypeError, ValueError):
        raise ValidationError('被测环境编号必须是整数（environment_id）') from None
    if environment_id <= 0:
        raise ValidationError('被测环境编号不合法（environment_id）')
    return environment_id


def _mode_field(value) -> str:
    mode = str(value or '').strip()
    if mode not in MODES:
        raise ValidationError('批次类型只能是 formal（正式）或 debug（调试）')
    return mode


def _selected_cases_field(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = value.split(',')
    if not isinstance(value, (list, tuple)):
        raise ValidationError('选中用例必须是用例编号数组')
    cases = []
    for item in value:
        if not isinstance(item, str):
            raise ValidationError('选中用例必须是用例编号字符串')
        text = item.strip()
        if text:
            cases.append(text)
    return sorted(dict.fromkeys(cases))


def _name_field(value) -> str | None:
    if value is None or value == '':
        return None
    if not isinstance(value, str):
        raise ValidationError('批次名必须是字符串')
    try:
        name = common.check_batch_name(value.strip())
    except common.ConfigError as exc:
        raise ValidationError(str(exc)) from exc
    if name in RESERVED_NAMES:
        raise ValidationError(f'批次名 {name} 为页面保留地址，请换一个名称')
    return name


def _created_by_field(value) -> str:
    if value is None:
        return '本机使用者'
    text = str(value).strip()
    if len(text) > 64:
        raise ValidationError('发起人最长 64 个字符')
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValidationError('发起人不能包含控制字符')
    return text or '本机使用者'


def _normalize_payload(data) -> dict:
    """校验发起批次请求体，返回规范化字段（不读写数据库）。"""
    if not isinstance(data, dict):
        raise ValidationError('请求体必须是 JSON 对象')
    return {
        'environment_id': _environment_id_field(data.get('environment_id')),
        'mode': _mode_field(data.get('mode')),
        'selected_cases': _selected_cases_field(data.get('selected_cases')),
        'repeat': _int_field(data.get('repeat'), name='重复次数', default=1,
                             minimum=REPEAT_MIN, maximum=REPEAT_MAX),
        'case_timeout_s': _timeout_field(data.get('case_timeout_s')),
        'review_random': _int_field(data.get('review_random'), name='抽查随机样本数', default=10,
                                    minimum=REVIEW_RANDOM_MIN, maximum=REVIEW_RANDOM_MAX),
        'name': _name_field(data.get('name')),
        'created_by': _created_by_field(data.get('created_by')),
    }


def _auto_name(mode) -> str:
    stamp = dt.datetime.now().strftime('%Y%m%d-%H%M%S')
    base = f'{mode}-{stamp}'
    candidate, index = base, 2
    while _batch_row(candidate) is not None:
        candidate = f'{base}-{index}'
        index += 1
    return candidate


def _unique_name(name) -> str:
    if _batch_row(name) is not None:
        raise ValidationError(f'批次名已存在：{name}')
    return name


# ------------------------------------------------------------------ precheck
def _check_item(key, label, ok, detail) -> dict:
    return {'key': key, 'label': label, 'ok': bool(ok), 'detail': str(detail or '')}


def _load_frozen_context():
    """读取当前冻结评测集与就绪清单；未冻结时抛 ConfigError（由调用方转成检查项）。"""
    manifest, cases = common.load_frozen()
    readiness_path = common.FROZEN_DIR / 'readiness.json'
    readiness = []
    if readiness_path.exists():
        readiness = json.loads(readiness_path.read_text(encoding='utf-8'))
    return manifest, cases, readiness


def _dataset_items(selected, mode) -> tuple[list[dict], list[str], list[str], dict, dict]:
    """评测集指纹 + 选中用例就绪 + 正式批次全部用例。返回 items/problems/warnings/selection/dataset。"""
    items, problems, warnings = [], [], []
    cases = []
    readiness = []
    try:
        manifest, cases, readiness = _load_frozen_context()
    except Exception as exc:  # noqa: BLE001 - 未冻结/读取失败都给出可读原因
        message = f'读取冻结评测集失败：{type(exc).__name__}: {str(exc)[:200]}'
        items.append(_check_item('dataset', '评测集已冻结', False, message))
        return items, [message], warnings, {'mode': mode, 'selected_cases': selected}, {}

    dataset = {
        'version': manifest.get('version'),
        'dataset': manifest.get('dataset'),
        'built_at': manifest.get('built_at'),
        'dataset_sha256': manifest.get('dataset_sha256'),
        'freeze': manifest.get('freeze'),
        'denominators': manifest.get('denominators'),
        'formal_batch_allowed': bool(manifest.get('formal_batch_allowed')),
    }
    try:
        actual_sha = common.sha256_file(common.DATASET_PATH)
        unchanged = actual_sha == manifest.get('dataset_sha256')
        detail = ('与冻结指纹一致 — ' + str(actual_sha)[:12] + '…') if unchanged else (
            f'dataset.yaml 在冻结后被修改：当前 {str(actual_sha)[:12]}… ≠ 冻结 {str(manifest.get("dataset_sha256"))[:12]}…')
    except OSError as exc:
        unchanged = False
        detail = f'无法读取 dataset.yaml：{type(exc).__name__}: {str(exc)[:200]}'
    items.append(_check_item('dataset', '评测集指纹', unchanged, detail))
    if not unchanged:
        problems.append('dataset.yaml 在冻结后被修改：先重新冻结评测集')

    all_ids = [case['id'] for case in cases]
    all_set = set(all_ids)
    not_ready_ids = {row['id'] for row in readiness if not row.get('ready')}
    selection = {'mode': mode, 'selected_cases': selected, 'all_case_ids': all_ids,
                 'all_cases': len(all_ids), 'not_ready': sorted(not_ready_ids)}

    if mode == 'debug':
        if not selected:
            message = '调试批次必须选择至少一个用例'
            items.append(_check_item('selection', '用例范围', False, message))
            problems.append(message)
            selection.update(case_count=0, turn_count=0)
            return items, problems, warnings, selection, dataset
        unknown = sorted(set(selected) - all_set)
        if unknown:
            message = '未知用例：' + '、'.join(unknown)
            items.append(_check_item('selection', '用例范围', False, message))
            problems.append(message)
        chosen = [case for case in cases if case['id'] in set(selected)]
        if not unknown:
            items.append(_check_item('selection', '用例范围', True,
                                     f'调试批次：选中 {len(chosen)} 项用例 / {sum(len(c["turns"]) for c in chosen)} 轮'))
        not_ready = [case['id'] for case in chosen if case['id'] in not_ready_ids]
        if not_ready:
            warning = '未就绪用例：' + '、'.join(not_ready)
            warnings.append(warning)
            items.append(_check_item('readiness', '选中用例就绪', False, warning + '（调试批次仅提示）'))
        else:
            items.append(_check_item('readiness', '选中用例就绪', True,
                                     f'{len(chosen)} 项选中用例全部就绪'))
        selection.update(case_count=len(chosen), turn_count=sum(len(c['turns']) for c in chosen))
    else:  # formal
        if selected:
            if set(selected) != all_set:
                message = (f'正式批次必须全部用例：收到 {len(set(selected) & all_set)} 项，'
                           f'共 {len(all_ids)} 项；只跑部分用例请用调试批次')
                items.append(_check_item('selection', '用例范围', False, message))
                problems.append(message)
            else:
                items.append(_check_item('selection', '用例范围', True, f'正式批次：全部 {len(all_ids)} 项用例'))
        else:
            items.append(_check_item('selection', '用例范围', True, f'正式批次：全部 {len(all_ids)} 项用例'))
        not_ready = sorted(not_ready_ids)
        if not_ready:
            message = '未就绪用例：' + '、'.join(not_ready)
            items.append(_check_item('readiness', '全部用例就绪', False, message))
            problems.append(message)
        else:
            items.append(_check_item('readiness', '全部用例就绪', True, f'{len(all_ids)} 项用例全部就绪'))
        if not manifest.get('formal_batch_allowed'):
            message = '冻结评测集当前不允许执行正式批次：先处理未就绪用例与配额问题'
            problems.append(message)
        selection.update(case_count=len(all_ids), turn_count=sum(len(c['turns']) for c in cases))
    return items, problems, warnings, selection, dataset


def _snapshot_items(manifest) -> tuple[list[dict], list[str]]:
    """业务数据快照与冻结时对比。"""
    items, problems = [], []
    try:
        connection = common.business_connection()
        try:
            snapshot = common.snapshot_summary(connection)
        finally:
            connection.close()
    except Exception as exc:  # noqa: BLE001 - 数据库不可用时给出可读原因
        message = f'无法核对业务数据快照：{type(exc).__name__}: {str(exc)[:200]}'
        items.append(_check_item('snapshot', '业务数据快照', False, message))
        return items, [message]
    expected = manifest.get('business_snapshot') or {}
    changed = sorted(key for key in snapshot if snapshot.get(key) != expected.get(key))
    if changed:
        message = '业务数据快照与冻结时不一致（' + '、'.join(changed) + '）：标准结果失效，需重新冻结'
        items.append(_check_item('snapshot', '业务数据快照', False, message))
        problems.append(message)
    else:
        items.append(_check_item('snapshot', '业务数据快照', True,
                                 f'{len(snapshot)} 项摘要与冻结时一致'))
    return items, problems


def _system_items(problems, warnings, status, manifest, mode) -> list[dict]:
    """把 engine.check_system 的结果转成逐项结构化检查（服务/角色/范围/模型/切块/指纹）。"""
    items = []
    if status is None:
        detail = problems[0] if problems else '无法读取被测系统状态 /v1/status'
        items.append(_check_item('service', '被测系统可访问', False, detail))
        return items
    items.append(_check_item('service', '被测系统可访问', True, 'GET /v1/status 200'))
    tenant = status.get('tenant') if isinstance(status.get('tenant'), dict) else {}
    role = tenant.get('role')
    role_ok = role in ('admin', 'developer')
    items.append(_check_item('role', '评测账号角色', role_ok,
                             f'角色 {role}' if role_ok else
                             f'账号角色为 {role}：需要 admin 或 developer 才能读取运行轨迹'))
    scope = tenant.get('data_scope') if isinstance(tenant.get('data_scope'), dict) else {}
    scope_ok = scope.get('unrestricted') is True
    items.append(_check_item('scope', '数据范围', scope_ok,
                             '全市（不限区县）' if scope_ok else
                             '账号数据范围不是全市：标准结果按全市计算，需使用全市范围的账号'))
    routes = ((status.get('models') or {}).get('routes') or {})
    unavailable = [name for name, route in routes.items()
                   if not (route or {}).get('available')]
    models_ok = not unavailable
    if unavailable:
        detail = '未配置环节：' + '、'.join(unavailable)
        if mode == 'debug':
            detail += '（调试批次仅提示）'
    else:
        detail = f'{len(routes)} / {len(routes)} 可用'
    models_passed = (not unavailable) if mode == 'formal' else True
    if unavailable and mode == 'debug':
        detail = '未配置环节：' + '、'.join(unavailable) + '（调试批次仅提示，不计为未通过）'
    items.append(_check_item('models', '模型环节', models_passed, detail))
    chunks = ((status.get('rag') or {}).get('index_versions') or {}).get('chunks')
    expected = ((manifest or {}).get('corpus') or {}).get('chunks_sha256')
    corpus_ok = isinstance(chunks, str) and bool(chunks) and chunks == expected
    if corpus_ok:
        detail = f'与冻结语料一致 — {str(chunks)[:12]}…'
    elif not isinstance(chunks, str) or not chunks:
        detail = '响应缺少 rag.index_versions.chunks，无法确认法规切块版本'
    else:
        detail = f'与当前冻结语料不一致：被测系统 {str(chunks)[:12]}… ≠ 冻结 {str(expected)[:12]}…'
    items.append(_check_item('corpus', '法规切块版本', corpus_ok, detail))
    fingerprint = common.system_fingerprint(status).get('sha256')
    items.append(_check_item('fingerprint', '配置指纹', bool(fingerprint),
                             fingerprint or '无法计算配置指纹（/v1/status 响应缺少必要字段）'))
    return items


def _system_summary(status) -> dict | None:
    """从 /v1/status 提取展示摘要（不含任何密钥/口令）。"""
    if not isinstance(status, dict):
        return None
    tenant = status.get('tenant') if isinstance(status.get('tenant'), dict) else {}
    routes = ((status.get('models') or {}).get('routes') or {})
    return {
        'service': status.get('service') if isinstance(status.get('service'), str) else None,
        'role': tenant.get('role'),
        'data_scope': tenant.get('data_scope') if isinstance(tenant.get('data_scope'), dict) else None,
        'models': {name: bool((route or {}).get('available')) for name, route in routes.items()},
        'chunks_sha256': ((status.get('rag') or {}).get('index_versions') or {}).get('chunks'),
    }


def run_precheck(payload) -> dict:
    """同步执行前置检查（BAT-02，与命令行口径一致），返回结构化结果；不写数据库。"""
    started = time.perf_counter()
    checked_at = store.now_iso()
    items, problems, warnings = [], [], []
    selection = {'mode': payload['mode'], 'selected_cases': payload.get('selected_cases')}
    dataset, environment = {}, {}
    fingerprint, system = None, None

    dataset_items, dataset_problems, dataset_warnings, selection, dataset = _dataset_items(
        payload.get('selected_cases'), payload['mode'])
    items += dataset_items
    problems += dataset_problems
    warnings += dataset_warnings

    if dataset:
        snapshot_items, snapshot_problems = _snapshot_items(
            {'business_snapshot': _frozen_business_snapshot()})
        items += snapshot_items
        problems += snapshot_problems

    # 环境：不存在时抛 NotFoundError（API 映射 404），不发批次行
    env_public = environments.get_environment(payload['environment_id'])
    environment = {'id': env_public['id'], 'name': env_public['name'],
                   'base_url': env_public['base_url']}
    items.append(_check_item('environment', '被测环境', True,
                             f'环境「{env_public["name"]}」 · {env_public["base_url"]}'))
    manifest = _frozen_manifest()
    if manifest is None:
        warnings.append('评测集不可用，跳过被测系统检查（先处理评测集问题）')
    else:
        try:
            runtime = environments.runtime_connection(payload['environment_id'])
        except Exception as exc:  # noqa: BLE001 - 环境参数解析失败按检查项处理
            message = f'读取被测环境连接参数失败：{type(exc).__name__}: {str(exc)[:200]}'
            items.append(_check_item('service', '被测系统可访问', False, message))
            problems.append(message)
        else:
            client = common.AgentClient(base_url=runtime['base_url'], api_key=runtime['api_key'],
                                        per_minute=runtime['rate_per_min'])
            system_problems, system_warnings, status = engine.check_system(
                client, manifest, mode=payload['mode'])
            problems += system_problems
            warnings += system_warnings
            items += _system_items(system_problems, system_warnings, status, manifest, payload['mode'])
            if status is not None:
                try:
                    fingerprint = common.system_fingerprint(status).get('sha256')
                except Exception:  # noqa: BLE001 - 指纹失败按未通过处理
                    fingerprint = None
                system = _system_summary(status)

    ok = not problems
    return {
        'ok': ok,
        'checked_at': checked_at,
        'duration_ms': round((time.perf_counter() - started) * 1000),
        'dataset': dataset,
        'selection': selection,
        'environment': environment,
        'fingerprint': fingerprint,
        'system': system,
        'items': items,
        'problems': problems,
        'warnings': warnings,
        'summary': '检查通过' if ok else '未通过：' + '；'.join(problems[:3]),
    }


def _frozen_business_snapshot() -> dict:
    """读取当前冻结清单里的业务数据快照摘要（只读一次 manifest）。"""
    try:
        manifest, _cases = common.load_frozen()
        return manifest.get('business_snapshot') or {}
    except Exception:  # noqa: BLE001 - 读取失败时返回空快照（由检查项报告不一致）
        return {}


def _frozen_manifest():
    try:
        manifest, _cases = common.load_frozen()
        return manifest
    except Exception:  # noqa: BLE001 - 由评测集检查项报告具体原因
        return None


# ------------------------------------------------------------------ report / batch.json summaries
def _report_summary(name) -> dict | None:
    path = RUNS_ROOT / name / 'report.json'
    if not path.exists():
        return None
    try:
        report = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(report, dict):
        return None
    completeness = report.get('completeness') or {}
    review = report.get('review') or {}
    return {
        'scored_at': report.get('scored_at'),
        'mode': report.get('mode'),
        'repeat': report.get('repeat'),
        'dataset': report.get('dataset'),
        'system_fingerprint': (report.get('system') or {}).get('fingerprint'),
        'partial_report': bool(completeness.get('partial_report')),
        'completeness': {
            'expected_turns': completeness.get('expected_turns'),
            'recorded_turns': completeness.get('recorded_turns'),
            'missing_turns': len(completeness.get('missing_turns') or []),
            'satisfaction_pending': completeness.get('satisfaction_pending'),
            'notes': completeness.get('notes') or [],
        },
        'routing': {
            'correct': (report.get('routing') or {}).get('correct'),
            'total': (report.get('routing') or {}).get('total'),
            'accuracy_pct': (report.get('routing') or {}).get('accuracy_pct'),
        },
        'sql': {
            'correct': (report.get('sql') or {}).get('correct'),
            'total': (report.get('sql') or {}).get('total'),
            'accuracy_pct': (report.get('sql') or {}).get('accuracy_pct'),
        },
        'rag_recall': {
            'targets': (report.get('rag_recall') or {}).get('targets'),
            'mean_recall_at_5': (report.get('rag_recall') or {}).get('mean_recall_at_5'),
            'full_hit_targets': (report.get('rag_recall') or {}).get('full_hit_targets'),
        },
        'rag_satisfaction': {
            'scored': (report.get('rag_satisfaction') or {}).get('scored'),
            'pending': (report.get('rag_satisfaction') or {}).get('pending'),
            'mean_score': (report.get('rag_satisfaction') or {}).get('mean_score'),
            'distribution': (report.get('rag_satisfaction') or {}).get('distribution'),
            'manual_corrections': (report.get('rag_satisfaction') or {}).get('manual_corrections'),
        },
        'cost': {
            'mean_llm_tokens_per_run': (report.get('cost') or {}).get('mean_llm_tokens_per_run'),
            'mean_requests_per_run': (report.get('cost') or {}).get('mean_requests_per_run'),
            'metering_coverage_pct': (report.get('cost') or {}).get('metering_coverage_pct'),
        },
        'latency': {
            'single_mean_s': ((report.get('latency') or {}).get('single') or {}).get('mean_s'),
            'single_p50_s': ((report.get('latency') or {}).get('single') or {}).get('p50_s'),
            'single_p95_s': ((report.get('latency') or {}).get('single') or {}).get('p95_s'),
            'multi_mean_s': ((report.get('latency') or {}).get('multi_per_turn') or {}).get('mean_s'),
            'multi_p50_s': ((report.get('latency') or {}).get('multi_per_turn') or {}).get('p50_s'),
            'multi_p95_s': ((report.get('latency') or {}).get('multi_per_turn') or {}).get('p95_s'),
        },
        'review': {'random': review.get('random'), 'targeted': review.get('targeted'),
                   'seed': review.get('seed')},
        'failures': len(report.get('failures') or []),
    }


def _review_progress(name) -> dict | None:
    """人工复核进度（REV-05）：已复核 / 抽查清单总数（文件不存在时返回 None）。"""
    review_path = RUNS_ROOT / name / 'review_sample.jsonl'
    if not review_path.exists():
        return None
    try:
        sample = common.read_jsonl(review_path)
    except (OSError, ValueError):
        return None
    manual_path = RUNS_ROOT / name / 'manual_reviews.jsonl'
    reviewed = 0
    if manual_path.exists():
        try:
            reviewed = len({row.get('target_key') for row in common.read_jsonl(manual_path)
                            if isinstance(row, dict)})
        except (OSError, ValueError):
            reviewed = 0
    return {'reviewed': reviewed, 'total': len(sample)}


def _batch_doc_summary(name) -> dict:
    path = RUNS_ROOT / name / 'batch.json'
    if not path.exists():
        return {'exists': False}
    try:
        doc = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {'exists': False}
    if not isinstance(doc, dict):
        return {'exists': False}
    frozen = doc.get('frozen_manifest') or {}
    return {
        'exists': True,
        'started_at': doc.get('started_at'),
        'ended_at': doc.get('ended_at'),
        'mode': doc.get('mode'),
        'repeat': doc.get('repeat'),
        'selected_cases': doc.get('selected_cases'),
        'rate_limit_per_min': doc.get('rate_limit_per_min'),
        'concurrency': doc.get('concurrency'),
        'transport': doc.get('transport'),
        'system_fingerprint': (doc.get('system_fingerprint') or {}).get('sha256'),
        'system_fingerprint_at_end': doc.get('system_fingerprint_at_end'),
        'system_changed_during_batch': bool(doc.get('system_changed_during_batch')),
        'aborted': doc.get('aborted'),
        'warnings': doc.get('warnings') or [],
        'resumes': doc.get('resumes') or [],
        'frozen_manifest': {key: frozen.get(key) for key in ('version', 'dataset_sha256', 'built_at', 'freeze')},
    }


def _recorded_turns(name) -> int:
    path = RUNS_ROOT / name / 'runs.jsonl'
    if not path.exists():
        return 0
    try:
        return sum(1 for line in path.read_text(encoding='utf-8').splitlines() if line.strip())
    except OSError:
        return 0


def _has_runs(name) -> bool:
    return _recorded_turns(name) > 0


def _file_flags(name) -> dict:
    directory = RUNS_ROOT / name
    return {
        'batch_json': (directory / 'batch.json').exists(),
        'runs_jsonl': (directory / 'runs.jsonl').exists(),
        'report_json': (directory / 'report.json').exists(),
        'report_md': (directory / 'report.md').exists(),
        'dashboard_html': (directory / 'dashboard.html').exists(),
        'review_sample_jsonl': (directory / 'review_sample.jsonl').exists(),
        'recorded_turns': _recorded_turns(name),
    }


# ------------------------------------------------------------------ jobs views
def _job_view(row) -> dict:
    progress = _parse_json(row.get('progress'), {}) or {}
    result = _parse_json(row.get('result'), None) or {}
    if not isinstance(result, dict):
        result = {}
    return {
        'id': int(row['id']),
        'kind': row['kind'],
        'status': row['status'],
        'created_at': row.get('created_at'),
        'started_at': row.get('started_at'),
        'ended_at': row.get('ended_at'),
        'message': row.get('message') or '',
        'cancel_requested': bool(row.get('cancel_requested')),
        'progress': {'stage': progress.get('stage'), 'done': progress.get('done'),
                     'total': progress.get('total'), 'percent': progress.get('percent')},
        'result_status': result.get('status'),
        'recorded_turns': result.get('recorded_turns'),
        'total_turns': result.get('total_turns'),
        'partial_report': result.get('partial_report'),
    }


def _jobs_for(name) -> list[dict]:
    rows = store.query("SELECT * FROM jobs WHERE target = ? ORDER BY id DESC LIMIT 20", (name,))
    return [_job_view(row) for row in rows]


def _active_job(name, kind=None) -> dict | None:
    clauses = ["target = ?", "status IN ('queued', 'running')"]
    args = [name]
    if kind is not None:
        clauses.append('kind = ?')
        args.append(kind)
    rows = store.query('SELECT * FROM jobs WHERE ' + ' AND '.join(clauses) + ' ORDER BY id', tuple(args))
    return _job_view(rows[0]) if rows else None


def _current_job(job_views) -> dict | None:
    for view in job_views:
        if view['status'] in ('queued', 'running'):
            return view
    return job_views[0] if job_views else None


# ------------------------------------------------------------------ task submission
def _run_job_params(row) -> dict:
    """run 任务参数：只放任务要求的最小字段，绝不放 Key 或 environment 原文。"""
    return {
        'batch': row['name'],
        'mode': row['mode'],
        'selected_cases': _parse_json(row.get('selected_cases'), None),
        'repeat': int(row.get('repeat') or 1),
        'case_timeout_s': float(row.get('case_timeout_s') or 180.0),
        'environment_id': int(row['environment_id']) if row.get('environment_id') else None,
    }


def _submit_run(row, *, resume=False) -> int:
    params = _run_job_params(row)
    if resume:
        params['resume'] = True
    for key in _FORBIDDEN_PARAM_KEYS:  # 防御：任何情况下都不把 Key/连接参数写进任务参数
        params.pop(key, None)
    return jobs.submit('run', target=row['name'], params=params)


def _submit_score(row) -> int:
    return jobs.submit('score', target=row['name'],
                       params={'batch': row['name'], 'review_random': int(row.get('review_random') or 0)})


def _update_batch(name, **fields) -> None:
    """更新 batches 行的内部字段（键为代码常量，不接受用户输入拼 SQL）。"""
    allowed = {'status', 'progress_done', 'progress_total', 'message', 'started_at', 'ended_at'}
    values = {key: value for key, value in fields.items() if key in allowed}
    if not values:
        return
    assignments = ', '.join(f'{key} = ?' for key in values)
    store.execute(f'UPDATE batches SET {assignments} WHERE name = ?',
                  tuple(values.values()) + (name,))


# ------------------------------------------------------------------ state machine
def _run_outcome(event) -> str:
    """run 任务终态 → 批次状态；与 engine.run_batch 的 status 语义一致。"""
    job_status = event.get('status')
    result = event.get('result') if isinstance(event.get('result'), dict) else {}
    raw = str(result.get('status') or '')
    if job_status == 'succeeded':
        return 'scoring'
    if job_status == 'interrupted':
        return 'interrupted'
    if job_status == 'cancelled':
        return 'stopped' if raw == 'stopped' else 'cancelled'
    if job_status == 'failed':
        if raw == 'refused':
            return 'refused'
        if raw == 'aborted':
            return 'aborted'
        return 'failed'
    return 'failed'


def _finish_run(row, event) -> None:
    name = row['name']
    job_status = event.get('status')
    result = event.get('result') if isinstance(event.get('result'), dict) else {}
    message = str(event.get('message') or '')[:MESSAGE_MAX]
    recorded = result.get('recorded_turns')
    status = _run_outcome(event)
    if status == 'scoring':
        _update_batch(name, status='scoring', ended_at=None,
                      message=f'执行完成（记录 {recorded} 轮），已自动提交评分任务')
        _append_log(name, f'执行任务结束：记录 {recorded} 轮；自动提交评分任务')
        try:
            job_id = _submit_score(row)
        except Exception as exc:  # noqa: BLE001 - 提交评分失败要落状态并保留执行结果
            LOG.exception('自动提交评分任务失败：batch=%s', name)
            _update_batch(name, status='failed', ended_at=store.now_iso(),
                          message=f'执行完成但自动提交评分任务失败：{type(exc).__name__}: {str(exc)[:200]}')
            _append_log(name, '自动提交评分任务失败（执行结果保留，可手动重新评分）')
        else:
            _update_batch(name, message=f'执行完成（记录 {recorded} 轮），已提交评分任务 #{job_id}')
            _append_log(name, f'已提交评分任务 #{job_id}')
        return
    _update_batch(name, status=status, ended_at=store.now_iso(),
                  message=message or f'执行任务结束（{_status_label(status)}）')
    _append_log(name, f'执行任务结束：{_status_label(status)}；{message}')


def _finish_score(row, event) -> None:
    name = row['name']
    job_status = event.get('status')
    result = event.get('result') if isinstance(event.get('result'), dict) else {}
    message = str(event.get('message') or '')[:MESSAGE_MAX]
    total = int(row.get('progress_total') or 0)
    if job_status == 'succeeded':
        partial = bool(result.get('partial_report'))
        note = '（部分报告：存在缺失轮次或待评分项，可重新评分）' if partial else ''
        _update_batch(name, status='completed', ended_at=store.now_iso(),
                      progress_done=total, message=f'评分与报告生成完成{note}')
        _append_log(name, f'评分任务成功：报告与看板已生成{note}')
        return
    if job_status == 'interrupted':
        status = 'interrupted'
    else:
        status = 'failed'
    _update_batch(name, status=status, ended_at=store.now_iso(),
                  message=message or f'评分任务结束（{_status_label(status)}）；执行结果保留，可重新评分')
    _append_log(name, f'评分任务结束：{_status_label(status)}；执行结果保留，可手动重新评分')


def _sync_progress(row, kind, payload) -> None:
    """把引擎进度同步到批次表（状态/进度/消息）。"""
    name = row['name']
    if not isinstance(payload, dict):
        payload = {'message': str(payload)}
    fields = {}
    done, total = payload.get('done'), payload.get('total')
    if isinstance(done, int) and not isinstance(done, bool):
        fields['progress_done'] = done
    if isinstance(total, int) and not isinstance(total, bool):
        fields['progress_total'] = total
    message = payload.get('message')
    if message:
        fields['message'] = str(message)[:MESSAGE_MAX]
    status = row['status']
    stage = payload.get('stage')
    if kind == 'run':
        if status == 'queued':
            fields['status'] = 'running'
            fields['started_at'] = row.get('started_at') or store.now_iso()
        if stage == 'refused':
            fields['status'] = 'refused'
        elif stage == 'aborted':
            fields['status'] = 'aborted'
        elif stage == 'stopped':
            fields['status'] = 'stopped'
    elif kind == 'score':
        if status in ('queued', 'running'):
            fields['status'] = 'scoring'
            fields['started_at'] = row.get('started_at') or store.now_iso()
    if fields:
        _update_batch(name, **fields)


def _handle_job_event(event) -> None:
    kind = event.get('kind')
    name = event.get('target')
    if kind not in ('run', 'score') or not isinstance(name, str) or not name:
        return
    row = _batch_row(name)
    if row is None:
        return
    event_name = event.get('event')
    if event_name == 'log':
        _append_log(name, event.get('line'))
    elif event_name == 'start':
        if row['status'] == 'queued':
            _update_batch(name, status='running',
                          started_at=row.get('started_at') or store.now_iso(),
                          message=f'任务 #{event.get("job_id")} 开始执行')
            _append_log(name, f'任务 #{event.get("job_id")} 开始执行')
    elif event_name == 'progress':
        _sync_progress(row, kind, event.get('payload') or {})
    elif event_name == 'finish':
        if kind == 'run':
            _finish_run(row, event)
        else:
            _finish_score(row, event)


def _on_job_event(event) -> None:
    """任务队列事件入口：同步批次表状态与日志；任何异常只记录日志，不影响任务执行。"""
    try:
        if not isinstance(event, dict):
            return
        if event.get('event') == 'recover':
            reconcile()
            return
        _handle_job_event(event)
    except Exception:  # noqa: BLE001 - 批次同步失败不能让任务队列崩溃
        LOG.exception('批次表同步失败（已忽略）：event=%s', event.get('event') if isinstance(event, dict) else event)


# ------------------------------------------------------------------ restart recovery
def _reconcile_row(row, run_row, score_row) -> dict | None:
    """按最近一次 run / score 任务状态纠正活跃批次的状态；返回变更说明（无变更返回 None）。"""
    name = row['name']
    status = row['status']
    report_exists = (RUNS_ROOT / name / 'report.json').exists()

    def mark(new_status, message):
        _update_batch(name, status=new_status, message=message[:MESSAGE_MAX],
                      ended_at=store.now_iso())
        _append_log(name, f'重启恢复：状态纠正为 {_status_label(new_status)}；{message}')
        return {'batch': name, 'from': status, 'to': new_status}

    if score_row is not None:
        score_status = score_row['status']
        if score_status in ('queued', 'running'):
            if status != 'scoring':
                _update_batch(name, status='scoring', message='重启恢复：评分任务继续执行')
                return {'batch': name, 'from': status, 'to': 'scoring'}
            return None
        if score_status == 'succeeded' and report_exists:
            return mark('completed', '重启恢复：评分任务已完成，批次标记完成')
        if score_status == 'interrupted':
            return mark('interrupted', '服务重启：评分任务被中断；执行结果保留，可重新评分')
        if score_status in ('failed', 'cancelled'):
            return mark('failed', '重启恢复：评分任务未完成；执行结果保留，可重新评分')
    if run_row is not None:
        run_status = run_row['status']
        result = _parse_json(run_row.get('result'), {}) or {}
        if not isinstance(result, dict):
            result = {}
        raw = str(result.get('status') or '')
        if run_status in ('queued', 'running'):
            if status != 'running':
                _update_batch(name, status='running', message='重启恢复：执行任务继续执行')
                return {'batch': name, 'from': status, 'to': 'running'}
            return None
        if run_status == 'interrupted':
            return mark('interrupted', '服务重启：执行任务被中断；可续跑（resume 跳过已完成轮次）')
        if run_status == 'succeeded':
            if report_exists:
                return mark('completed', '重启恢复：执行与评分均已完成，批次标记完成')
            _update_batch(name, status='scoring', message='重启恢复：执行已完成，补提交评分任务')
            try:
                job_id = _submit_score(row)
            except Exception as exc:  # noqa: BLE001 - 提交失败落失败状态
                _update_batch(name, status='failed', ended_at=store.now_iso(),
                              message=f'重启恢复补提交评分任务失败：{type(exc).__name__}: {str(exc)[:200]}')
                return {'batch': name, 'from': status, 'to': 'failed'}
            _append_log(name, f'重启恢复：已补提交评分任务 #{job_id}')
            return {'batch': name, 'from': status, 'to': 'scoring'}
        if run_status == 'cancelled':
            new_status = 'stopped' if raw == 'stopped' else 'cancelled'
            return mark(new_status, '重启恢复：执行任务已结束；已完成部分保留')
        if run_status == 'failed':
            new_status = 'refused' if raw == 'refused' else ('aborted' if raw == 'aborted' else 'failed')
            return mark(new_status, '重启恢复：执行任务失败；可续跑或重新发起')
    if status in ('queued', 'running', 'scoring'):
        return mark('failed', '未找到可用的任务记录（可能在上次服务退出前未提交成功）：可续跑或重新发起')
    return None


def reconcile() -> dict:
    """服务启动时调用：把中断/丢失任务的活跃批次映射为正确状态（interrupted 等）。"""
    rows = store.query("SELECT * FROM batches WHERE status IN ('queued', 'running', 'scoring') "
                       "ORDER BY created_at")
    changed = []
    for row in rows:
        name = row['name']
        run_row = store.query_one(
            "SELECT * FROM jobs WHERE kind = 'run' AND target = ? ORDER BY id DESC LIMIT 1", (name,))
        score_row = store.query_one(
            "SELECT * FROM jobs WHERE kind = 'score' AND target = ? ORDER BY id DESC LIMIT 1", (name,))
        try:
            change = _reconcile_row(row, run_row, score_row)
        except Exception:  # noqa: BLE001 - 单个批次恢复失败不影响其他批次
            LOG.exception('重启恢复批次失败：%s', name)
            continue
        if change:
            changed.append(change)
    if changed:
        LOG.warning('批次重启恢复：%d 个活跃批次已纠正状态（%s）', len(changed),
                    '、'.join(f"{item['batch']}→{item['to']}" for item in changed))
    else:
        LOG.info('批次重启恢复：没有需要纠正的活跃批次')
    return {'checked': len(rows), 'changed': changed}


# ------------------------------------------------------------------ page / api helpers
CATEGORY_ORDER = ('SQL单轮', 'RAG单轮', '组合单轮', '多轮对话', '路由边界')


def check_batch_request(data) -> dict:
    """前置检查入口（POST /api/batches/precheck）：只检查、不创建批次、不提交任务。"""
    payload = _normalize_payload(data)
    environments.get_environment(payload['environment_id'])  # 环境不存在 → 404
    return run_precheck(payload)


def dataset_context() -> dict:
    """发起批次页所需的冻结评测集信息：版本、用例清单（按类型分组）与就绪状态。"""
    context = {'ok': False, 'error': None, 'version': None, 'built_at': None, 'dataset': None,
               'total': 0, 'turns': 0, 'ready_cases': 0, 'not_ready': [], 'groups': [],
               'quota_problems': [], 'formal_batch_allowed': False, 'dataset_sha256': None}
    try:
        manifest, cases = common.load_frozen()
        readiness = []
        readiness_path = common.FROZEN_DIR / 'readiness.json'
        if readiness_path.exists():
            readiness = json.loads(readiness_path.read_text(encoding='utf-8'))
    except Exception as exc:  # noqa: BLE001 - 未冻结时页面给出可读提示
        context['error'] = f'{type(exc).__name__}: {str(exc)[:300]}'
        return context
    ready_map = {row['id']: bool(row.get('ready')) for row in readiness}
    items = []
    for case in cases:
        first_question = ''
        turns = case.get('turns') or []
        if turns:
            first_question = str(turns[0].get('question') or '')
        items.append({
            'id': case['id'],
            'category': case['category'],
            'subcategory': case.get('subcategory') or '',
            'turns': len(turns),
            'session': '多轮' if len(turns) > 1 else '单轮',
            'ready': ready_map.get(case['id'], True),
            'question': first_question[:160],
        })
    order = {name: index for index, name in enumerate(CATEGORY_ORDER)}
    groups = []
    for category in sorted({item['category'] for item in items},
                           key=lambda name: (order.get(name, len(order)), name)):
        group_cases = [item for item in items if item['category'] == category]
        groups.append({'category': category, 'cases': group_cases,
                       'turns': sum(item['turns'] for item in group_cases),
                       'not_ready': [item['id'] for item in group_cases if not item['ready']]})
    denominators = manifest.get('denominators') or {}
    context.update({
        'ok': True,
        'version': manifest.get('version'),
        'dataset': manifest.get('dataset'),
        'built_at': manifest.get('built_at'),
        'dataset_sha256': manifest.get('dataset_sha256'),
        'total': len(items),
        'turns': sum(item['turns'] for item in items),
        'ready_cases': sum(1 for item in items if item['ready']),
        'not_ready': [item['id'] for item in items if not item['ready']],
        'groups': groups,
        'formal_batch_allowed': bool(manifest.get('formal_batch_allowed')),
        'quota_problems': manifest.get('quota_problems') or [],
        'denominators': denominators,
    })
    return context


# ------------------------------------------------------------------ create / list / detail
def create_batch(data) -> dict:
    """发起批次（BAT-01/BAT-02）：先同步前置检查，不通过则落 refused 行并返回原因，不提交任务。"""
    payload = _normalize_payload(data)
    environment = environments.get_environment(payload['environment_id'])  # 不存在 → 404
    name = _unique_name(payload['name'] or _auto_name(payload['mode']))
    check = run_precheck({**payload, 'name': name})
    ok = bool(check['ok'])
    now = store.now_iso()
    progress_total = int(check.get('selection', {}).get('case_count') or 0) * payload['repeat']
    status = 'queued' if ok else 'refused'
    message = '已加入执行队列' if ok else ('前置检查未通过：' + '；'.join(check['problems'])[:MESSAGE_MAX])
    row = {
        'name': name,
        'environment_snapshot': _dump_json({
            'id': environment['id'], 'name': environment['name'], 'base_url': environment['base_url']}),
        'mode': payload['mode'],
        'selected_cases': _dump_json(payload['selected_cases']),
        'repeat': payload['repeat'],
        'case_timeout_s': payload['case_timeout_s'],
        'review_random': payload['review_random'],
        'status': status,
        'progress_done': 0,
        'progress_total': progress_total,
        'message': message,
        'created_by': payload['created_by'],
        'created_at': now,
        'started_at': None,
        'ended_at': None if ok else now,
        'environment_id': int(environment['id']),
        'dataset_version': (check.get('dataset') or {}).get('version'),
        'check_result': _dump_json(check),
        'config_fingerprint': check.get('fingerprint'),
    }
    columns = ', '.join(row)
    placeholders = ', '.join('?' for _ in row)
    try:
        with store.transaction() as conn:
            conn.execute(f'INSERT INTO batches ({columns}) VALUES ({placeholders})', tuple(row.values()))
    except sqlite3.IntegrityError:
        raise ValidationError(f'批次名已存在：{name}') from None
    _append_log(name, f'发起批次：{payload["mode"]} · 环境「{environment["name"]}」 · '
                      f'选中 {check.get("selection", {}).get("case_count", 0)} 项用例 · '
                      f'重复 {payload["repeat"]} 次')
    for problem in check.get('warnings') or []:
        _append_log(name, '提示：' + problem)
    if not ok:
        for problem in check['problems']:
            _append_log(name, '不能执行：' + problem)
        LOG.info('批次发起被拒绝：name=%s 原因=%s', name, '；'.join(check['problems'])[:300])
        return get_batch(name)
    try:
        job_id = _submit_run(_fetch_row(name))
    except Exception as exc:  # noqa: BLE001 - 提交任务失败时批次落失败状态
        LOG.exception('提交批次执行任务失败：name=%s', name)
        _update_batch(name, status='failed', ended_at=store.now_iso(),
                      message=f'提交执行任务失败：{type(exc).__name__}: {str(exc)[:200]}')
        _append_log(name, '提交执行任务失败（未开始执行）')
        return get_batch(name)
    _update_batch(name, message=f'已加入执行队列（任务 #{job_id}）')
    _append_log(name, f'已提交执行任务 #{job_id}（排队执行，同一时刻只执行一个批次）')
    LOG.info('批次已发起：name=%s mode=%s environment_id=%d job=%d', name, payload['mode'],
             payload['environment_id'], job_id)
    return get_batch(name)


def list_batches(dataset_version=None, limit=200) -> dict:
    """批次列表（按发起时间倒序），带进度、关键指标摘要与复核进度；不含 Key。"""
    try:
        limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit = 200
    where, args = '', ()
    if dataset_version:
        where, args = ' WHERE dataset_version = ?', (str(dataset_version),)
    rows = store.query(f'SELECT * FROM batches{where} ORDER BY created_at DESC, name DESC LIMIT ?',
                       args + (limit,))
    total = int(store.scalar(f'SELECT COUNT(*) FROM batches{where}', args, default=0) or 0)
    items = []
    for row in rows:
        item = _to_public(row)
        name = row['name']
        files = _file_flags(name)
        item['report'] = _report_summary(name)
        item['review_progress'] = _review_progress(name)
        item['files'] = files
        items.append(item)
    return {'items': items, 'total': total, 'limit': limit}


def dataset_versions() -> list[str]:
    """已有批次的评测集版本（降序），供结果页做版本切换。"""
    rows = store.query("SELECT dataset_version, COUNT(*) AS n FROM batches "
                       "WHERE dataset_version IS NOT NULL GROUP BY dataset_version "
                       "ORDER BY dataset_version DESC")
    return [{'version': row['dataset_version'], 'batches': int(row['n'])} for row in rows]


def get_batch(name) -> dict:
    """批次详情（BAT-04/BAT-08）：状态、进度、参数、环境快照、检查结果、任务与最近 50 条日志。"""
    row = _fetch_row(name)
    batch = _to_public(row)
    batch['jobs'] = _jobs_for(row['name'])
    batch['job'] = _current_job(batch['jobs'])
    batch['batch_doc'] = _batch_doc_summary(row['name'])
    batch['report'] = _report_summary(row['name'])
    batch['review_progress'] = _review_progress(row['name'])
    batch['files'] = _file_flags(row['name'])
    batch['logs'] = _read_logs(row['name'])
    batch['can'] = _capabilities(row)
    return batch


def _capabilities(row) -> dict:
    """当前状态允许的操作（页面按钮与接口校验共用同一判断）。"""
    name = row['name']
    status = row['status']
    active_run = _active_job(name, 'run')
    active_score = _active_job(name, 'score')
    runs_ready = _has_runs(name) and (RUNS_ROOT / name / 'batch.json').exists()
    active = status in ACTIVE_STATUSES
    return {
        'stop': status == 'running' and bool(active_run and active_run['status'] == 'running'),
        'cancel': status == 'queued' and bool(active_run and active_run['status'] == 'queued'),
        'resume': status in RESUMABLE_STATUSES and runs_ready and not active,
        'score': runs_ready and not active and not active_score,
        'dashboard': (RUNS_ROOT / name / 'dashboard.html').exists(),
    }


# ------------------------------------------------------------------ operations
def stop_batch(name) -> dict:
    """停止执行中的批次（BAT-05）：当前用例完成后停，状态 stopped，可续跑。"""
    row = _fetch_row(name)
    if row['status'] != 'running':
        raise ConflictError(f'批次「{name}」当前状态为「{_status_label(row["status"])}」，'
                            '只有执行中的批次可以停止')
    active = _active_job(name, 'run')
    if active is None:
        raise ConflictError(f'批次「{name}」当前没有执行中的任务（可能刚好执行结束）')
    if active['status'] == 'queued':
        raise ConflictError(f'批次「{name}」还在排队：请使用取消')
    result = jobs.cancel(active['id'])
    message = '已请求停止：当前用例完成后停止；已完成部分保留，可续跑'
    _update_batch(name, message=message)
    _append_log(name, f'停止请求已提交（任务 #{active["id"]}）：当前用例完成后停止')
    LOG.info('批次停止请求：name=%s job=%d', name, active['id'])
    return {'batch': get_batch(name), 'job': result}


def cancel_batch(name) -> dict:
    """取消排队中的批次（BAT-05）：立即取消，状态 cancelled。"""
    row = _fetch_row(name)
    if row['status'] == 'running':
        raise ConflictError(f'批次「{name}」已开始执行：请使用「停止」（当前用例完成后停止）')
    if row['status'] != 'queued':
        raise ConflictError(f'批次「{name}」当前状态为「{_status_label(row["status"])}」，'
                            '只有排队中的批次可以取消')
    active = _active_job(name, 'run')
    if active is not None:
        if active['status'] == 'running':
            raise ConflictError(f'批次「{name}」已开始执行：请使用「停止」')
        jobs.cancel(active['id'])
    message = '排队阶段已取消，未开始执行'
    _update_batch(name, status='cancelled', ended_at=store.now_iso(), message=message)
    _append_log(name, '取消请求生效：排队阶段已取消，未开始执行')
    LOG.info('批次已取消（排队中）：name=%s', name)
    return {'batch': get_batch(name)}


def resume_batch(name) -> dict:
    """续跑已停止/已中断/失败的批次（BAT-05）：resume=True，跳过已完成轮次。"""
    row = _fetch_row(name)
    if row['status'] in ACTIVE_STATUSES:
        raise ConflictError(f'批次「{name}」正在执行或评分中，不能续跑')
    if row['status'] not in RESUMABLE_STATUSES:
        raise ConflictError(f'批次「{name}」当前状态为「{_status_label(row["status"])}」，'
                            '只有已停止/已中断/失败的批次可以续跑')
    if _active_job(name) is not None:
        raise ConflictError(f'批次「{name}」还有排队或执行中的任务，不能续跑')
    if not _has_runs(name) or not (RUNS_ROOT / name / 'batch.json').exists():
        raise ConflictError(f'批次「{name}」没有可续跑的执行记录（runs.jsonl / batch.json 缺失）')
    job_id = _submit_run(row, resume=True)
    _update_batch(name, status='queued', ended_at=None,
                  message=f'已提交续跑任务 #{job_id}（跳过已完成轮次，未完成多轮组整组重跑）')
    _append_log(name, f'已提交续跑任务 #{job_id}（resume=True，跳过已完成轮次）')
    LOG.info('批次续跑已提交：name=%s job=%d', name, job_id)
    return {'batch': get_batch(name), 'job_id': job_id}


def score_batch(name) -> dict:
    """重新评分（BAT-06）：提交 score 任务，复用 judgments.jsonl 缓存；执行结果保留。"""
    row = _fetch_row(name)
    if row['status'] in ACTIVE_STATUSES:
        raise ConflictError(f'批次「{name}」正在执行或评分中，不能重新评分')
    if _active_job(name) is not None:
        raise ConflictError(f'批次「{name}」还有排队或执行中的任务，不能重新评分')
    if not _has_runs(name) or not (RUNS_ROOT / name / 'batch.json').exists():
        raise ConflictError(f'批次「{name}」没有可评分的执行记录（runs.jsonl / batch.json 缺失）')
    job_id = _submit_score(row)
    _update_batch(name, status='scoring', ended_at=None,
                  message=f'已提交评分任务 #{job_id}（复用评分缓存，不重复调用评分模型）')
    _append_log(name, f'已提交重新评分任务 #{job_id}（复用 judgments.jsonl 缓存）')
    LOG.info('批次重新评分已提交：name=%s job=%d', name, job_id)
    return {'batch': get_batch(name), 'job_id': job_id}


def delete_batch(name) -> dict:
    """删除批次记录与结果目录（用于验收清理）。

    执行中的批次不能删除；删除后列表与文件均移除。内部辅助函数，本步未暴露 HTTP 接口。
    """
    row = _batch_row(name)
    if row is not None and row['status'] in ACTIVE_STATUSES:
        raise ConflictError(f'批次「{name}」正在执行中，先停止再删除')
    directory = RUNS_ROOT / name
    files_existed = directory.exists()
    with store.transaction() as conn:
        conn.execute('DELETE FROM jobs WHERE target = ?', (name,))
        conn.execute('DELETE FROM batches WHERE name = ?', (name,))
    if files_existed:
        shutil.rmtree(directory, ignore_errors=True)
    _remove_log(name)
    LOG.info('删除批次：name=%s（记录存在=%s，目录存在=%s）', name, row is not None, files_existed)
    return {'batch': name, 'deleted_row': row is not None, 'deleted_files': files_existed}


# 批次服务加载时注册任务事件监听：批次表同步、自动评分、重启恢复映射都由 jobs 事件驱动。
jobs.add_listener(_on_job_event)


__all__ = [
    'ACTIVE_STATUSES',
    'BATCH_STATUSES',
    'BatchError',
    'ConflictError',
    'LOG_DIR',
    'MODES',
    'NotFoundError',
    'RESUMABLE_STATUSES',
    'STATUS_LABELS',
    'ValidationError',
    'cancel_batch',
    'check_batch_request',
    'create_batch',
    'dataset_context',
    'dataset_versions',
    'delete_batch',
    'get_batch',
    'list_batches',
    'reconcile',
    'resume_batch',
    'run_precheck',
    'score_batch',
    'stop_batch',
]

"""被测环境服务层。

职责：
  * list / get / create / update / delete 被测环境；校验名称唯一且非空（≤64）、
    接口地址为 http(s)、每分钟提问上限为 1–1000 的整数、Key 必填（更新时留空表示不改）；
  * Key 在平台存储中保存原值（SQLite 文件权限由 store 收紧为 600），
    但本模块对外返回的每一份数据（API 响应、页面、日志）都只含掩码（前 3 位 + … + 后 4 位）；
  * check(id)：用登记 Key 读取被测系统 GET /v1/status（超时 10s），逐项检查
    账号角色是否为 admin/developer、数据范围是否全市、各模型环节是否可用、
    法规切块版本是否与当前冻结语料一致，并计算配置指纹 sha256；
    网络/HTTP 错误转成可读原因写入结构化结果，不抛 500；
  * ENV-03：存在排队/执行中批次（batches.environment_id 且状态属于 active 集合）或
    排队/执行中的 run 任务（jobs.params.environment 指向该环境）时，update/delete 抛冲突。

安全：日志不记录 Key、请求头与业务正文；检查错误信息只包含网络原因与被测系统返回的错误码/消息。
"""
from __future__ import annotations

import json
import logging
import socket
import sqlite3
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from evalkit import common

from . import store

LOG = logging.getLogger('evalweb.environments')

# 校验边界（note 上限为页面可读性的工程约束）
NAME_MAX = 64
NOTE_MAX = 500
BASE_URL_MAX = 500
API_KEY_MAX = 512
RATE_MIN = 1
RATE_MAX = 1000

# 连通性检查
CHECK_TIMEOUT_S = 10.0
CHECK_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
ROLE_REQUIRED = ('admin', 'developer')
MODEL_ROUTE_LABELS = {
    'intent': '意图识别',
    'routing': '问题路由',
    'sql_slots': 'SQL 参数抽取',
    'rag_answer': '法规答案生成',
    'compose': '结果合成',
}

# ENV-03：这些状态视为“排队或执行中”，引用到环境时禁止修改/删除。
# scoring 是批次执行完、评分中的状态，仍占用该环境对应的评测结果，按活跃处理。
ACTIVE_BATCH_STATUSES = ('queued', 'running', 'scoring')
ACTIVE_JOB_STATUSES = ('queued', 'running')


# ------------------------------------------------------------------ errors
class EnvironmentError(RuntimeError):
    """环境服务可预期的业务错误：API 层据此映射 400 / 404 / 409。"""

    status = 400
    code = 'validation_error'

    def __init__(self, message):
        super().__init__(message)


class ValidationError(EnvironmentError):
    """入参校验失败（HTTP 400）。"""

    status = 400
    code = 'validation_error'


class NotFoundError(EnvironmentError):
    """环境不存在（HTTP 404）。"""

    status = 404
    code = 'not_found'


class ConflictError(EnvironmentError):
    """存在排队/执行中引用，禁止修改或删除（HTTP 409）。"""

    status = 409
    code = 'environment_in_use'


class _CheckFailure(Exception):
    """连通性检查过程中可预期的失败：转成结构化检查结果，不向上抛。"""

    def __init__(self, message, http_status=None):
        super().__init__(message)
        self.message = message
        self.http_status = http_status


# ------------------------------------------------------------------ key masking / serialization
def mask_key(raw) -> str:
    """Key 掩码：保留前 3 与后 4 位，中间用 … 替代；缺失或极短 Key 只显示 …/末两位。

    掩码不可还原为原 Key；所有 API 响应、页面与日志都只能使用该函数的结果。
    """
    key = raw.strip() if isinstance(raw, str) else ''
    if not key:
        return ''
    if len(key) <= 8:
        return '…' + key[-2:] if len(key) > 2 else '…'
    return key[:3] + '…' + key[-4:]


def _parse_last_check(raw):
    """last_check 列是检查结果 JSON；损坏时按无结果处理，不抛异常。"""
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        LOG.warning('环境 last_check 不是合法 JSON，忽略该列内容')
        return None
    return value if isinstance(value, dict) else None


def _to_public(row, *, locked_reason=None) -> dict:
    """数据库行 → 对外结构：Key 只以掩码出现。"""
    row = dict(row)
    return {
        'id': int(row['id']),
        'name': row['name'],
        'base_url': row['base_url'],
        'api_key_mask': mask_key(row.get('api_key')),
        'rate_per_min': int(row['rate_per_min']),
        'note': row.get('note') or '',
        'last_check': _parse_last_check(row.get('last_check')),
        'created_at': row.get('created_at'),
        'updated_at': row.get('updated_at'),
        'locked': bool(locked_reason),
        'locked_reason': locked_reason or None,
    }


# ------------------------------------------------------------------ validation
def _validate_name(value) -> str:
    if not isinstance(value, str):
        raise ValidationError('环境名称必须是字符串')
    name = value.strip()
    if not name:
        raise ValidationError('环境名称不能为空')
    if len(name) > NAME_MAX:
        raise ValidationError(f'环境名称最长 {NAME_MAX} 个字符（当前 {len(name)}）')
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValidationError('环境名称不能包含换行或控制字符')
    return name


def _validate_base_url(value) -> str:
    if not isinstance(value, str):
        raise ValidationError('接口地址必须是字符串')
    url = value.strip()
    if not url:
        raise ValidationError('接口地址不能为空')
    if len(url) > BASE_URL_MAX:
        raise ValidationError(f'接口地址最长 {BASE_URL_MAX} 个字符')
    if any(char.isspace() for char in url):
        raise ValidationError('接口地址不能包含空白字符')
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise ValidationError(f'接口地址格式不正确：{exc}') from None
    if parts.scheme not in ('http', 'https'):
        raise ValidationError('接口地址必须以 http:// 或 https:// 开头')
    if not parts.netloc:
        raise ValidationError('接口地址缺少主机名')
    if parts.username or parts.password:
        raise ValidationError('接口地址不能包含账号或口令')
    if parts.query or parts.fragment:
        raise ValidationError('接口地址不能包含查询串或锚点')
    return url.rstrip('/')


def _validate_rate(value) -> int:
    if isinstance(value, bool):
        raise ValidationError('每分钟上限必须是 1–1000 的整数')
    if isinstance(value, int):
        rate = value
    elif isinstance(value, str) and value.strip().isdigit():
        rate = int(value.strip())
    else:
        raise ValidationError('每分钟上限必须是 1–1000 的整数')
    if not RATE_MIN <= rate <= RATE_MAX:
        raise ValidationError(f'每分钟上限必须在 {RATE_MIN}–{RATE_MAX} 之间')
    return rate


def _validate_note(value) -> str:
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ValidationError('备注必须是字符串')
    note = value.strip()
    if len(note) > NOTE_MAX:
        raise ValidationError(f'备注最长 {NOTE_MAX} 个字符（当前 {len(note)}）')
    return note


def _validate_api_key(value, *, required: bool):
    """返回规范化 Key；required=False 且未提供时返回 None（更新时表示不修改）。

    错误信息不回显 Key 本身；Key 将被放入 Authorization 头，因此拒绝空白/控制字符。
    """
    if value is None:
        if required:
            raise ValidationError('评测账号 Key 不能为空')
        return None
    if not isinstance(value, str):
        raise ValidationError('评测账号 Key 必须是字符串')
    key = value.strip()
    if not key:
        if required:
            raise ValidationError('评测账号 Key 不能为空')
        return None
    if len(key) > API_KEY_MAX:
        raise ValidationError(f'评测账号 Key 过长（上限 {API_KEY_MAX} 个字符）')
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in key):
        raise ValidationError('评测账号 Key 不能包含空白或控制字符')
    return key


def _validate_payload(data, *, mode: str, current=None) -> dict:
    """把请求体规范化为完整字段；create 要求全部必填，update 缺省字段沿用当前值。"""
    if not isinstance(data, dict):
        raise ValidationError('请求体必须是 JSON 对象')
    current = current or {}
    if mode == 'create':
        name_source = data.get('name')
        url_source = data.get('base_url')
        rate_source = data.get('rate_per_min')
        note_source = data.get('note')
        api_key = _validate_api_key(data.get('api_key'), required=True)
    else:
        name_source = data.get('name', current.get('name'))
        url_source = data.get('base_url', current.get('base_url'))
        rate_source = data.get('rate_per_min', current.get('rate_per_min'))
        note_source = data.get('note', current.get('note'))
        api_key = _validate_api_key(data.get('api_key'), required=False)
    return {
        'name': _validate_name(name_source),
        'base_url': _validate_base_url(url_source),
        'rate_per_min': _validate_rate(rate_source),
        'note': _validate_note(note_source),
        'api_key': api_key,
    }


# ------------------------------------------------------------------ ENV-03 references
def _normalized_base_url(value) -> str:
    return value.strip().rstrip('/') if isinstance(value, str) else ''


def _matches_environment(environment_param, row) -> bool:
    """run 任务的 environment 参数是否指向该环境（支持 id 或 base_url）。"""
    if not isinstance(environment_param, dict):
        return False
    raw_id = environment_param.get('id', environment_param.get('environment_id'))
    if raw_id is not None:
        try:
            if int(raw_id) == int(row['id']):
                return True
        except (TypeError, ValueError):
            pass
    base_url = environment_param.get('base_url')
    return bool(_normalized_base_url(base_url)) and _normalized_base_url(base_url) == _normalized_base_url(row['base_url'])


def _active_references(conn):
    """当前活跃引用：{environment_id: [批次名]} 与 [(job_id, environment 参数)]。

    只读取，不写日志；jobs.params 可能含 Key，因此只在内存中解析比对。
    """
    batch_map: dict[int, list[str]] = {}
    placeholders = ', '.join('?' for _ in ACTIVE_BATCH_STATUSES)
    rows = conn.execute(
        f'SELECT environment_id, name FROM batches '
        f'WHERE environment_id IS NOT NULL AND status IN ({placeholders}) ORDER BY name',
        tuple(ACTIVE_BATCH_STATUSES)).fetchall()
    for row in rows:
        try:
            environment_id = int(row['environment_id'])
        except (TypeError, ValueError):
            continue
        batch_map.setdefault(environment_id, []).append(row['name'])
    job_placeholders = ', '.join('?' for _ in ACTIVE_JOB_STATUSES)
    job_refs = []
    for job in conn.execute(
            f"SELECT id, params FROM jobs WHERE kind = 'run' AND status IN ({job_placeholders}) ORDER BY id",
            tuple(ACTIVE_JOB_STATUSES)).fetchall():
        try:
            params = json.loads(job['params'] or '{}')
        except (TypeError, ValueError):
            continue
        environment_param = params.get('environment') if isinstance(params, dict) else None
        if environment_param is not None:
            job_refs.append((int(job['id']), environment_param))
    return batch_map, job_refs


def _locked_reason(row, batch_map, job_refs) -> str | None:
    """该环境被活跃引用时的可读原因；无活跃引用返回 None。"""
    environment_id = int(row['id'])
    parts = []
    batch_names = batch_map.get(environment_id) or []
    if batch_names:
        parts.append('存在排队或执行中的批次：' + '、'.join(batch_names))
    job_ids = [job_id for job_id, environment_param in job_refs
               if _matches_environment(environment_param, row)]
    if job_ids:
        parts.append('存在排队或执行中的评测任务：' + '、'.join(f'#{job_id}' for job_id in job_ids))
    return '；'.join(parts) or None


def _fetch_row(conn, environment_id) -> dict:
    row = conn.execute('SELECT * FROM environments WHERE id = ?', (environment_id,)).fetchone()
    if row is None:
        raise NotFoundError(f'被测环境不存在：{environment_id}')
    return dict(row)


def _coerce_id(value) -> int:
    if isinstance(value, bool):
        raise NotFoundError(f'被测环境不存在：{value}')
    try:
        environment_id = int(value)
    except (TypeError, ValueError):
        raise NotFoundError(f'被测环境不存在：{value}') from None
    if environment_id <= 0:
        raise NotFoundError(f'被测环境不存在：{value}')
    return environment_id


def _ensure_unique_name(conn, name, *, exclude_id=None):
    if exclude_id is None:
        row = conn.execute('SELECT id FROM environments WHERE name = ?', (name,)).fetchone()
    else:
        row = conn.execute('SELECT id FROM environments WHERE name = ? AND id <> ?',
                           (name, exclude_id)).fetchone()
    if row is not None:
        raise ValidationError(f'环境名称已存在：{name}')


# ------------------------------------------------------------------ CRUD
def list_environments() -> list[dict]:
    """环境列表（按登记顺序），每个环境带锁定状态；Key 只返回掩码。"""
    with store.connect() as conn:
        rows = [dict(row) for row in conn.execute('SELECT * FROM environments ORDER BY id').fetchall()]
        batch_map, job_refs = _active_references(conn)
    return [_to_public(row, locked_reason=_locked_reason(row, batch_map, job_refs)) for row in rows]


def get_environment(environment_id) -> dict:
    """单个环境（对外结构）；不存在抛 NotFoundError。"""
    environment_id = _coerce_id(environment_id)
    with store.connect() as conn:
        row = _fetch_row(conn, environment_id)
        batch_map, job_refs = _active_references(conn)
    return _to_public(row, locked_reason=_locked_reason(row, batch_map, job_refs))


def runtime_connection(environment_id) -> dict:
    """执行批次用的连接参数（含原值 Key）：只在服务端进程内传给 engine.run_batch。

    发起批次时使用；返回的 api_key 禁止写入 API 响应、页面、日志或批次快照中可见的位置。
    """
    environment_id = _coerce_id(environment_id)
    with store.connect() as conn:
        row = _fetch_row(conn, environment_id)
    return {
        'id': int(row['id']),
        'name': row['name'],
        'base_url': row['base_url'],
        'api_key': row['api_key'],
        'rate_per_min': int(row['rate_per_min']),
    }


def create_environment(data) -> dict:
    """登记环境；名称重复、字段非法抛 ValidationError。返回对外结构（Key 掩码）。"""
    values = _validate_payload(data, mode='create')
    try:
        with store.transaction() as conn:
            _ensure_unique_name(conn, values['name'])
            now = store.now_iso()
            cursor = conn.execute(
                'INSERT INTO environments (name, base_url, api_key, rate_per_min, note, last_check, '
                'created_at, updated_at) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)',
                (values['name'], values['base_url'], values['api_key'], values['rate_per_min'],
                 values['note'], now, now))
            row = dict(conn.execute('SELECT * FROM environments WHERE id = ?',
                                    (int(cursor.lastrowid),)).fetchone())
    except sqlite3.IntegrityError:
        raise ValidationError(f'环境名称已存在：{values["name"]}') from None
    LOG.info('登记被测环境：id=%d name=%s base_url=%s', row['id'], row['name'], row['base_url'])
    return _to_public(row)


def update_environment(environment_id, data) -> dict:
    """修改环境（留空 api_key 表示不修改）；存在活跃引用或字段非法抛对应错误。"""
    environment_id = _coerce_id(environment_id)
    try:
        with store.transaction() as conn:
            current = _fetch_row(conn, environment_id)
            batch_map, job_refs = _active_references(conn)
            reason = _locked_reason(current, batch_map, job_refs)
            if reason:
                raise ConflictError(f'环境「{current["name"]}」不能修改：{reason}')
            values = _validate_payload(data, mode='update', current=current)
            if values['name'] != current['name']:
                _ensure_unique_name(conn, values['name'], exclude_id=environment_id)
            api_key = values['api_key'] if values['api_key'] is not None else current['api_key']
            conn.execute(
                'UPDATE environments SET name = ?, base_url = ?, api_key = ?, rate_per_min = ?, '
                'note = ?, updated_at = ? WHERE id = ?',
                (values['name'], values['base_url'], api_key, values['rate_per_min'],
                 values['note'], store.now_iso(), environment_id))
            row = _fetch_row(conn, environment_id)
    except sqlite3.IntegrityError:
        raise ValidationError('环境名称已存在') from None
    LOG.info('修改被测环境：id=%d name=%s base_url=%s', row['id'], row['name'], row['base_url'])
    return _to_public(row)


def delete_environment(environment_id) -> dict:
    """删除环境；存在活跃引用抛 ConflictError。返回被删除对象的最小信息。"""
    environment_id = _coerce_id(environment_id)
    with store.transaction() as conn:
        current = _fetch_row(conn, environment_id)
        batch_map, job_refs = _active_references(conn)
        reason = _locked_reason(current, batch_map, job_refs)
        if reason:
            raise ConflictError(f'环境「{current["name"]}」不能删除：{reason}')
        conn.execute('DELETE FROM environments WHERE id = ?', (environment_id,))
    LOG.info('删除被测环境：id=%d name=%s base_url=%s', current['id'], current['name'], current['base_url'])
    return {'id': int(current['id']), 'name': current['name'], 'base_url': current['base_url']}


# ------------------------------------------------------------------ connectivity check
def _reason_text(reason) -> str:
    """网络异常原因 → 可读文本（不包含请求头/Key）。"""
    if isinstance(reason, ConnectionRefusedError):
        return '连接被拒绝（被测系统未启动或端口未监听）'
    if isinstance(reason, socket.gaierror):
        return f'域名解析失败：{reason}'
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return '请求超时'
    if isinstance(reason, BaseException):
        return f'{type(reason).__name__}: {reason}'
    return str(reason)


def _http_error_detail(status_code, raw_body) -> str:
    """HTTP 错误 → 可读原因：优先使用被测系统返回的错误结构，不回显原始正文。"""
    detail = f'HTTP {status_code}'
    message = ''
    code = ''
    if raw_body:
        try:
            payload = json.loads(raw_body.decode('utf-8', 'replace'))
        except (TypeError, ValueError):
            payload = None
        error = payload.get('error') if isinstance(payload, dict) else None
        if isinstance(error, dict):
            code = str(error.get('code') or '').strip()
            message = str(error.get('message') or '').strip()
        elif isinstance(error, str):
            message = error.strip()
    message = ' '.join(message.split())[:200]
    code = code[:60]
    if code or message:
        detail += '（' + '：'.join(part for part in (code, message) if part) + '）'
    if status_code in (401, 403):
        detail += '：评测账号 Key 无效或权限不足'
    return detail


def _read_http_error_body(exc) -> bytes:
    try:
        return exc.read(4096) or b''
    except (OSError, ValueError):
        return b''


def _fetch_status(url, api_key):
    """GET {base}/v1/status（Bearer Key，10s 超时）；成功返回 (payload, http_status)。"""
    request = urllib.request.Request(
        url, method='GET',
        headers={'Authorization': 'Bearer ' + api_key, 'Accept': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=CHECK_TIMEOUT_S) as response:
            http_status = int(response.status)
            raw_body = response.read(CHECK_MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise _CheckFailure(_http_error_detail(exc.code, _read_http_error_body(exc)),
                            http_status=exc.code) from None
    except urllib.error.URLError as exc:
        raise _CheckFailure('无法连接被测系统：' + _reason_text(exc.reason)) from None
    except (TimeoutError, socket.timeout):
        raise _CheckFailure(f'请求超时：超过 {int(CHECK_TIMEOUT_S)} 秒未收到响应') from None
    except OSError as exc:
        raise _CheckFailure('无法连接被测系统：' + _reason_text(exc)) from None
    if http_status != 200:
        raise _CheckFailure(f'接口返回 HTTP {http_status}（期望 200）', http_status=http_status)
    if len(raw_body) > CHECK_MAX_RESPONSE_BYTES:
        raise _CheckFailure('接口响应过大，无法解析 /v1/status')
    try:
        payload = json.loads(raw_body.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise _CheckFailure('接口返回内容不是合法的 JSON（期望 /v1/status 的 JSON 响应）') from None
    if not isinstance(payload, dict):
        raise _CheckFailure('接口返回的 JSON 不是对象（期望 /v1/status 的 JSON 响应）')
    return payload, http_status


def _check_item(key, label, ok, detail) -> dict:
    return {'key': key, 'label': label, 'ok': bool(ok), 'detail': detail}


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _build_check_result(payload, *, checked_at, duration_ms) -> dict:
    """把 /v1/status 响应转换成逐项检查结果（字段与命令行 check_system 的口径一致）。"""
    items = []
    service = payload.get('service') if isinstance(payload.get('service'), str) else None
    service_detail = f'GET /v1/status 200，耗时 {duration_ms} ms'
    if service:
        service_detail += f'（{service}）'
    items.append(_check_item('service', '服务可访问', True, service_detail))

    tenant = _as_dict(payload.get('tenant'))
    role = tenant.get('role')
    if not tenant:
        items.append(_check_item('role', '评测账号角色', False,
                                 '响应缺少 tenant 信息，无法确认评测账号角色'))
    else:
        role_ok = role in ROLE_REQUIRED
        role_detail = (f'角色 {role}' if role_ok
                       else f'账号角色为 {role}：需要 admin 或 developer 才能读取运行轨迹')
        items.append(_check_item('role', '评测账号角色', role_ok, role_detail))

    data_scope = _as_dict(tenant.get('data_scope')) if tenant else {}
    if not data_scope:
        items.append(_check_item('scope', '数据范围', False,
                                 '响应缺少 tenant.data_scope，无法确认评测账号数据范围'))
    else:
        unrestricted = data_scope.get('unrestricted') is True
        if unrestricted:
            scope_detail = '全市（不限区县）'
        else:
            counties = data_scope.get('counties')
            county_text = '、'.join(str(item) for item in counties) if isinstance(counties, list) else str(counties or '')
            scope_detail = (f'仅限区县：{county_text or "（未返回区县列表）"}；'
                            '标准结果按全市计算，需使用全市范围的账号')
        items.append(_check_item('scope', '数据范围', unrestricted, scope_detail))

    models = _as_dict(payload.get('models'))
    routes = _as_dict(models.get('routes'))
    if not routes:
        items.append(_check_item('models', '模型环节', False,
                                 '响应缺少 models.routes，无法确认模型环节可用性'))
    else:
        unavailable = [name for name, route in routes.items()
                       if not (_as_dict(route).get('available') is True)]
        models_ok = not unavailable
        if models_ok:
            models_detail = f'{len(routes)} / {len(routes)} 可用'
        else:
            labels = [f'{MODEL_ROUTE_LABELS.get(name, name)}（{name}）' for name in unavailable]
            models_detail = (f'{len(routes) - len(unavailable)} / {len(routes)} 可用，'
                             '未配置：' + '、'.join(labels))
        items.append(_check_item('models', '模型环节', models_ok, models_detail))

    expected_sha, chunk_count, manifest_error = None, None, ''
    try:
        manifest, _cases = common.load_frozen()
        corpus = _as_dict(manifest.get('corpus'))
        expected_sha = corpus.get('chunks_sha256')
        chunk_count = corpus.get('chunk_count')
    except Exception as exc:  # noqa: BLE001 - 冻结清单缺失/损坏时给出明确提示，不让检查失败
        manifest_error = f'{type(exc).__name__}: {exc}'
    actual_sha = _as_dict(_as_dict(payload.get('rag')).get('index_versions')).get('chunks')
    if expected_sha is None:
        items.append(_check_item('corpus', '法规切块版本', False,
                                 '无法读取当前冻结清单：' + (manifest_error or 'manifest.json 缺少 corpus.chunks_sha256')))
    elif not isinstance(actual_sha, str) or not actual_sha:
        items.append(_check_item('corpus', '法规切块版本', False,
                                 '响应缺少 rag.index_versions.chunks，无法确认法规切块版本'))
    elif actual_sha != expected_sha:
        items.append(_check_item(
            'corpus', '法规切块版本', False,
            f'与当前冻结语料不一致：被测系统 {actual_sha[:12]}… ≠ 冻结 {expected_sha[:12]}…'))
    else:
        suffix = f'（{chunk_count} 块）' if chunk_count else ''
        items.append(_check_item('corpus', '法规切块版本', True,
                                 f'与当前冻结一致{suffix} — {actual_sha[:12]}…'))

    fingerprint = None
    try:
        fingerprint = common.system_fingerprint(payload).get('sha256')
    except Exception:  # noqa: BLE001 - 指纹计算失败按未通过处理
        fingerprint = None
    if fingerprint:
        items.append(_check_item('fingerprint', '配置指纹', True, fingerprint))
    else:
        items.append(_check_item('fingerprint', '配置指纹', False,
                                 '无法计算配置指纹（/v1/status 响应缺少必要字段）'))

    failed = [item['label'] for item in items if not item['ok']]
    ok = not failed
    return {
        'ok': ok,
        'checked_at': checked_at,
        'duration_ms': duration_ms,
        'http_status': 200,
        'service': service,
        'role': role,
        'data_scope': data_scope or None,
        'fingerprint': fingerprint,
        'corpus': {
            'expected_sha256': expected_sha,
            'actual_sha256': actual_sha if isinstance(actual_sha, str) else None,
            'chunk_count': chunk_count,
            'match': bool(expected_sha and actual_sha and expected_sha == actual_sha),
        },
        'items': items,
        'summary': '检查通过' if ok else '未通过：' + '、'.join(failed),
        'error': None,
    }


def _failed_check_result(message, *, checked_at, duration_ms, http_status=None) -> dict:
    """网络/HTTP/解析失败时的结构化结果：可读原因，ok=False，不抛异常。"""
    return {
        'ok': False,
        'checked_at': checked_at,
        'duration_ms': duration_ms,
        'http_status': http_status,
        'service': None,
        'role': None,
        'data_scope': None,
        'fingerprint': None,
        'corpus': None,
        'items': [_check_item('service', '服务可访问', False, message)],
        'summary': '未通过：服务可访问',
        'error': message,
    }


def check_environment(environment_id) -> dict:
    """执行连通性检查并写入 last_check；返回 {'environment', 'check'}。

    网络与 HTTP 错误不会抛 500：结果里带可读原因。环境不存在抛 NotFoundError。
    """
    environment_id = _coerce_id(environment_id)
    with store.connect() as conn:
        row = _fetch_row(conn, environment_id)
    base_url = row['base_url'].rstrip('/')
    url = base_url + '/v1/status'
    started = time.perf_counter()
    checked_at = store.now_iso()
    try:
        payload, _http_status = _fetch_status(url, row['api_key'])
    except _CheckFailure as exc:
        duration_ms = round((time.perf_counter() - started) * 1000)
        result = _failed_check_result(exc.message, checked_at=checked_at, duration_ms=duration_ms,
                                      http_status=exc.http_status)
        LOG.info('连通性检查未通过：id=%d 原因=%s', environment_id, result['summary'])
    else:
        duration_ms = round((time.perf_counter() - started) * 1000)
        result = _build_check_result(payload, checked_at=checked_at, duration_ms=duration_ms)
        if result['ok']:
            LOG.info('连通性检查通过：id=%d 耗时=%dms 指纹=%s',
                     environment_id, duration_ms, result['fingerprint'][:12])
        else:
            LOG.info('连通性检查未通过：id=%d 原因=%s', environment_id, result['summary'])
    with store.transaction() as conn:
        _fetch_row(conn, environment_id)
        conn.execute('UPDATE environments SET last_check = ?, updated_at = ? WHERE id = ?',
                     (json.dumps(result, ensure_ascii=False), checked_at, environment_id))
        updated = _fetch_row(conn, environment_id)
        batch_map, job_refs = _active_references(conn)
    return {
        'environment': _to_public(updated, locked_reason=_locked_reason(updated, batch_map, job_refs)),
        'check': result,
    }


__all__ = [
    'ACTIVE_BATCH_STATUSES',
    'ACTIVE_JOB_STATUSES',
    'CHECK_TIMEOUT_S',
    'ConflictError',
    'EnvironmentError',
    'NotFoundError',
    'ValidationError',
    'check_environment',
    'create_environment',
    'delete_environment',
    'get_environment',
    'list_environments',
    'mask_key',
    'runtime_connection',
    'update_environment',
]

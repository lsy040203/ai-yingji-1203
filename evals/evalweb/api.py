"""平台 API 与页面路由。

路由（本版无账号与权限；写接口统一要求 X-Evalweb 头并校验 Origin/Referer 与 Host 一致）：
    GET /api/health                 健康检查：服务 / 数据库 / 评测引擎 / 任务 worker
    GET /api/environments           被测环境列表（Key 只返回掩码）
    POST /api/environments          登记被测环境（JSON body）
    PUT /api/environments/{id}      修改被测环境（JSON body；api_key 留空表示不改）
    DELETE /api/environments/{id}   删除被测环境
    POST /api/environments/{id}/check  连通性检查（读取 /v1/status，10s 超时）
    GET /api/batches                批次列表（?dataset_version= 过滤）
    POST /api/batches               发起批次（同步前置检查；拒绝时创建 refused 批次行并逐条返回原因）
    POST /api/batches/precheck      仅执行前置检查（不创建批次）
    GET /api/results                结果首页数据（按评测集版本分组，?version= 过滤）
    GET /api/compare                批次对比（?batches=a,b,c，2–6 个；未知批次 404）
    GET /api/compare/latest-formal  各环境最近一次正式批次（没有正式批次的环境标注「暂无正式批次」）
    GET /api/batches/{batch}/report 批次看板结构化数据（report.json + scores.jsonl；命令行批次同样可读）
    GET /api/batches/{batch}/cases/{case}  用例详情结构化数据（?repeat=，默认 1；命令行批次同样可读）
    GET /api/batches/{batch}/cases/{case}/trace  用例运行轨迹（?repeat=，默认 1；?turn=，默认 1）：
                                  逐轮步骤的输入 / 输出 / 摘要 / 白名单原始字段，未知批次 / 用例 / 轮次返回 404
    GET /api/batches/{batch}/reviews?sample=random|targeted|all  人工复核清单与进度（REV-01/REV-05）
    GET /api/batches/{batch}/reviews/{target_key}  人工复核详情（问题/此前对话/回答/证据/金标/评分理由/历史复核）
    POST /api/batches/{batch}/reviews  保存人工复核并自动重新评分
                                  （body: target_key / score 1–5 整数 / note ≤500 / reviewer ≤64）
    GET /api/batches/{batch}        批次详情（状态/进度/参数/检查结果/任务/最近 50 条日志）
    POST /api/batches/{batch}/stop      停止执行中的批次（当前用例后停，可续跑）
    POST /api/batches/{batch}/cancel    取消排队中的批次
    POST /api/batches/{batch}/resume    续跑（stopped / interrupted / failed）
    POST /api/batches/{batch}/score     重新评分（复用评分缓存）
    GET /api/dataset                评测集概览（版本/冻结时间/指纹/基准日/快照/切块/配额核对/就绪/冻结任务）
    GET /api/dataset/history        历史版本（按冻结时间倒序）
    GET /api/dataset/cases          用例浏览（?category=&subcategory=&q=&limit=&offset=；默认 25 条/页）
    GET /api/dataset/cases/{id}     用例详情（完整金标；未知用例 404）
    POST /api/dataset/freeze        提交冻结任务（有排队/执行中批次或任务时 409）
    未知 /api/*                     JSON 404
    GET /                           302 → /results
    GET /results                    结果首页（版本切换 + 批次列表 + 指标趋势，?version= 可直达）
    GET /batches/{batch}/dashboard  平台内批次看板（指标/分类型/混淆矩阵/满意度/时延/tokens/逐题明细）
    GET /batches/{batch}/cases/{case}  用例详情页（DSB-05/06：系统回答置顶、标准答案与要点、证据、评分理由、逐目标结果、运行轨迹）
    GET /batches/{batch}/reviews    人工复核清单页（随机 / 定向进度 + 可切换样本与全部 RAG 目标）
    GET /batches/{batch}/reviews/{target_key}  人工复核详情页（问题/对话/回答/证据/金标/评分理由、复核表单与历史复核）
    GET /batches/new                发起批次页（环境、模式、调试用例范围、参数、前置检查结果）
    GET /batches/{batch}            批次详情页（进度、参数、检查结果、日志、操作按钮）
    GET /dataset                    评测集概览页（概览卡片/配额核对/未就绪/历史版本/冻结操作）
    GET /dataset/cases              用例浏览页（类型/子类筛选、关键词搜索、分页）
    GET /dataset/cases/{id}         用例详情页（路由金标、SQL 参考查询与标准结果、RAG 证据组与答案要点）
    GET /compare                    批次对比页（选择器、可比性检查、指标与分类型并排；?batches= 可直达）
    GET /environments               被测环境页
    未知页面                        HTML 404

错误统一为 {"error": {"code", "message"}}：400 校验失败、403 写保护拦截（csrf_blocked）、
404 不存在、405 方法不允许、409 冲突（存在排队/执行中引用）、413 请求体过大（写接口上限 64KB）、
500 内部错误。

安全：服务由 server.py 绑定 127.0.0.1；所有响应带 nosniff / X-Frame-Options: DENY /
CSP / Cache-Control: no-store。页面 HTML 的内联样式与脚本使用每次响应生成的 CSP nonce。
写接口（/api/* 的 POST/PUT/PATCH/DELETE）必须携带 X-Evalweb: 1；若请求带 Origin/Referer，
其 host:port 还必须与请求 Host 一致，否则返回 403 csrf_blocked（见 check_csrf）。
GET/HEAD 不受影响。运行日志只记录来源地址、方法、路径、状态码与耗时，不记录请求头与请求体，
因此不会写入 Key。
"""
from __future__ import annotations

import importlib
import json
import logging
import re
import secrets
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from evalkit import common

from . import (batches, cases, compare, dataset, environments, jobs, platform_version, results, reviews,
               store, traces, ui)

LOG = logging.getLogger('evalweb.api')

PAGE_ROUTES = {path: key for key, _label, path in ui.NAV_ITEMS}
_ENGINE_PUBLIC_FUNCTIONS = ('freeze_dataset', 'run_batch', 'score_batch')
_JSON_BODY_LIMIT = 64 * 1024                      # 写接口 JSON body 上限
_WRITE_METHODS = ('POST', 'PUT', 'PATCH', 'DELETE')
_CSRF_HEADER = 'X-Evalweb'                        # 写接口防跨站请求头（页面 JS 统一携带）
_CSRF_VALUE = '1'
_ORIGIN_HEADERS = ('Origin', 'Referer')           # 带则校验来源 host:port 与请求 Host 一致
_DEFAULT_PORTS = {'http': 80, 'https': 443}
_ENVIRONMENT_ID_RE = re.compile(r'/api/environments/(\d+)$')
_ENVIRONMENT_CHECK_RE = re.compile(r'/api/environments/(\d+)/check$')
_BATCH_NAME_PATTERN = r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}'
_BATCH_DETAIL_RE = re.compile(rf'/api/batches/({_BATCH_NAME_PATTERN})$')
_BATCH_ACTION_RE = re.compile(rf'/api/batches/({_BATCH_NAME_PATTERN})/(stop|cancel|resume|score)$')
_BATCH_DETAIL_PAGE_RE = re.compile(rf'/batches/({_BATCH_NAME_PATTERN})$')
_BATCH_REPORT_RE = re.compile(rf'/api/batches/({_BATCH_NAME_PATTERN})/report$')
_BATCH_DASHBOARD_PAGE_RE = re.compile(rf'/batches/({_BATCH_NAME_PATTERN})/dashboard$')
_BATCH_CASE_PAGE_RE = re.compile(rf'/batches/({_BATCH_NAME_PATTERN})/cases/([^/]+)$')
_BATCH_CASE_API_RE = re.compile(rf'/api/batches/({_BATCH_NAME_PATTERN})/cases/([^/]+)$')
_BATCH_CASE_TRACE_API_RE = re.compile(rf'/api/batches/({_BATCH_NAME_PATTERN})/cases/([^/]+)/trace$')
_BATCH_REVIEWS_API_RE = re.compile(rf'/api/batches/({_BATCH_NAME_PATTERN})/reviews$')
_BATCH_REVIEW_API_RE = re.compile(rf'/api/batches/({_BATCH_NAME_PATTERN})/reviews/([^/]+)$')
_BATCH_REVIEWS_PAGE_RE = re.compile(rf'/batches/({_BATCH_NAME_PATTERN})/reviews$')
_BATCH_REVIEW_PAGE_RE = re.compile(rf'/batches/({_BATCH_NAME_PATTERN})/reviews/([^/]+)$')
_DATASET_CASE_API_RE = re.compile(r'/api/dataset/cases/([^/]+)$')
_DATASET_CASE_PAGE_RE = re.compile(r'/dataset/cases/([^/]+)$')

_BASE_CSP = "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"

# 所有响应统一携带（页面不加载外部资源、不缓存、不被内嵌）。
SECURITY_HEADERS = (
    ('X-Content-Type-Options', 'nosniff'),
    ('X-Frame-Options', 'DENY'),
    ('Referrer-Policy', 'no-referrer'),
    ('Cache-Control', 'no-store'),
)


def _new_nonce() -> str:
    """CSP nonce：十六进制，避免 base64 特殊字符在 CSP 中的兼容性问题。"""
    return secrets.token_hex(16)


def _csp(nonce: str | None = None) -> str:
    if not nonce:
        return _BASE_CSP
    return (
        f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
        "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )


class Response:
    """一次 HTTP 响应：状态码、正文、Content-Type 与安全响应头。"""

    __slots__ = ('status', 'body', 'content_type', 'csp', 'location', 'allow')

    def __init__(self, status, body=b'', content_type='application/json; charset=utf-8', *,
                 csp=None, location=None, allow=None):
        self.status = int(status)
        self.body = body if isinstance(body, bytes) else str(body).encode('utf-8')
        self.content_type = content_type
        self.csp = csp or _BASE_CSP
        self.location = location
        self.allow = allow

    def headers(self):
        headers = [('Content-Type', self.content_type), ('Content-Security-Policy', self.csp)]
        headers.extend(SECURITY_HEADERS)
        if self.location:
            headers.append(('Location', self.location))
        if self.allow:
            headers.append(('Allow', self.allow))
        return headers


# ------------------------------------------------------------------ responses
def _json(payload, status=200, *, allow=None) -> Response:
    body = json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8') + b'\n'
    return Response(status, body, 'application/json; charset=utf-8', allow=allow)


def _json_error(status, code, message, *, allow=None) -> Response:
    return _json({'error': {'code': code, 'message': message}}, status=status, allow=allow)


def _html(markup, status=200, nonce=None, *, allow=None) -> Response:
    return Response(status, markup.encode('utf-8'), 'text/html; charset=utf-8',
                    csp=_csp(nonce), allow=allow)


def _html_error(status, title, message, *, allow=None) -> Response:
    nonce = _new_nonce()
    return _html(ui.render_error_page(status, title, message, nonce=nonce), status, nonce, allow=allow)


def _method_not_allowed(path, *, is_api, allow='GET, HEAD') -> Response:
    if is_api:
        return _json_error(405, 'method_not_allowed', f'该接口不支持该方法：{path}', allow=allow)
    return _html_error(405, '方法不允许', f'该页面只支持 GET/HEAD：{path}', allow=allow)


# ------------------------------------------------------------------ health
def _engine_health() -> tuple[bool, str]:
    """评测引擎检查：能导入 evalkit.engine 且三个公开函数可用。"""
    try:
        module = importlib.import_module('evalkit.engine')
    except Exception as exc:  # noqa: BLE001 - 健康检查要报告任何导入失败
        return False, f'{type(exc).__name__}: {exc}'
    missing = [name for name in _ENGINE_PUBLIC_FUNCTIONS if not callable(getattr(module, name, None))]
    if missing:
        return False, '缺少公开函数：' + '、'.join(missing)
    return True, 'ok'


def _worker_health() -> dict:
    """任务队列 worker 状态（只做附加信息，不影响健康检查的总体 ok 判定）。"""
    try:
        return jobs.worker_status()
    except Exception as exc:  # noqa: BLE001 - 健康检查要报告任何异常
        return {'running_job_id': None, 'running': False, 'queued': None,
                'thread_alive': False, 'counts': {}, 'error': f'{type(exc).__name__}: {exc}'}


def health_payload() -> tuple[dict, int]:
    db_health = store.health()
    engine_ok, engine_detail = _engine_health()
    ok = bool(db_health.get('ok')) and engine_ok
    payload = {
        'ok': ok,
        'version': platform_version(),
        'db': 'ok' if db_health.get('ok') else (db_health.get('detail') or 'error'),
        'engine': 'ok' if engine_ok else engine_detail,
        'schema_version': db_health.get('schema_version'),
        'worker': _worker_health(),
        'time': common.now_iso(),
    }
    return payload, (200 if ok else 503)


# ------------------------------------------------------------------ environments api
def _parse_json_body(body) -> dict:
    """解析写接口 JSON body；不合法时抛 ValidationError（→ 400），错误信息不回显请求体。"""
    if not body:
        raise environments.ValidationError('请求体为空：需要 JSON 对象')
    try:
        text = body.decode('utf-8')
    except UnicodeDecodeError:
        raise environments.ValidationError('请求体不是合法的 UTF-8 文本') from None
    try:
        data = json.loads(text)
    except ValueError as exc:
        line = getattr(exc, 'lineno', None)
        position = f'（第 {line} 行）' if line else ''
        raise environments.ValidationError(f'请求体不是合法的 JSON{position}') from None
    if not isinstance(data, dict):
        raise environments.ValidationError('请求体必须是 JSON 对象')
    return data


def _environment_error_response(exc: environments.EnvironmentError) -> Response:
    return _json_error(exc.status, exc.code, str(exc))


def _dispatch_environments_api(method, path, body) -> Response:
    """被测环境 JSON 接口：GET/POST /api/environments、PUT/DELETE /{id}、POST /{id}/check。"""
    if path == '/api/environments':
        if method in ('GET', 'HEAD'):
            items = environments.list_environments()
            return _json({'environments': items, 'count': len(items)})
        if method == 'POST':
            try:
                environment = environments.create_environment(_parse_json_body(body))
            except environments.EnvironmentError as exc:
                return _environment_error_response(exc)
            return _json({'environment': environment}, status=201)
        return _method_not_allowed(path, is_api=True, allow='GET, HEAD, POST')

    match = _ENVIRONMENT_CHECK_RE.fullmatch(path)
    if match is not None:
        if method != 'POST':
            return _method_not_allowed(path, is_api=True, allow='POST')
        try:
            result = environments.check_environment(int(match.group(1)))
        except environments.EnvironmentError as exc:
            return _environment_error_response(exc)
        return _json(result)

    match = _ENVIRONMENT_ID_RE.fullmatch(path)
    if match is not None:
        environment_id = int(match.group(1))
        if method == 'PUT':
            try:
                environment = environments.update_environment(environment_id, _parse_json_body(body))
            except environments.EnvironmentError as exc:
                return _environment_error_response(exc)
            return _json({'environment': environment})
        if method == 'DELETE':
            try:
                deleted = environments.delete_environment(environment_id)
            except environments.EnvironmentError as exc:
                return _environment_error_response(exc)
            return _json({'deleted': deleted})
        return _method_not_allowed(path, is_api=True, allow='PUT, DELETE')

    return _json_error(404, 'not_found', f'接口不存在：{path}')


def _query_params(raw_path) -> dict:
    """请求查询串 → 字典（同名字段取最后一个值）。"""
    split = urlsplit(raw_path or '/')
    return {key: values[-1] for key, values in parse_qs(split.query, keep_blank_values=False).items() if values}


def _batch_error_response(exc) -> Response:
    """批次/环境服务错误 → 统一 JSON 错误结构。"""
    return _json_error(getattr(exc, 'status', 400), getattr(exc, 'code', 'validation_error'), str(exc))


def _dispatch_batches_api(method, path, body, query) -> Response:
    """批次 JSON 接口：列表 / 发起 / 前置检查 / 详情 / 停止 / 取消 / 续跑 / 重新评分。"""
    if path == '/api/batches':
        if method in ('GET', 'HEAD'):
            version = query.get('dataset_version') or None
            data = batches.list_batches(dataset_version=version)
            return _json({'batches': data['items'], 'count': len(data['items']),
                          'total': data['total'],
                          'dataset_versions': batches.dataset_versions()})
        if method == 'POST':
            try:
                batch = batches.create_batch(_parse_json_body(body))
            except (batches.BatchError, environments.EnvironmentError) as exc:
                return _batch_error_response(exc)
            return _json({'batch': batch, 'check': batch.get('check') or {}}, status=201)
        return _method_not_allowed(path, is_api=True, allow='GET, HEAD, POST')

    if path == '/api/batches/precheck':
        if method != 'POST':
            return _method_not_allowed(path, is_api=True, allow='POST')
        try:
            check = batches.check_batch_request(_parse_json_body(body))
        except (batches.BatchError, environments.EnvironmentError) as exc:
            return _batch_error_response(exc)
        return _json({'check': check})

    match = _BATCH_REVIEWS_API_RE.fullmatch(path)
    if match is not None:
        name = match.group(1)
        if method in ('GET', 'HEAD'):
            try:
                data = reviews.list_reviews(name, sample=query.get('sample'))
            except reviews.ReviewError as exc:
                return _json_error(exc.status, exc.code, str(exc))
            return _json(data)
        if method == 'POST':
            try:
                data = reviews.create_review(name, _parse_json_body(body))
            except reviews.ReviewError as exc:
                return _json_error(exc.status, exc.code, str(exc))
            except environments.EnvironmentError as exc:
                return _environment_error_response(exc)
            return _json(data, status=201)
        return _method_not_allowed(path, is_api=True, allow='GET, HEAD, POST')

    match = _BATCH_REVIEW_API_RE.fullmatch(path)
    if match is not None:
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=True)
        try:
            data = reviews.review_detail(match.group(1), match.group(2))
        except reviews.ReviewError as exc:
            return _json_error(exc.status, exc.code, str(exc))
        return _json(data)

    match = _BATCH_ACTION_RE.fullmatch(path)
    if match is not None:
        name, action = match.group(1), match.group(2)
        if method != 'POST':
            return _method_not_allowed(path, is_api=True, allow='POST')
        handlers = {'stop': batches.stop_batch, 'cancel': batches.cancel_batch,
                    'resume': batches.resume_batch, 'score': batches.score_batch}
        try:
            result = handlers[action](name)
        except (batches.BatchError, environments.EnvironmentError) as exc:
            return _batch_error_response(exc)
        return _json(result)

    match = _BATCH_REPORT_RE.fullmatch(path)
    if match is not None:
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=True)
        try:
            data = results.batch_report(match.group(1))
        except results.ResultError as exc:
            return _json_error(exc.status, exc.code, str(exc))
        return _json(data)

    match = _BATCH_CASE_TRACE_API_RE.fullmatch(path)
    if match is not None:
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=True)
        try:
            data = traces.case_trace(match.group(1), match.group(2), repeat=query.get('repeat'),
                                     turn=query.get('turn'))
        except cases.CaseError as exc:
            return _json_error(exc.status, exc.code, str(exc))
        return _json(data)

    match = _BATCH_CASE_API_RE.fullmatch(path)
    if match is not None:
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=True)
        try:
            data = cases.case_detail(match.group(1), match.group(2), repeat=query.get('repeat'))
        except cases.CaseError as exc:
            return _json_error(exc.status, exc.code, str(exc))
        return _json(data)

    match = _BATCH_DETAIL_RE.fullmatch(path)
    if match is not None:
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=True)
        try:
            batch = batches.get_batch(match.group(1))
        except batches.BatchError as exc:
            return _batch_error_response(exc)
        return _json({'batch': batch})

    return _json_error(404, 'not_found', f'接口不存在：{path}')


def _dispatch_compare_api(method, path, query) -> Response:
    """批次对比 JSON 接口（CMP-01～CMP-03）：并排指标 / 分类型 / 可比性 / 各环境最新正式批次。"""
    if path == '/api/compare/latest-formal':
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=True)
        return _json(compare.latest_formal_payload())
    if path == '/api/compare':
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=True)
        try:
            return _json(compare.compare_payload(query.get('batches')))
        except compare.CompareError as exc:
            return _json_error(exc.status, exc.code, str(exc))
    return _json_error(404, 'not_found', f'接口不存在：{path}')


def _dispatch_dataset_api(method, path, body, query) -> Response:
    """评测集 JSON 接口（DS-01～DS-05）：概览 / 历史 / 用例浏览 / 用例详情 / 冻结。"""
    if path == '/api/dataset':
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=True)
        return _json({'dataset': dataset.overview()})

    if path == '/api/dataset/history':
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=True)
        return _json(dataset.history())

    if path == '/api/dataset/cases':
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=True)
        try:
            data = dataset.list_cases(category=query.get('category'), subcategory=query.get('subcategory'),
                                      q=query.get('q'), limit=query.get('limit'),
                                      offset=query.get('offset'))
        except dataset.DatasetError as exc:
            return _json_error(exc.status, exc.code, str(exc))
        return _json(data)

    if path == '/api/dataset/freeze':
        if method != 'POST':
            return _method_not_allowed(path, is_api=True, allow='POST')
        try:
            result = dataset.freeze()
        except dataset.DatasetError as exc:
            return _json_error(exc.status, exc.code, str(exc))
        return _json(result, status=202)

    match = _DATASET_CASE_API_RE.fullmatch(path)
    if match is not None:
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=True)
        try:
            detail = dataset.case_detail(match.group(1))
        except dataset.DatasetError as exc:
            return _json_error(exc.status, exc.code, str(exc))
        return _json({'case': detail})

    return _json_error(404, 'not_found', f'接口不存在：{path}')


def _dispatch_api(method, path, body, *, query=None) -> Response:
    query = query or {}
    if path == '/api/health':
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=True)
        payload, status = health_payload()
        return _json(payload, status=status)
    if path == '/api/environments' or _ENVIRONMENT_ID_RE.fullmatch(path) \
            or _ENVIRONMENT_CHECK_RE.fullmatch(path):
        return _dispatch_environments_api(method, path, body)
    if path == '/api/results':
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=True)
        return _json(results.results_payload(version=query.get('version') or None))
    if path in ('/api/compare', '/api/compare/latest-formal'):
        return _dispatch_compare_api(method, path, query)
    if path == '/api/dataset' or path.startswith('/api/dataset/'):
        return _dispatch_dataset_api(method, path, body, query)
    if path in ('/api/batches', '/api/batches/precheck') \
            or _BATCH_DETAIL_RE.fullmatch(path) or _BATCH_ACTION_RE.fullmatch(path) \
            or _BATCH_REPORT_RE.fullmatch(path) or _BATCH_CASE_API_RE.fullmatch(path) \
            or _BATCH_CASE_TRACE_API_RE.fullmatch(path) or _BATCH_REVIEWS_API_RE.fullmatch(path) \
            or _BATCH_REVIEW_API_RE.fullmatch(path):
        return _dispatch_batches_api(method, path, body, query)
    return _json_error(404, 'not_found', f'接口不存在：{path}')


# ------------------------------------------------------------------ routing
def request_path(raw_path) -> str:
    """把请求目标规范化为路径：忽略查询串、解码、去掉尾部斜杠（根路径除外）。"""
    split = urlsplit(raw_path or '/')
    path = unquote(split.path or '/')
    if not path.startswith('/'):
        path = '/' + path
    if len(path) > 1:
        path = path.rstrip('/') or '/'
    return path


def is_api_path(path) -> bool:
    return path == '/api' or path.startswith('/api/')


# ------------------------------------------------------------------ write protection (CSRF)
def _host_port(value, *, default_scheme=None):
    """解析 Host / Origin / Referer 为 (hostname, port)；无法解析返回 None。

    Origin / Referer 是完整 URL，端口缺省按 scheme 取 80/443；Host 头是 host[:port]，
    端口缺省按 HTTP 取 80。IPv6 字面量（[::1]:8100）由 urlsplit 处理。
    """
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if '://' in text:
            parts = urlsplit(text)
            scheme = (parts.scheme or '').lower()
            if scheme not in _DEFAULT_PORTS:
                return None
            hostname = parts.hostname
            port = parts.port
            if port is None:
                port = _DEFAULT_PORTS[scheme]
        else:
            parts = urlsplit('//' + text)
            hostname = parts.hostname
            port = parts.port
            if port is None:
                port = _DEFAULT_PORTS[default_scheme or 'http']
    except ValueError:  # 非法端口 / 非法 IPv6 等
        return None
    if not hostname:
        return None
    return hostname.lower(), port


def _origin_allowed(value, host_header) -> bool:
    """Origin/Referer 的 host:port 是否与请求 Host 一致。"""
    origin = _host_port(value)
    return origin is not None and origin == _host_port(host_header)


def check_csrf(method, raw_path, headers) -> Response | None:
    """写接口来源校验；通过返回 None，否则返回 403 Response。

    只保护 /api/* 的写方法：GET/HEAD 不受影响。请求必须携带 X-Evalweb: 1；
    若带 Origin/Referer，其 host:port 还必须与请求 Host 一致（防止跨站页面代发写请求）。
    错误结构与日志走统一路径，日志不记录请求头与请求体。
    """
    path = request_path(raw_path)
    if method not in _WRITE_METHODS or not is_api_path(path):
        return None
    token = headers.get(_CSRF_HEADER) if headers is not None else None
    if (token or '').strip() != _CSRF_VALUE:
        return _json_error(403, 'csrf_blocked', '修改类请求必须携带 X-Evalweb: 1')
    host_header = headers.get('Host') if headers is not None else None
    for name in _ORIGIN_HEADERS:
        value = headers.get(name) if headers is not None else None
        if value and not _origin_allowed(value, host_header):
            return _json_error(
                403, 'csrf_blocked',
                '跨站请求被拒绝：Origin/Referer 与平台地址不一致')
    return None


def _status_view(server_info) -> dict:
    """页面右侧状态卡展示的服务信息（全部经 ui.esc 转义）。"""
    info = dict(server_info or {})
    return {
        'address': info.get('address'),
        'version': info.get('version') or platform_version(),
        'db': info.get('db_label'),
        'schema_version': info.get('schema_version'),
    }


def dispatch(method, raw_path, *, server_info=None, body=None) -> Response:
    """按方法与路径分发请求，返回 Response。body 为写请求的已读取字节串。"""
    path = request_path(raw_path)
    query = _query_params(raw_path)
    if is_api_path(path):
        return _dispatch_api(method, path, body, query=query)

    if path == '/':
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=False)
        return Response(302, b'', 'text/plain; charset=utf-8', location='/results')

    if path == '/compare':
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=False)
        try:
            data = compare.page_payload(query.get('batches'))
        except compare.CompareError as exc:
            title = '批次不存在' if exc.status == 404 else '请求参数不合法'
            return _html_error(exc.status, title, str(exc))
        nonce = _new_nonce()
        return _html(ui.render_compare(data, nonce=nonce, status=_status_view(server_info)), 200, nonce)

    page_key = PAGE_ROUTES.get(path)
    if page_key is not None:
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=False)
        nonce = _new_nonce()
        status = _status_view(server_info)
        if page_key == 'environments':
            markup = ui.render_environments(environments.list_environments(), nonce=nonce, status=status)
        elif page_key == 'results':
            data = results.results_payload(version=query.get('version') or None)
            markup = ui.render_results_home(data, nonce=nonce, status=status)
        elif page_key == 'dataset':
            markup = ui.render_dataset(dataset.overview(), dataset.history(), nonce=nonce, status=status)
        else:
            markup = ui.render_placeholder(page_key, nonce=nonce, status=status)
        return _html(markup, 200, nonce)

    if path == '/dataset/cases':
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=False)
        try:
            data = dataset.list_cases(category=query.get('category'), subcategory=query.get('subcategory'),
                                      q=query.get('q'), limit=query.get('limit'),
                                      offset=query.get('offset'))
        except dataset.DatasetError as exc:
            title = '请求参数不合法' if exc.status == 400 else '用例列表不可用'
            return _html_error(exc.status, title, str(exc))
        nonce = _new_nonce()
        return _html(ui.render_dataset_cases(data, nonce=nonce, status=_status_view(server_info)), 200, nonce)

    match = _DATASET_CASE_PAGE_RE.fullmatch(path)
    if match is not None:
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=False)
        try:
            detail = dataset.case_detail(match.group(1))
        except dataset.DatasetError as exc:
            title = '用例不存在' if exc.status == 404 else '请求参数不合法'
            return _html_error(exc.status, title, str(exc))
        nonce = _new_nonce()
        return _html(ui.render_dataset_case_detail(detail, nonce=nonce, status=_status_view(server_info)),
                     200, nonce)

    if path == '/batches/new':
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=False)
        nonce = _new_nonce()
        status = _status_view(server_info)
        markup = ui.render_batches_new(environments.list_environments(), batches.dataset_context(),
                                       nonce=nonce, status=status)
        return _html(markup, 200, nonce)

    match = _BATCH_REVIEWS_PAGE_RE.fullmatch(path)
    if match is not None:
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=False)
        try:
            data = reviews.list_reviews(match.group(1), sample=query.get('sample'))
        except reviews.ReviewError as exc:
            title = '批次不存在' if exc.status == 404 else '请求参数不合法'
            return _html_error(exc.status, title, str(exc))
        nonce = _new_nonce()
        markup = ui.render_reviews_list(data, nonce=nonce, status=_status_view(server_info))
        return _html(markup, 200, nonce)

    match = _BATCH_REVIEW_PAGE_RE.fullmatch(path)
    if match is not None:
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=False)
        try:
            detail = reviews.review_detail(match.group(1), match.group(2))
        except reviews.ReviewError as exc:
            title = '复核目标不存在' if exc.status == 404 else '请求参数不合法'
            return _html_error(exc.status, title, str(exc))
        nonce = _new_nonce()
        markup = ui.render_review_detail(detail, nonce=nonce, status=_status_view(server_info))
        return _html(markup, 200, nonce)

    match = _BATCH_DASHBOARD_PAGE_RE.fullmatch(path)
    if match is not None:
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=False)
        try:
            data = results.batch_report(match.group(1))
        except results.ResultError as exc:
            return _html_error(exc.status, '批次看板不存在', str(exc))
        nonce = _new_nonce()
        markup = ui.render_batch_dashboard(data, nonce=nonce, status=_status_view(server_info))
        return _html(markup, 200, nonce)

    match = _BATCH_CASE_PAGE_RE.fullmatch(path)
    if match is not None:
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=False)
        try:
            detail = cases.case_detail(match.group(1), match.group(2), repeat=query.get('repeat'))
        except cases.CaseError as exc:
            title = '用例不存在' if exc.status == 404 else '请求参数不合法'
            return _html_error(exc.status, title, str(exc))
        try:
            detail['trace'] = traces.case_trace_page(
                match.group(1), match.group(2), repeat=query.get('repeat'))
        except cases.CaseError as exc:  # 详情可读但轨迹不可读：页面给出明确提示，不整页 500
            LOG.warning('用例轨迹读取失败（页面降级显示）：%s', exc)
            detail['trace'] = {'error': str(exc)}
        nonce = _new_nonce()
        markup = ui.render_case_detail(detail, nonce=nonce, status=_status_view(server_info))
        return _html(markup, 200, nonce)

    match = _BATCH_DETAIL_PAGE_RE.fullmatch(path)
    if match is not None:
        if method not in ('GET', 'HEAD'):
            return _method_not_allowed(path, is_api=False)
        try:
            batch = batches.get_batch(match.group(1))
        except batches.BatchError as exc:
            return _html_error(404, '批次不存在', str(exc))
        nonce = _new_nonce()
        status = _status_view(server_info)
        return _html(ui.render_batch_detail(batch, nonce=nonce, status=status), 200, nonce)

    return _html_error(
        404, '页面不存在',
        f'地址 {path} 不存在。本版页面：结果 / 批次看板 / 用例详情 / 人工复核 / 发起批次 / 批次详情 / '
        '评测集 / 评测集用例 / 被测环境 / 批次对比。')


def _internal_error_response(raw_path) -> Response:
    if is_api_path(request_path(raw_path)):
        return _json_error(500, 'internal_error', '平台服务内部错误，详见 evals/var/logs/ 运行日志。')
    return _html_error(500, '服务内部错误', '平台服务处理该请求时发生内部错误，详见 evals/var/logs/ 运行日志。')


# ------------------------------------------------------------------ HTTP handler / server
class PlatformHandler(BaseHTTPRequestHandler):
    """平台请求处理器：只做路由与响应输出，业务分发在 dispatch()。"""

    protocol_version = 'HTTP/1.1'
    server_version = f'EvalWeb/{platform_version()}'
    sys_version = ''
    timeout = 30  # 空闲 keep-alive 连接超时，避免退出时残留线程

    def version_string(self) -> str:  # 不在 Server 头暴露 Python 版本
        return self.server_version

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler 约定
        self._handle('GET')

    def do_HEAD(self):  # noqa: N802
        self._handle('HEAD')

    def do_POST(self):  # noqa: N802
        self._handle('POST')

    def do_PUT(self):  # noqa: N802
        self._handle('PUT')

    def do_PATCH(self):  # noqa: N802
        self._handle('PATCH')

    def do_DELETE(self):  # noqa: N802
        self._handle('DELETE')

    def do_OPTIONS(self):  # noqa: N802
        self._handle('OPTIONS')

    # BaseHTTPRequestHandler 默认把请求行写到 stderr；统一走平台日志，避免重复记录。
    def log_message(self, fmt, *args):
        LOG.debug('%s - %s', self.address_string(), fmt % args)

    def log_error(self, fmt, *args):
        LOG.error('%s - %s', self.address_string(), fmt % args)

    def _server_info(self) -> dict:
        return getattr(self.server, 'platform_info', None) or {}

    def _read_request_body(self):
        """读取写请求体：上限 64KB。返回 (body, early_response)；early_response 非空时直接回响应。"""
        raw_length = self.headers.get('Content-Length')
        if raw_length is None:
            return b'', None
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            self.close_connection = True
            return b'', _json_error(400, 'invalid_content_length', '请求头 Content-Length 不是整数')
        if length < 0:
            self.close_connection = True
            return b'', _json_error(400, 'invalid_content_length', '请求头 Content-Length 不合法')
        if length > _JSON_BODY_LIMIT:
            self.close_connection = True
            return b'', _json_error(
                413, 'payload_too_large',
                f'请求体过大：写接口 JSON body 上限 {_JSON_BODY_LIMIT // 1024} KB')
        if length == 0:
            return b'', None
        try:
            body = self.rfile.read(length)
        except OSError:
            LOG.warning('读取请求体失败：客户端可能已断开')
            self.close_connection = True
            return b'', _json_error(400, 'invalid_body', '读取请求体失败')
        if len(body) < length:
            self.close_connection = True
            return b'', _json_error(400, 'invalid_body', '请求体不完整')
        return body, None

    def _discard_request_body(self):
        """排空请求体：只读取丢弃，不解析、不记录内容；避免连接上残留字节。"""
        try:
            self._read_request_body()
        except Exception:  # noqa: BLE001 - 排空失败时关闭连接即可
            self.close_connection = True

    def _handle(self, method):
        started = time.perf_counter()
        response = None
        try:
            if method in _WRITE_METHODS:
                response = check_csrf(method, self.path, self.headers)
                if response is not None:
                    # 先排空请求体再回 403：保持 keep-alive 语义，且绝不解析请求内容。
                    # chunked 请求体无法按 Content-Length 排空，直接关闭连接。
                    if self.headers.get('Transfer-Encoding'):
                        self.close_connection = True
                    else:
                        self._discard_request_body()
            if response is None:
                body, early = self._read_request_body() if method in _WRITE_METHODS else (None, None)
                if early is not None:
                    response = early
                else:
                    response = dispatch(method, self.path, server_info=self._server_info(), body=body)
        except Exception:  # noqa: BLE001 - 任何未预期异常都要记录并回 500
            LOG.exception('处理请求异常：%s %s', method, self.path)
            response = _internal_error_response(self.path)
        try:
            self._send(response)
        except OSError:
            LOG.debug('响应发送失败（客户端可能已断开）：%s %s', method, self.path, exc_info=True)
        finally:
            self._log_request(method, response, started)

    def _send(self, response: Response):
        body = response.body or b''
        self.send_response(response.status)
        for name, value in response.headers():
            self.send_header(name, value)
        self.send_header('Content-Length', str(len(body)))
        if self.close_connection:
            self.send_header('Connection', 'close')
        self.end_headers()
        if self.command != 'HEAD' and body:
            self.wfile.write(body)
        self.wfile.flush()

    def _log_request(self, method, response: Response, started):
        """运行日志中的请求行（含来源地址、状态码、耗时）。"""
        elapsed_ms = (time.perf_counter() - started) * 1000
        line = '%s "%s %s" %d %dB %.1fms' % (
            self.address_string(), method, self.path, response.status, len(response.body or b''), elapsed_ms)
        if response.status >= 500:
            LOG.error(line)
        elif response.status >= 400:
            LOG.warning(line)
        else:
            LOG.info(line)


class EvalWebServer(ThreadingHTTPServer):
    """平台 HTTP 服务：每个请求一个线程；监听地址由 server.py 限定为本机回环。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, platform_info=None):
        self.platform_info = dict(platform_info or {})
        super().__init__(address, PlatformHandler)


__all__ = ['EvalWebServer', 'PlatformHandler', 'Response', 'check_csrf', 'dispatch', 'health_payload',
           'is_api_path', 'request_path']

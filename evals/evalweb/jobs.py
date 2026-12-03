"""评测平台持久化任务队列。

任务写在 SQLite 的 jobs 表里，由单线程后台 worker 按任务编号 FIFO 串行执行（同一时刻只跑一个）；
进程退出后任务不丢失：重启时把残留的运行中任务标记为中断，排队任务继续执行。

状态机：
    queued ──worker 领取──> running ──成功──> succeeded
                               ├──失败──> failed
                               ├──取消──> cancelled
                               └──服务停止/重启──> interrupted

进度与消息：引擎的 progress(dict) 回调序列化写入 jobs.progress；message 取回调里的 message
字段（没有时按 stage / done / total 生成），供页面与日志直接展示。

取消：
    * queued  -> 立即置 cancelled，不开始执行；
    * running -> 置 cancel_requested=1。run 任务把 should_stop() 绑定到该标记，在当前用例结束
      后停止并最终标记 cancelled；score / freeze 不支持中途停止，等执行完成后标记 cancelled，
      并在 message 中说明已完成、输出文件保留。

模块级 API（后续页面与 HTTP 接口直接复用）：
    submit(kind, target=None, params=None, created_by=None, runner=None) -> int
    cancel(job_id) -> dict
    get(job_id) -> dict | None
    list_jobs(limit=50, offset=0, status=None, kind=None, target=None) -> dict
    recover_on_start() -> dict
    start() -> bool
    stop(timeout=5.0) -> dict
    worker_status() -> dict

任务参数（params，全部是 engine 的关键字参数）：
    run     engine.run_batch：mode / selected_cases / repeat / case_timeout_s / resume 等；
            批次名取 target，其次 params['batch']。可选 environment_id（整数，被测环境编号）：
            执行时由队列用 environments.runtime_connection(id) 解析出 {base_url, api_key,
            rate_per_min} 作为 environment 传给引擎；Key 只存在于当前进程内存，绝不写入
            jobs.params、日志或 API 响应。
    score   engine.score_batch：skip_judge / rejudge / judge_model / review_random / seed 等；
            批次名取 target，其次 params['batch']。
    freeze  engine.freeze_dataset：当前无参数。
    progress / should_stop / log 由队列注入，禁止写在 params 中。

进度与完成监听（批次表同步与自动评分使用）：
    add_listener(fn) / remove_listener(fn) 注册任务事件回调；worker 在以下时机回调
    fn(event: dict)（回调抛异常只记录日志，不影响任务执行）：
        start    任务被 worker 领取并开始执行：{event, job_id, kind, target}
        progress 进度写入后：{event, job_id, kind, target, payload}，payload 即引擎进度 dict
        log      引擎日志行写入后：{event, job_id, kind, target, line}
        finish   任务终态落库后：{event, job_id, kind, target, status, message, result}
        recover  重启恢复完成：{event, interrupted_ids, queued}
    event 内的 params / 进度 / 结果均为可 JSON 序列化的普通值。

runner 注入（测试用）：submit(..., runner=fn) 时由 fn 代替引擎执行，调用方式为
    fn(progress=..., should_stop=..., log=...)，返回 dict 结果（status 为 completed 视为成功，
    refused / aborted 视为失败，stopped 视为取消）或 None（视为成功）。
    注入的 runner 只保存在当前进程内存中；服务重启后按 kind 回落到默认引擎实现。

线程安全：SQLite 连接不跨线程共享（每次操作经 store.connect() 新建连接，WAL + busy_timeout），
worker 的内存状态由 _Worker._lock 保护。本模块不把业务数据正文或 Key 写入日志；params 不写日志。

不实现 HTTP 触发接口：批次执行 / 评分 / 冻结的接口在第 5/9/10 步接入，本模块只提供队列能力。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time

from evalkit import common

from . import store

LOG = logging.getLogger('evalweb.jobs')

KINDS = ('run', 'score', 'freeze')
JOB_STATUSES = ('queued', 'running', 'succeeded', 'failed', 'cancelled', 'interrupted')
TERMINAL_STATUSES = ('succeeded', 'failed', 'cancelled', 'interrupted')
RESERVED_PARAMS = ('progress', 'should_stop', 'log')

_POLL_INTERVAL_S = 0.5     # worker 空转轮询间隔（submit 会立即唤醒，通常无需等待）
_STOP_TIMEOUT_S = 5.0      # stop() 等待 worker 线程退出的上限（≤5s）
_MESSAGE_MAX = 500         # jobs.message 展示长度上限
_PROGRESS_MAX = 8000       # jobs.progress 落库长度上限（正常进度 JSON 远小于此）
_RESULT_MAX = 20000        # jobs.result 落库长度上限
_BATCH_NAME_KINDS = ('run', 'score')
_LISTENER_LOCK = threading.Lock()
_LISTENERS: list = []


def add_listener(listener) -> None:
    """注册任务事件监听（批次表同步与自动评分使用）；同一函数重复注册只保留一次。"""
    if not callable(listener):
        raise ValueError('任务事件监听必须是可调用对象')
    with _LISTENER_LOCK:
        if listener not in _LISTENERS:
            _LISTENERS.append(listener)


def remove_listener(listener) -> None:
    """移除任务事件监听；未注册时忽略。"""
    with _LISTENER_LOCK:
        try:
            _LISTENERS.remove(listener)
        except ValueError:
            pass


def _emit_event(event: dict) -> None:
    """向所有监听者广播任务事件；单个监听失败只记录日志，不影响任务执行。"""
    with _LISTENER_LOCK:
        listeners = list(_LISTENERS)
    for listener in listeners:
        try:
            listener(event)
        except BaseException:  # noqa: BLE001 - 监听者是外部组件，异常不能影响任务队列
            LOG.exception('任务事件监听器执行失败（已忽略）：%s', getattr(listener, '__name__', listener))


class JobsError(RuntimeError):
    """任务队列调用错误（任务不存在、编号不合法等）。"""


# ------------------------------------------------------------------ JSON helpers
def _parse_json(text, default=None):
    if text is None or text == '':
        return default
    if isinstance(text, (dict, list)):
        return text
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _message_of(payload) -> str:
    """从进度回调生成 jobs.message：优先用回调消息，其次按阶段与计数拼一句中文。"""
    if not isinstance(payload, dict):
        payload = {'message': str(payload)}
    message = payload.get('message')
    if not message:
        parts = []
        stage = payload.get('stage')
        if stage:
            parts.append(f'阶段：{stage}')
        done, total = payload.get('done'), payload.get('total')
        if done is not None and total is not None:
            parts.append(f'{done}/{total}')
        if payload.get('percent') is not None:
            parts.append(f"{payload['percent']}%")
        message = ' '.join(parts) or '进度更新'
    return str(message).strip()[:_MESSAGE_MAX] or '进度更新'


def _encode_progress(payload) -> str:
    """序列化进度 JSON；异常或超长时退化为仅保留阶段与消息。"""
    if not isinstance(payload, dict):
        payload = {'message': str(payload)}
    fallback = {'stage': payload.get('stage'), 'message': _message_of(payload), 'truncated': True}
    try:
        encoded = json.dumps(payload, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return json.dumps(fallback, ensure_ascii=False)
    if len(encoded) <= _PROGRESS_MAX:
        return encoded
    return json.dumps(fallback, ensure_ascii=False)


# 引擎结果里可能很大、且页面上会单独读取的内容不重复存进 jobs.result。
_RESULT_SKIP_KEYS = {'batch_doc', 'report', 'markdown'}
_RESULT_SKIP_BY_KIND = {'freeze': {'manifest', 'readiness'}}


def _summarize_result(kind, result):
    """任务结果摘要：保留路径、计数、状态与提示，避免把报告/批次全文写进任务表。"""
    if result is None:
        return None
    if not isinstance(result, dict):
        return {'status': 'completed', 'value': result}
    skip = _RESULT_SKIP_KEYS | _RESULT_SKIP_BY_KIND.get(kind, set())
    summary = {key: value for key, value in result.items() if key not in skip}
    try:
        encoded = json.dumps(summary, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return {'status': result.get('status'), 'result': '结果包含无法序列化的内容'}
    if len(encoded) <= _RESULT_MAX:
        return summary
    return {'status': result.get('status'), 'truncated': True, 'result_keys': sorted(result)[:60]}


def _encode_result(summary) -> str | None:
    if summary is None:
        return None
    try:
        return json.dumps(summary, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return json.dumps({'result': '结果包含无法序列化的内容'}, ensure_ascii=False)


def _error_doc(exc) -> dict:
    return {'error': f'{type(exc).__name__}: {str(exc)[:800]}', 'error_type': type(exc).__name__}


def _error_message(exc) -> str:
    detail = str(exc).strip()
    return (f'任务执行失败：{type(exc).__name__}：{detail}' if detail else f'任务执行失败：{type(exc).__name__}')[
        :_MESSAGE_MAX]


# ------------------------------------------------------------------ job rows
def _job_from_row(row) -> dict:
    """jobs 行 → 供接口/页面使用的字典；params / progress / result 解析为 Python 对象。"""
    keys = set(row.keys())
    job = {
        'id': int(row['id']),
        'kind': row['kind'],
        'target': row['target'],
        'status': row['status'],
        'created_by': row['created_by'],
        'created_at': row['created_at'],
        'started_at': row['started_at'],
        'ended_at': row['ended_at'],
        'message': row['message'],
        'cancel_requested': bool(row['cancel_requested']) if 'cancel_requested' in keys else False,
        'params': _parse_json(row['params'] if 'params' in keys else None, {}) or {},
        'progress': _parse_json(row['progress'] if 'progress' in keys else None, {}) or {},
        'result': _parse_json(row['result'] if 'result' in keys else None, None),
    }
    return job


def _coerce_job_id(job_id) -> int:
    try:
        number = int(job_id)
    except (TypeError, ValueError):
        raise JobsError(f'任务编号不合法：{job_id!r}') from None
    if number <= 0:
        raise JobsError(f'任务编号不合法：{job_id!r}')
    return number


# ------------------------------------------------------------------ default runners (engine)
def _import_engine():
    """延迟导入评测引擎：引擎不可用时平台仍能启动，任务失败信息里会带上具体原因。"""
    from evalkit import engine  # noqa: PLC0415 - 延迟导入，避免平台启动被引擎依赖拖垮
    return engine


def _runtime_environment(environment_id: int) -> dict:
    """按环境编号解析执行连接参数（含原值 Key，仅存在于本进程内存）。

    解析失败抛异常，由任务队列记为任务失败；错误信息里不包含 Key。
    """
    from . import environments  # noqa: PLC0415 - 延迟导入，避免模块循环依赖
    runtime = environments.runtime_connection(environment_id)
    return {'base_url': runtime['base_url'], 'api_key': runtime['api_key'],
            'rate_per_min': runtime['rate_per_min']}


def _default_runner(kind, target, params, *, progress, should_stop, log):
    """按任务类型调用 engine 的公开函数；params 作为关键字参数传入。

    params 可含 environment_id：run 任务执行时由本函数用 environments.runtime_connection
    解析为 engine.run_batch 的 environment（含 Key），Key 不会写入 jobs.params 或日志。
    """
    engine = _import_engine()
    kwargs = dict(params or {})
    batch = target if target is not None else kwargs.pop('batch', None)
    kwargs.pop('batch', None)
    try:
        environment_id = kwargs.pop('environment_id', None)
    except AttributeError:  # pragma: no cover - kwargs 必为 dict
        environment_id = None
    if kind == 'run':
        if not batch:
            raise ValueError('run 任务缺少批次名：用 target 或 params["batch"] 指定')
        if environment_id is not None:
            try:
                environment_id = int(environment_id)
            except (TypeError, ValueError):
                raise ValueError(f'被测环境编号不合法：{environment_id!r}') from None
            kwargs['environment'] = _runtime_environment(environment_id)
        return engine.run_batch(str(batch), progress=progress, should_stop=should_stop, log=log, **kwargs)
    if kind == 'score':
        if not batch:
            raise ValueError('score 任务缺少批次名：用 target 或 params["batch"] 指定')
        return engine.score_batch(str(batch), progress=progress, log=log, **kwargs)
    return engine.freeze_dataset(progress=progress, log=log, **kwargs)


# ------------------------------------------------------------------ worker
class _Worker:
    """单线程任务 worker：领取排队任务、执行、落状态与进度。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._wake = threading.Event()
        self._stop_event = threading.Event()
        self._runners: dict[int, object] = {}
        self._current_job_id: int | None = None
        self._current_kind: str | None = None

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> bool:
        """启动后台 worker；已运行则返回 False。"""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._loop, name='evalweb-job-worker', daemon=True)
            self._thread.start()
        LOG.info('任务 worker 已启动：单线程、按任务编号 FIFO 串行执行')
        return True

    def stop(self, timeout: float = _STOP_TIMEOUT_S) -> dict:
        """停止 worker：运行中任务标 interrupted，等待线程退出（最多 timeout 秒）。"""
        self._stop_event.set()
        self._wake.set()
        interrupted = 0
        try:
            interrupted = self._mark_running_interrupted()
        except sqlite3.Error:
            LOG.warning('停止 worker 时标记运行中任务失败（数据库不可写？）', exc_info=True)
        with self._lock:
            thread = self._thread
        alive = thread is not None and thread.is_alive()
        if alive:
            thread.join(timeout=max(0.0, float(timeout)))
            alive = thread.is_alive()
        with self._lock:
            self._current_job_id = None
            self._current_kind = None
        if alive:
            LOG.warning('任务 worker 未在 %.1fs 内退出：引擎调用仍在执行，已标记 interrupted，进程退出后不会保留为运行中',
                        timeout)
        else:
            LOG.info('任务 worker 已停止')
        return {'interrupted': interrupted, 'thread_alive': alive}

    # -- loop --------------------------------------------------------------
    def _loop(self):
        LOG.info('任务 worker 进入循环：等待排队任务')
        while not self._stop_event.is_set():
            try:
                job = self._claim_next()
            except BaseException:  # noqa: BLE001 - worker 不因领取失败退出
                LOG.exception('任务 worker 领取任务失败，稍后重试')
                job = None
            if job is None:
                self._wake.wait(_POLL_INTERVAL_S)
                self._wake.clear()
                continue
            job_id, kind = job['id'], job['kind']
            with self._lock:
                self._current_job_id, self._current_kind = job_id, kind
            LOG.info('任务开始执行：id=%d kind=%s target=%s', job_id, kind, job['target'] or '—')
            _emit_event({'event': 'start', 'job_id': job_id, 'kind': kind, 'target': job.get('target')})
            started = time.monotonic()
            result, error = None, None
            try:
                result = self._execute(job)
            except BaseException as exc:  # noqa: BLE001 - 异常写入任务，worker 继续处理后续任务
                error = exc
                LOG.exception('任务执行异常：id=%d kind=%s', job_id, kind)
            try:
                self._finish(job, result, error, time.monotonic() - started)
            except BaseException:  # noqa: BLE001 - 收尾失败不终止 worker，重启恢复会兜底
                LOG.exception('任务收尾失败：id=%d', job_id)
            finally:
                with self._lock:
                    self._current_job_id = None
                    self._current_kind = None
        LOG.info('任务 worker 退出循环')

    # -- claim / execute / finish -----------------------------------------
    def _claim_next(self) -> dict | None:
        """在一个写事务里领取最小的排队任务（同一条语句完成 queued → running）。"""
        with store.transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE status = 'queued' ORDER BY id ASC LIMIT 1").fetchone()
            if row is None:
                return None
            cursor = conn.execute(
                "UPDATE jobs SET status = 'running', started_at = ?, message = ? WHERE id = ? AND status = 'queued'",
                (store.now_iso(), '任务已开始执行', row['id']))
            if cursor.rowcount == 0:
                return None
            job = dict(row)
        job['status'] = 'running'
        return job

    def _execute(self, job: dict):
        job_id = job['id']
        kind = job['kind']
        progress = lambda payload: self._record_progress(job, payload)  # noqa: E731 - 回调保持轻量
        log = lambda line: self._record_log(job, line)  # noqa: E731
        should_stop = (lambda: self._cancel_requested(job_id)) if kind == 'run' else None
        with self._lock:
            runner = self._runners.pop(job_id, None)
        if runner is not None:
            return runner(progress=progress, should_stop=should_stop, log=log)
        params = _parse_json(job.get('params'), {}) or {}
        return _default_runner(kind, job.get('target'), params,
                               progress=progress, should_stop=should_stop, log=log)

    def _finish(self, job: dict, result, error, elapsed: float):
        job_id = job['id']
        row = store.query_one('SELECT * FROM jobs WHERE id = ?', (job_id,))
        if row is None:
            LOG.warning('任务收尾时找不到记录（可能被删除）：id=%d', job_id)
            return
        if row['status'] != 'running':
            # 服务停止时已把任务标记为 interrupted；不要用迟到的执行结果覆盖。
            LOG.info('任务状态已被外部修改为 %s，保留现有状态：id=%d', row['status'], job_id)
            return
        cancel_requested = bool(row['cancel_requested'])
        status, message, result_summary = _evaluate_outcome(job, result, error, cancel_requested)
        updated = store.execute(
            "UPDATE jobs SET status = ?, message = ?, ended_at = ?, result = ? "
            "WHERE id = ? AND status = 'running'",
            (status, message[:_MESSAGE_MAX], store.now_iso(), _encode_result(result_summary), job_id))
        if updated['rowcount'] == 0:
            LOG.info('任务状态在收尾前被外部修改，保留现有状态：id=%d', job_id)
            return
        LOG.info('任务结束：id=%d kind=%s status=%s 用时 %.1fs 消息=%s',
                 job_id, job['kind'], status, elapsed, message[:_MESSAGE_MAX])
        _emit_event({'event': 'finish', 'job_id': job_id, 'kind': job['kind'],
                     'target': job.get('target'), 'status': status,
                     'message': message[:_MESSAGE_MAX], 'result': result_summary})

    # -- progress / log / cancel flag -------------------------------------
    def _record_progress(self, job: dict, payload):
        job_id = job['id']
        try:
            updated = store.execute("UPDATE jobs SET progress = ?, message = ? WHERE id = ? AND status = 'running'",
                                    (_encode_progress(payload), _message_of(payload), job_id))
        except sqlite3.Error:
            LOG.warning('写入任务进度失败：id=%d', job_id, exc_info=True)
            return
        if updated['rowcount']:
            _emit_event({'event': 'progress', 'job_id': job_id, 'kind': job['kind'],
                         'target': job.get('target'), 'payload': payload})

    def _record_log(self, job: dict, line):
        """引擎日志行同步进 message：长阶段（如评分、冻结）没有进度时页面也有可读状态。"""
        text = str(line or '').strip()[:_MESSAGE_MAX]
        if not text:
            return
        job_id = job['id']
        try:
            updated = store.execute("UPDATE jobs SET message = ? WHERE id = ? AND status = 'running'", (text, job_id))
        except sqlite3.Error:
            LOG.warning('写入任务日志失败：id=%d', job_id, exc_info=True)
            return
        if updated['rowcount']:
            _emit_event({'event': 'log', 'job_id': job_id, 'kind': job['kind'],
                         'target': job.get('target'), 'line': text})

    def _cancel_requested(self, job_id: int) -> bool:
        try:
            return bool(store.scalar('SELECT cancel_requested FROM jobs WHERE id = ?', (job_id,), default=0))
        except sqlite3.Error:
            LOG.warning('读取任务取消标记失败：id=%d', job_id, exc_info=True)
            return False

    # -- shared state ------------------------------------------------------
    def _mark_running_interrupted(self) -> int:
        message = '服务停止：任务执行中被中断（已完成部分保留，重启后可重新提交；run 任务可用 resume 续跑）'
        return store.execute(
            "UPDATE jobs SET status = 'interrupted', cancel_requested = 1, message = ?, ended_at = ? "
            "WHERE status = 'running'", (message, store.now_iso()))['rowcount']

    def _register_runner(self, job_id: int, runner) -> None:
        with self._lock:
            self._runners[job_id] = runner

    def _drop_runner(self, job_id: int) -> None:
        with self._lock:
            self._runners.pop(job_id, None)

    def status(self) -> dict:
        with self._lock:
            running_job_id = self._current_job_id
            running_kind = self._current_kind
            thread = self._thread
            alive = thread is not None and thread.is_alive()
        counts, error = {}, None
        try:
            rows = store.query('SELECT status, COUNT(*) AS n FROM jobs GROUP BY status')
            counts = {row['status']: int(row['n']) for row in rows}
        except sqlite3.Error as exc:
            error = f'{type(exc).__name__}: {exc}'
        return {
            'running_job_id': running_job_id,
            'running_kind': running_kind,
            'running': running_job_id is not None,
            'queued': counts.get('queued', 0),
            'counts': counts,
            'thread_alive': alive,
            'error': error,
        }


def _evaluate_outcome(job: dict, result, error, cancel_requested: bool):
    """执行结束后决定任务终态、中文消息与结果摘要。"""
    kind = job['kind']
    summary = _summarize_result(kind, result)
    if error is not None:
        if cancel_requested:
            message = f'已取消：任务在收到取消请求后异常结束（{type(error).__name__}），未完成部分不会继续'
            return 'cancelled', message, _error_doc(error)
        return 'failed', _error_message(error), _error_doc(error)

    result_doc = result if isinstance(result, dict) else {}
    raw_status = str(result_doc.get('status') or 'completed')
    if cancel_requested:
        return 'cancelled', _cancel_message(kind, result_doc, raw_status), summary
    if raw_status == 'completed':
        return 'succeeded', _success_message(kind, result_doc), summary
    if raw_status == 'stopped':
        return 'cancelled', _cancel_message(kind, result_doc, raw_status), summary
    if raw_status == 'refused':
        problems = '；'.join(str(item) for item in (result_doc.get('problems') or [])) or '前置检查未通过'
        return 'failed', f'前置检查未通过，未执行：{problems}'[:_MESSAGE_MAX], summary
    if raw_status == 'aborted':
        return 'failed', f"已中止：{result_doc.get('aborted') or '执行被中止'}"[:_MESSAGE_MAX], summary
    return 'succeeded', f'{kind} 任务完成（引擎状态 {raw_status}）'[:_MESSAGE_MAX], summary


def _success_message(kind: str, result: dict) -> str:
    message = result.get('message')
    if isinstance(message, str) and message.strip():
        return message.strip()[:_MESSAGE_MAX]
    batch = result.get('batch') or ''
    if kind == 'run':
        recorded = result.get('recorded_turns')
        if not batch:
            return '任务执行完成' if recorded is None else f'任务执行完成，记录 {recorded} 轮'
        return f'批次 {batch} 执行完成，记录 {recorded} 轮' if recorded is not None else f'批次 {batch} 执行完成'
    if kind == 'score':
        return f'批次 {batch} 评分与报告生成完成' if batch else '评分与报告生成完成'
    if kind == 'freeze':
        if result.get('ready_cases') is None:
            return '冻结完成'
        return (f'冻结完成：就绪 {result.get("ready_cases")} 项，未就绪 {result.get("not_ready_cases")} 项')
    return f'{kind} 任务完成'


def _cancel_message(kind: str, result: dict, raw_status: str) -> str:
    if raw_status == 'stopped':
        return '已取消：已停止执行，已完成的部分保留（run 批次可用 resume 续跑）'
    if kind in ('score', 'freeze'):
        return '已取消：该任务类型不支持中途停止，已在执行完成后标记为取消（已生成的输出文件保留）'
    if raw_status in ('refused', 'aborted'):
        return '已取消：任务在收到取消请求后结束，未完成（输出文件保留，可重新提交）'
    return '已取消：取消请求到达时任务已执行结束，输出文件保留'


# ------------------------------------------------------------------ module-level worker / API
_WORKER = _Worker()


def _check_kind(kind) -> str:
    normalized = str(kind or '').strip()
    if normalized not in KINDS:
        raise ValueError('任务类型只能是 run / score / freeze：收到 %r' % (kind,))
    return normalized


def _normalize_batch(target, params, kind, runner) -> str | None:
    batch = target if target is not None else (params or {}).get('batch')
    if batch is None or batch == '':
        if kind in _BATCH_NAME_KINDS and runner is None:
            raise ValueError(f'{kind} 任务需要批次名：用 target 或 params["batch"] 指定')
        return None
    if not isinstance(batch, str):
        raise ValueError('批次名必须是字符串')
    try:
        return common.check_batch_name(batch.strip())
    except common.ConfigError as exc:
        raise ValueError(str(exc)) from exc


def submit(kind, target=None, params=None, created_by=None, runner=None) -> int:
    """提交一个持久化任务，返回任务编号（jobs.id）；任务状态从 queued 开始。

    kind: run / score / freeze。
    target: 任务对象（run / score 为批次名，freeze 不需要）；批次名也可放在 params['batch']。
    params: 传给 engine 的关键字参数字典（见模块说明）。
    created_by: 创建人标识（本版无账号，可为空）。
    runner: 测试用注入执行函数 fn(progress=, should_stop=, log=) -> dict | None。
    """
    kind = _check_kind(kind)
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValueError('params 必须是字典')
    reserved = sorted(set(params) & set(RESERVED_PARAMS))
    if reserved:
        raise ValueError('params 不能包含任务队列保留参数：' + '、'.join(reserved))
    if runner is not None and not callable(runner):
        raise ValueError('runner 必须可调用')
    if target is not None and not isinstance(target, str):
        raise ValueError('target 必须是字符串或 None')
    target = target.strip() if isinstance(target, str) else None
    batch = _normalize_batch(target, params, kind, runner)
    if target is None and batch is not None:
        target = batch
    try:
        params_json = json.dumps(params, ensure_ascii=False, default=str)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'params 不是 JSON 可序列化的字典：{exc}') from exc

    with store.transaction() as conn:
        cursor = conn.execute(
            "INSERT INTO jobs (kind, target, params, status, created_by, created_at, progress, cancel_requested) "
            "VALUES (?, ?, ?, 'queued', ?, ?, '{}', 0)",
            (kind, target, params_json, created_by, store.now_iso()))
        job_id = int(cursor.lastrowid)
    if runner is not None:
        _WORKER._register_runner(job_id, runner)
    _WORKER._wake.set()
    LOG.info('任务已提交：id=%d kind=%s target=%s', job_id, kind, target or '—')
    return job_id


def cancel(job_id) -> dict:
    """取消任务。queued 立即取消；running 置取消标记，由 worker 在合适时机收尾。

    返回 {'id', 'cancelled', 'status', 'message'}；任务不存在时抛 JobsError。
    """
    job_id = _coerce_job_id(job_id)
    row = store.query_one('SELECT * FROM jobs WHERE id = ?', (job_id,))
    if row is None:
        raise JobsError(f'任务不存在：{job_id}')
    status = row['status']
    if status == 'queued':
        message = '已取消：任务在排队阶段被取消，未开始执行'
        updated = store.execute(
            "UPDATE jobs SET status = 'cancelled', cancel_requested = 1, ended_at = ?, message = ? "
            "WHERE id = ? AND status = 'queued'", (store.now_iso(), message, job_id))
        _WORKER._drop_runner(job_id)
        if updated['rowcount']:
            LOG.info('排队任务已取消：id=%d', job_id)
            return {'id': job_id, 'cancelled': True, 'status': 'cancelled', 'message': message}
        row = store.query_one('SELECT * FROM jobs WHERE id = ?', (job_id,))
        if row is None:
            raise JobsError(f'任务不存在：{job_id}')
        status = row['status']
    if status == 'running':
        message = ('已请求取消：run 任务会在当前用例结束后停止；score / freeze 不支持中途停止，'
                   '将在执行完成后标记取消')
        store.execute("UPDATE jobs SET cancel_requested = 1, message = ? WHERE id = ? AND status = 'running'",
                      (message, job_id))
        LOG.info('运行中任务已请求取消：id=%d', job_id)
        return {'id': job_id, 'cancelled': False, 'status': 'running', 'message': message}
    return {'id': job_id, 'cancelled': False, 'status': status,
            'message': f'任务已结束（{status}），无需取消'}


def get(job_id) -> dict | None:
    """读取单个任务（params / progress / result 已解析）；不存在返回 None。"""
    job_id = _coerce_job_id(job_id)
    row = store.query_one('SELECT * FROM jobs WHERE id = ?', (job_id,))
    return None if row is None else _job_from_row(row)


def list_jobs(limit=50, offset=0, status=None, kind=None, target=None) -> dict:
    """分页查询任务，按编号倒序（新任务在前）。返回 {'items', 'total', 'limit', 'offset'}。"""
    if status is not None and status not in JOB_STATUSES:
        raise ValueError('任务状态只能是：' + ' / '.join(JOB_STATUSES))
    if kind is not None:
        kind = _check_kind(kind)
    try:
        limit = int(limit)
        offset = int(offset)
    except (TypeError, ValueError):
        raise ValueError('limit / offset 必须是整数') from None
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    where, args = [], []
    for column, value in (('status', status), ('kind', kind), ('target', target)):
        if value is not None:
            where.append(f'{column} = ?')
            args.append(value)
    clause = (' WHERE ' + ' AND '.join(where)) if where else ''
    params = tuple(args)
    rows = store.query(f'SELECT * FROM jobs{clause} ORDER BY id DESC LIMIT ? OFFSET ?',
                       params + (limit, offset))
    total = int(store.scalar(f'SELECT COUNT(*) FROM jobs{clause}', params, default=0) or 0)
    return {'items': [_job_from_row(row) for row in rows], 'total': total,
            'limit': limit, 'offset': offset}


def recover_on_start() -> dict:
    """服务启动时调用：残留 running → interrupted（保留排队任务继续执行）。"""
    running = store.query("SELECT id FROM jobs WHERE status = 'running' ORDER BY id")
    interrupted_ids = [int(row['id']) for row in running]
    if interrupted_ids:
        message = ('服务重启：该任务在上次服务退出时仍在执行，已标记为中断；'
                   '可重新提交（run 任务可用 resume 续跑）')
        store.execute("UPDATE jobs SET status = 'interrupted', message = ?, ended_at = ? "
                      "WHERE status = 'running'", (message, store.now_iso()))
        LOG.warning('重启恢复：%d 个运行中任务标记为 interrupted（编号 %s）',
                    len(interrupted_ids), '、'.join(map(str, interrupted_ids)))
    queued = int(store.scalar("SELECT COUNT(*) FROM jobs WHERE status = 'queued'", default=0) or 0)
    _emit_event({'event': 'recover', 'interrupted_ids': interrupted_ids, 'queued': queued})
    if not interrupted_ids:
        LOG.info('重启恢复：无残留运行中任务；%d 个排队任务继续执行', queued)
    else:
        LOG.info('重启恢复：排队任务 %d 个继续执行', queued)
    return {'interrupted': len(interrupted_ids), 'interrupted_ids': interrupted_ids, 'queued': queued}


def start() -> bool:
    """启动后台 worker（server 启动时调用）；已运行返回 False。"""
    return _WORKER.start()


def stop(timeout: float = _STOP_TIMEOUT_S) -> dict:
    """停止后台 worker（服务优雅退出时调用）：运行中任务标 interrupted，最多等待 timeout 秒。"""
    return _WORKER.stop(timeout=timeout)


def worker_status() -> dict:
    """worker 状态（健康检查用）：running_job_id / queued 数量 / 线程是否存活。"""
    return _WORKER.status()


__all__ = ['JobsError', 'KINDS', 'JOB_STATUSES', 'TERMINAL_STATUSES', 'add_listener', 'cancel', 'get',
           'list_jobs', 'recover_on_start', 'remove_listener', 'start', 'stop', 'submit', 'worker_status']

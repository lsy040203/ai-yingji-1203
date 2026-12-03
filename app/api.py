"""HTTP API for the single Agent.

Every request goes through one pipeline:

    request -> Request Gateway (authenticate -> authorize -> rate limit) -> dispatch -> audit

Admission and audit live in app/request_gateway.py; this module only routes
admitted requests to their handlers. `tenant_id` and the data scope are taken
from the authenticated API key only; the request body can neither set nor widen
them. Traces are persisted through the Loop's sink and stay queryable
after a restart.
"""
from __future__ import annotations

import json
import mimetypes
import time
import threading
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .agent.factory import build_service
from .agent.service import AgentService, RunIdInUse
from .agent.session_db import StorageError, StorageOwnershipLost
import sqlite3
from urllib.parse import unquote
from .agent.trace_sink import PersistentTraceSink
from .audit import get_audit_log
from .auth import AuthContext, Role, get_key_manager
from .ops_store import OpsStoreError
from .feedback_store import RATINGS, FeedbackStore
from .ops_report import default_window, report as ops_report
from .rag.service import get_service
from .rate_limiter import RateLimiter
from .request_gateway import Admission, RequestGateway, default_limiter
from .trace_repository import TraceRepository

WEB_ROOT = Path(__file__).resolve().parents[1] / "web"
STATIC = {"/": "index.html", "/index.html": "index.html", "/trace": "trace.html", "/app.js": "app.js",
          "/styles.css": "styles.css", "/telemetry.js": "telemetry.js", "/trace.js": "trace.js",
          # 只读运维状态页（页面本身是静态的，数据接口仍要 Key）
          "/status": "status.html", "/status.js": "status.js"}

# Endpoints that never require a key: liveness + the static web page.
PUBLIC_PATHS = {"/health", "/healthz"} | set(STATIC)


from app.observability.runtime import traced, http_context, current_context

class APIHandler(BaseHTTPRequestHandler):
    service: AgentService | None = None
    sink: PersistentTraceSink | None = None
    limiter: RateLimiter | None = None
    trace_repo: TraceRepository | None = None
    feedback_repo: FeedbackStore | None = None

    # ------------------------------------------------------------------ wiring
    @classmethod
    def svc(cls) -> AgentService:
        if cls.service is None:
            cls.sink = PersistentTraceSink()
            cls.service = build_service(trace_sink=cls.sink)
        return cls.service

    @classmethod
    def rate_limiter(cls) -> RateLimiter:
        if cls.limiter is None:
            cls.limiter = default_limiter()
        return cls.limiter

    @classmethod
    def gateway(cls) -> RequestGateway:
        # 每个请求按当前单例组装：Key 库、审计和限流器都可以单独替换（测试里也是这样换的）
        return RequestGateway(get_key_manager, get_audit_log, cls.rate_limiter(), PUBLIC_PATHS)

    @classmethod
    def traces(cls) -> TraceRepository:
        if cls.trace_repo is None:
            cls.trace_repo = TraceRepository()
        return cls.trace_repo

    @classmethod
    def feedback(cls) -> FeedbackStore:
        if cls.feedback_repo is None:
            cls.feedback_repo = FeedbackStore()
        return cls.feedback_repo

    def log_message(self, fmt: str, *args: Any) -> None:  # keep stdout readable
        pass

    # ------------------------------------------------------------------ helpers
    def _json(self, status: int, payload: dict[str, Any]) -> None:
        if _storage_owner_lost():
            status = 503
            payload = {"error": {"code": "STORAGE_OWNER_LOST",
                                 "message": "会话存储所有权已丢失，请重启服务后重试"}}
        from app.observability.diagnostic import can_read_diagnostics, public_payload
        if not can_read_diagnostics(getattr(self, '_response_auth', None)):
            payload = public_payload(payload)
        self._status_code = status
        body = json.dumps(payload, ensure_ascii=False, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if current_context():
            self.send_header("X-Trace-Id", current_context().trace_id)
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, code: str, message: str, **extra: Any) -> None:
        self._json(status, {"error": {"code": code, "message": message, **extra}})

    def _file(self, name: str) -> None:
        path = WEB_ROOT / name
        if not path.is_file():
            return self._error(404, "NOT_FOUND", "file not found")
        body = path.read_bytes()
        self._status_code = 200
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        if current_context():
            self.send_header("X-Trace-Id", current_context().trace_id)
        self.end_headers()
        self.wfile.write(body)

    # ------------------------------------------------------------------ pipeline
    @traced('app.api.apihandler._handle', 'HTTP请求处理')
    def _handle(self, method: str) -> None:
        """One request: Request Gateway admission -> dispatch, audited either way."""
        path = self.path.split("?", 1)[0]
        gateway = self.gateway()
        admission = Admission(method, path, request_id=self.headers.get("X-Request-Id"),
                              client_ip=self.client_address[0] if self.client_address else None)
        self._status_code = 200
        supervisor = getattr(self, "server", None)
        supervised = isinstance(supervisor, _SupervisedHTTPServer)
        owner_lost = False
        if supervised:
            supervisor.begin_response()
        try:
            if _storage_owner_lost():
                raise StorageOwnershipLost("会话存储所有权已丢失")
            rejection = gateway.admit(admission, self.headers.get("Authorization"))
            if rejection is not None:
                return self._error(rejection.status, rejection.code, rejection.message, **rejection.extra)
            self.rate_limit_info = admission.rate_limit
            return self._dispatch(method, path, admission.auth)
        except StorageOwnershipLost:
            owner_lost = True
            if supervised:
                supervisor.note_owner_lost()
            return self._error(503, "STORAGE_OWNER_LOST", "会话存储所有权已丢失，请重启服务后重试")
        except OpsStoreError:
            code = "AUTH_STORE_UNAVAILABLE" if path == "/v1/auth/keys" else "OPS_STORE_UNAVAILABLE"
            return self._error(503, code, "持久化服务不可用，请在恢复后重试")
        except PermissionError:
            return self._error(403, 'FORBIDDEN', '历史数据范围超出当前授权')
        except (StorageError, sqlite3.Error, OSError):
            return self._error(503, 'SESSION_STORAGE_UNAVAILABLE', '会话存储不可用，请在恢复后重试')
        except Exception:
            return self._error(500, "INTERNAL_ERROR", "请求处理失败，请稍后重试")
        finally:
            try:
                # Release the response before best-effort audit: an OPS write can
                # block even after the owner has been fenced. It must not gate exit.
                try:
                    self.wfile.flush()
                finally:
                    if supervised:
                        supervisor.end_response(owner_lost=owner_lost or _storage_owner_lost())
            finally:
                gateway.record(admission, self._status_code)

    @traced('app.api.apihandler._dispatch', 'HTTP路由分发')
    def _dispatch(self, method: str, path: str, auth: AuthContext | None = None) -> None:
        self._response_auth = auth
        return self._do_GET(path, auth) if method == "GET" else self._do_POST(path, auth)

    # ------------------------------------------------------------------ GET
    @http_context
    def do_GET(self) -> None:
        self._handle("GET")

    @traced('app.api.apihandler._do_get', '读取接口处理')
    def _do_GET(self, path: str, auth: AuthContext | None) -> None:
        if path in STATIC:
            return self._file(STATIC[path])
        if path in ("/health", "/healthz"):
            return self._json(200, {"status": "ok", "service": "ai-yingji-agent"})
        if path == "/v1/status":
            agent = self.svc().agent
            if hasattr(agent, "snapshot_factory"): agent = agent.snapshot_factory()
            return self._json(200, {"service": "ai-yingji-agent", "models": agent.gateway.describe() if agent.gateway else None,
                                    "capabilities": agent.registry.describe(), "references": agent.references.snapshot().meta(),
                                    "rag": agent.registry.get("qa_rag_mcp").service.describe(),
                                    "budget": {"max_loops": agent.config.max_loops, "max_seconds": agent.config.max_seconds},
                                    "tenant": auth.to_dict() if auth else None})
        from app.observability.diagnostic import can_read_diagnostics, read_diagnostics
        if (path == "/v1/trace/latest" or path.startswith("/v1/traces/")) and not can_read_diagnostics(auth):
            return self._error(403, "FORBIDDEN", "仅管理员或显式开发者可查看诊断")
        if path == "/v1/trace/latest":
            # 每个租户只看自己最近的一次运行（admin 也一样；跨租户查看走 /v1/traces/{run_id}）
            latest = self.svc().last_run(auth.tenant_id) if auth else None
            if latest:
                self.svc().storage.authorize_run(latest["run_id"], auth.data_scope() if auth else None)
                latest['diagnostics'] = read_diagnostics(latest.get('trace_id') or latest['run_id'], latest['run_id'])
                from app.observability.diagnostic import Redactor
                latest = Redactor(latest.get('trace_id') or latest['run_id']).clean(latest)
            return self._json(200, latest or {"status": "empty", "message": "暂无 Agent Run"})
        if path.startswith("/v1/traces/"):
            run_id = path[len("/v1/traces/"):].strip("/")
            record = self.svc().storage.get(run_id, auth.tenant_filter() if auth else None)
            if record is None:
                if self.svc().storage.get(run_id) is not None:
                    return self._error(404, 'TRACE_NOT_FOUND', 'no authorized runtime record for this run_id')
                from app.observability.diagnostic import legacy_diagnostic_trace
                status,payload=legacy_diagnostic_trace(run_id,auth,self.svc().storage,self.traces())
                return self._json(status,payload)
            self.svc().storage.authorize_run(run_id, auth.data_scope() if auth else None)
            if record:
                payload = self.svc().storage.trace_payload(record)
                payload['diagnostics'] = read_diagnostics(payload.get('trace_id') or record.get('trace_id') or run_id, run_id)
                from app.observability.diagnostic import Redactor
                payload = Redactor(payload.get('trace_id') or run_id).clean(payload)
                if _query_params(self.path).get('export') == '1':
                    from app.observability.diagnostic import audit_diagnostic_action
                    payload['export_audit_saved'] = audit_diagnostic_action(payload.get('trace_id') or run_id, run_id, 'export', auth.key_id)
                    payload['export_notice'] = '包含该运行的业务结果及获准保存的脱敏诊断正文，请按业务数据权限保管。'
                    if _query_params(self.path).get('format') == 'html':
                        from app.observability.export import export_native_records
                        from app.diagnostics.viewer import render_viewer
                        diagnostic = payload['diagnostics']
                        hooks = export_native_records(diagnostic.get('records',[]))
                        hooks['dropped_calls'] = diagnostic.get('permanent_drop_total', 0)
                        hooks['hook_errors'] = len(diagnostic.get('problems', []))
                        document = {'question':payload.get('question',''), 'result':payload,
                                    'events':[row for row in diagnostic.get('records',[]) if row.get('kind')=='event'],
                                    'hooks':hooks,
                                    'trace_kind':'native', 'mode':'脱敏诊断导出',
                                    'environment':payload['export_notice'], 'diagnostics':diagnostic}
                        body = render_viewer(document).encode('utf-8')
                        self.send_response(200)
                        self.send_header('Content-Type','text/html; charset=utf-8')
                        self.send_header('Content-Length',str(len(body)))
                        self.end_headers(); self.wfile.write(body)
                        return
                return self._json(200, {**payload, 'run': {'run_id':run_id, 'tenant_id':record['tenant_id'], 'status':record['status']}})
        if path == "/v1/audit/events":
            query = _query_params(self.path)
            requested = query.get("tenant_id")
            if auth and requested and not auth.can_access_tenant(requested):
                return self._error(403, "FORBIDDEN", "cannot read audit events of another tenant")
            tenant = requested or (auth.tenant_filter() if auth else None)
            result = get_audit_log().query(tenant_id=tenant, endpoint=query.get("endpoint"),
                                           limit=int(query.get("limit", 100) or 100),
                                           since=float(query["since"]) if query.get("since") else None)
            return self._json(200, {**result, "tenant_id": tenant})
        if path == "/v1/ops/summary":
            # 只读状态页的数据源。租户过滤沿用认证上下文（admin 取全局），
            # 没有 since/until 时默认最近 N 天（默认 7）。
            query = _query_params(self.path)
            try:
                since, until = _window(query)
                top = max(0, int(query.get("top", 10) or 10))
            except ValueError as exc:
                return self._error(400, "INVALID_WINDOW", str(exc))
            tenant = query.get("tenant_id") or (auth.tenant_filter() if auth else None)
            if auth and not auth.can_access_tenant(tenant or ""):
                return self._error(403, "FORBIDDEN", "cannot read ops summary of another tenant")
            data = ops_report(since, until, tenant_id=tenant, top=top)
            if top == 0:
                data.pop("top", None)
            return self._json(200, {**data, "trace_sink": self.sink.stats() if self.sink else None,
                                    "feedback_store": self.feedback().status()})
        if path == "/v1/auth/keys":
            keys = get_key_manager().list_keys(auth.tenant_filter() if auth else None)
            return self._json(200, {"count": len(keys), "keys": keys})
        if path.startswith('/v1/sessions/'):
            session_id = unquote(path[len('/v1/sessions/'):])
            self.svc().storage.authorize_session(auth.tenant_id if auth else 'default', session_id, auth.data_scope() if auth else None)
            try:
                turns = self.svc().sessions.history(session_id, auth.tenant_id if auth else 'default')
                interrupted = self.svc().storage.interrupted_runs(session_id, auth.tenant_id if auth else 'default')
            except StorageOwnershipLost:
                raise
            except (StorageError, sqlite3.Error, OSError) as exc:
                if _storage_owner_lost():
                    raise StorageOwnershipLost("会话存储所有权已丢失") from exc
                return self._error(503, 'SESSION_STORAGE_UNAVAILABLE', '会话读取失败，请在存储恢复后重试')
            return self._json(200, {'session_id': session_id, 'turns': turns, **({'interrupted_runs': interrupted} if interrupted else {})})
        if path.startswith("/v1/agent/"):
            self.svc().storage.authorize_run(path[len("/v1/agent/"):].strip("/"), auth.data_scope() if auth else None)
            record = self.svc().runs.get(path[len("/v1/agent/"):].strip("/"), auth.tenant_filter() if auth else None)
            return self._json(200, record) if record else self._error(404, "RUN_NOT_FOUND", "run not found")
        self._error(404, "NOT_FOUND", "route not found")

    # ------------------------------------------------------------------ POST
    @http_context
    def do_POST(self) -> None:
        self._handle("POST")

    @traced('app.api.apihandler._do_post', '写入接口处理')
    def _do_POST(self, path: str, auth: AuthContext | None) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._error(400, "INVALID_JSON", "invalid JSON")
        if path in ("/v1/agent/run", "/v1/chat"):
            return self._run_agent(payload, auth)
        if path.startswith("/v1/agent/") and path.endswith("/cancel"):
            run_id = path[len("/v1/agent/"):-len("/cancel")].strip("/")
            self.svc().storage.authorize_run(run_id, auth.data_scope() if auth else None)
            result = self.svc().runs.cancel(run_id, payload.get("reason", "user_requested"),
                                            auth.tenant_filter() if auth else None)
            return self._json(200, result) if result else self._error(404, "RUN_NOT_FOUND", "run not found")
        if path.startswith("/v1/agent/") and path.endswith("/feedback"):
            run_id = path[len("/v1/agent/"):-len("/feedback")].strip("/")
            return self._feedback(run_id, payload, auth)
        if path == "/v1/auth/validate":
            return self._json(200, {"valid": True, "auth": auth.to_dict() if auth else None,
                                    "rate_limit": getattr(self, "rate_limit_info", None)})
        if path == "/v1/auth/keys":
            role = payload.get("role", "user")
            try:
                role_enum = Role(str(role))
            except ValueError:
                return self._error(400, "INVALID_ROLE", f"unknown role {role!r}")
            key_id, secret = get_key_manager().generate_key(
                tenant_id=str(payload.get("tenant_id") or (auth.tenant_id if auth else "default")),
                role=role_enum, description=str(payload.get("description") or ""),
                expires_in_days=payload.get("expires_in_days"),
                county_scope=payload.get("county_scope"))
            return self._json(201, {"key_id": key_id, "key_secret": secret,
                                    "authorization": f"Bearer {key_id}:{secret}",
                                    "note": "key_secret 只返回这一次"})
        self._error(404, "NOT_FOUND", "route not found")

    @traced('app.api.apihandler._run_agent', '问答运行入口')
    def _run_agent(self, payload: dict[str, Any], auth: AuthContext | None) -> None:
        question = payload.get("question", "")
        if not isinstance(question, str) or not question.strip():
            return self._error(400, "QUESTION_REQUIRED", "question is required")
        # tenant_id 与数据范围只取自认证上下文；请求体里的同名字段一律忽略。
        # 上一轮上下文由服务端从会话里取，请求体既不能注入也不能覆盖，
        # 否则调用方可以伪造继承条件（例如把继承来的区县换成别人的）。
        context = {k: v for k, v in (payload.get("context") or {}).items()
                   if k not in ("data_scope", "tenant_scope", "caller", "previous_turn", "follow_up",
                                "pending_clarification", "clarification")}
        if auth:
            context.update({"data_scope": auth.data_scope(), "tenant_scope": auth.tenant_scope(), "caller": auth.key_id})
        context["entry_transport"] = "http"
        run_id = payload.get("run_id")
        try:
            # 调用方自带的 run_id 不能与任何已有运行（内存或运维库、任何租户）重复，否则会覆盖别人的记录
            if run_id and (run_id in self.svc().runs or self.traces().run_owner(str(run_id)) is not None):
                return self._error(409, "RUN_ID_IN_USE", "run_id already exists; omit it to let the server generate one",
                                   run_id=run_id)
            result = self.svc().run(question, tenant_id=auth.tenant_id if auth else "default",
                                    session_id=payload.get("session_id"), context=context,
                                    run_id=run_id, request_id=payload.get("request_id"),
                                    trace_id=current_context().trace_id if current_context() else None, entry_reason=payload.get("entry_reason"))
        except RunIdInUse as exc:             # lost a race with a concurrent request using the same id
            return self._error(409, "RUN_ID_IN_USE", str(exc), run_id=exc.run_id)
        except StorageOwnershipLost:
            raise
        except (StorageError, sqlite3.Error, OSError) as exc:
            if _storage_owner_lost():
                raise StorageOwnershipLost("会话存储所有权已丢失") from exc
            return self._error(503, 'SESSION_STORAGE_UNAVAILABLE', '会话保存失败或存储容量已满，请在存储恢复后重试')
        return self._json(200, result)

    @traced('app.api.apihandler._feedback', '运行反馈入口')
    def _feedback(self, run_id: str, payload: dict[str, Any], auth: AuthContext | None) -> None:
        """POST /v1/agent/{run_id}/feedback —— 有用 / 没用反馈。

        归属规则与读 run 一致：运维库里的历史 run 按持久化的 tenant_id 判断，还在内存里
        的运行走 `RuntimeStore`（都带租户过滤）。别人的 run 和根本不存在的 run 一样返回 404，
        调用方无法用状态码探测别的租户有哪些 run_id。
        """
        rating = str(payload.get("rating") or "").strip()
        if rating not in RATINGS:
            return self._error(400, "INVALID_RATING", f"rating must be one of {list(RATINGS)}",
                               got=rating or None)
        comment = payload.get("comment")
        if comment is not None and not isinstance(comment, str):
            return self._error(400, "INVALID_COMMENT", "comment must be a string")
        if not self._run_visible(run_id, auth):
            return self._error(404, "RUN_NOT_FOUND", "run not found")
        store = self.feedback()
        if not store.available:
            return self._error(503, "FEEDBACK_UNAVAILABLE", "ops database is not configured; feedback cannot be stored")
        # 反馈的 tenant_id 记“被反馈的那个 run 属于谁”，而不是“谁提交的”：admin 可以给
        # 任何租户的运行留言（读权限本来就允许），但周报按租户统计时这份反馈必须算在
        # 运行所属的租户名下，否则 admin 一点按钮就把别人的数据算进自己的好评率。
        owner = self.traces().run_owner(run_id)
        tenant_id = owner if owner not in (None, "") else (auth.tenant_id if auth else "default")
        key_id = auth.key_id if auth else None
        if not store.save(run_id, tenant_id, key_id, rating, comment):
            return self._error(503, "FEEDBACK_UNAVAILABLE", "feedback was not stored; please retry")
        saved = store.get(run_id)
        return self._json(200, {"status": "recorded", "run_id": run_id, "rating": rating,
                                "comment": (saved.comment if saved else comment),
                                "ts": saved.ts if saved else None, "tenant_id": tenant_id})

    @traced('app.api.apihandler._run_visible', '运行可见性校验')
    def _run_visible(self, run_id: str, auth: AuthContext | None) -> bool:
        """这个 run 对本调用方可见吗（沿用 Trace 归属 + RuntimeStore 规则）。"""
        if not run_id:
            return False
        try:
            self.svc().storage.authorize_run(run_id, auth.data_scope() if auth else None)
        except PermissionError:
            return False
        owner = self.traces().run_owner(run_id)          # 已落运维库的历史运行
        if owner is not None:
            return auth.can_access_tenant(owner) if auth else owner == ""
        record = self.svc().runs.get(run_id, auth.tenant_filter() if auth else None)   # 内存里还在跑的
        return record is not None


def _query_params(path: str) -> dict[str, str]:
    if "?" not in path:
        return {}
    return {k: v for k, v in (pair.split("=", 1) for pair in path.split("?", 1)[1].split("&") if "=" in pair)}


def _window(query: dict[str, str]) -> tuple[float, float]:
    """`/v1/ops/summary` 的时间窗：显式 since/until 优先，否则最近 N 天（默认 7）。"""
    if query.get("since") or query.get("until"):
        try:
            since = float(query["since"]) if query.get("since") else 0.0
            until = float(query["until"]) if query.get("until") else time.time()
        except ValueError as exc:
            raise ValueError(f"since/until must be epoch seconds: {exc}") from exc
        if until <= since:
            raise ValueError("until must be greater than since")
        return since, until
    try:
        days = max(1, int(query.get("days", 7) or 7))
    except ValueError as exc:
        raise ValueError(f"days must be an integer: {exc}") from exc
    return default_window(days)


def _storage_owner_lost() -> bool:
    # Inspect an existing service only; health/static requests must not create it.
    return bool(getattr(getattr(APIHandler.service, "storage", None), "ownership_lost", False))


class StorageOwnerExit(SystemExit):
    """Fatal owned-server exit; only the CLI process installs a bounded exit guard."""


# Time allowed to flush an in-flight failure response after fencing, not a request timeout.
OWNER_LOSS_RESPONSE_GRACE_SECONDS = 2.0


class _SupervisedHTTPServer(ThreadingHTTPServer):
    def __init__(self, *args, **kwargs):
        self._init_supervision()
        super().__init__(*args, **kwargs)

    def _init_supervision(self):
        self._response_lock = threading.Lock()
        self._active_responses = 0
        self._fatal_response_finished = False
        self._owner_lost_at = None

    def note_owner_lost(self):
        with self._response_lock:
            if self._owner_lost_at is None:
                self._owner_lost_at = time.monotonic()

    def begin_response(self):
        with self._response_lock:
            self._active_responses += 1

    def end_response(self, *, owner_lost):
        with self._response_lock:
            self._active_responses -= 1
            self._fatal_response_finished |= owner_lost

    def service_actions(self):
        with self._response_lock:
            if _storage_owner_lost() and self._owner_lost_at is None:
                self._owner_lost_at = time.monotonic()
            lost = self._owner_lost_at is not None
            grace_expired = lost and time.monotonic() - self._owner_lost_at >= OWNER_LOSS_RESPONSE_GRACE_SECONDS
            fatal = self._fatal_response_finished or (lost and self._active_responses == 0) or grace_expired
        if fatal:
            raise StorageOwnershipLost("会话存储所有权丢失，服务必须重启")


@traced('app.api.serve', 'HTTP服务启动')
def serve(host: str = "127.0.0.1", port: int = 8000) -> None:
    server = _SupervisedHTTPServer((host, port), APIHandler)
    print(f"AI Yingji Agent listening on http://{host}:{port}")
    try:
        server.serve_forever(poll_interval=0.1)
    except StorageOwnershipLost:
        print("STORAGE_OWNER_LOST: 服务已停止，请由进程管理器或管理员重启。", file=sys.stderr, flush=True)
        raise StorageOwnerExit(1) from None
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

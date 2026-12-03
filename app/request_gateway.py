"""Request Gateway: admission for every HTTP request.

    authenticate -> authorize -> rate limit -> [handler] -> audit

The HTTP layer (app/api.py) hands each request to `admit()` before any handler
runs and to `record()` after the response is written. A request stopped here
never reaches the Agent or a model, and it is audited either way. `tenant_id`
and the data scope come only from the authenticated API key.

The key manager and audit log are passed in as providers and resolved per call,
so the gateway can be exercised without a socket or an ops database.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Collection

from .audit import AuditEvent, AuditLog
from .auth import APIKeyManager, AuthContext, Permission, extract_api_key
from .ops_store import OpsStoreError
from .rate_limiter import DEFAULT_RULES, RateLimiter, RateLimitRule

# Exact-path permissions; dynamic paths are resolved in `permission_for`.
ENDPOINT_PERMISSIONS: dict[str, Permission | None] = {
    "/v1/agent/run": Permission.AGENT_RUN,
    "/v1/chat": Permission.AGENT_RUN,
    "/v1/status": Permission.CONFIG_READ,
    "/v1/trace/latest": Permission.TRACE_READ,
    "/v1/audit/events": Permission.MONITOR_READ,
    "/v1/ops/summary": Permission.MONITOR_READ,   # 只读状态页
    "/v1/auth/validate": None,               # any authenticated caller
    "/v1/auth/keys": Permission.KEY_MANAGE,  # admin only
}
# Rate-limit rule per endpoint (按租户 + 调用方 + 接口限流).
ENDPOINT_RULES: dict[str, str] = {
    "/v1/agent/run": "endpoint:agent_run",
    "/v1/chat": "endpoint:agent_run",
}
TENANT_RULE = "tenant:default"
DEFAULT_ENDPOINT_RULE = "endpoint:default"


from app.observability.runtime import traced

def endpoint_key(method: str, path: str) -> str:
    """Stable endpoint name for rate limiting and audit grouping (path params collapsed)."""
    if path.startswith("/v1/sessions/") and method == "GET":
        return "/v1/sessions/{session_id}"
    if path.startswith("/v1/agent/") and path.endswith("/cancel"):
        return "/v1/agent/{run_id}/cancel"
    if path.startswith("/v1/agent/") and path.endswith("/feedback"):
        return "/v1/agent/{run_id}/feedback"
    if path.startswith("/v1/agent/") and method == "GET":
        return "/v1/agent/{run_id}"
    if path.startswith("/v1/traces/") and method == "GET":
        return "/v1/traces/{run_id}"
    return path


def permission_for(endpoint: str) -> tuple[Permission | None, bool]:
    """(required permission, endpoint known) for an endpoint name."""
    if endpoint in ENDPOINT_PERMISSIONS:
        return ENDPOINT_PERMISSIONS[endpoint], True
    if endpoint == "/v1/sessions/{session_id}":
        return Permission.AGENT_STATUS, True
    if endpoint == "/v1/agent/{run_id}":
        return Permission.AGENT_STATUS, True
    if endpoint == "/v1/agent/{run_id}/cancel":
        return Permission.AGENT_CANCEL, True
    if endpoint == "/v1/agent/{run_id}/feedback":
        return Permission.AGENT_FEEDBACK, True
    if endpoint == "/v1/traces/{run_id}":
        return Permission.TRACE_READ, True
    return None, False


def default_limiter() -> RateLimiter:
    """租户每分钟 100 次；同一租户 + Key + 接口：提问 10 次、法规问答 50 次、其余 60 次。"""
    rules = dict(DEFAULT_RULES)
    rules.setdefault(DEFAULT_ENDPOINT_RULE, RateLimitRule(max_requests=60, window_seconds=60))
    return RateLimiter(rules)


def audit_status(code: int, decision: str) -> str:
    if decision == "rate_limited":
        return "rate_limited"
    if decision == "rejected":
        return "denied"
    return "ok" if code < 400 else "error"


@dataclass
class Rejection:
    """A request stopped by the gateway: HTTP status plus the fields of the `{"error": {...}}` body."""
    status: int
    code: str
    message: str
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class Admission:
    """One request's pass through the gateway; `record()` turns it into an audit event."""
    method: str
    path: str
    request_id: str | None = None
    client_ip: str | None = None
    auth: AuthContext | None = None
    decision: str = "allowed"           # allowed | rejected | rate_limited | unavailable
    reason: str | None = None
    rate_limit: dict[str, Any] | None = None
    endpoint: str = field(init=False, default="")
    started: float = field(init=False, default_factory=time.monotonic)

    def __post_init__(self) -> None:
        self.endpoint = endpoint_key(self.method, self.path)
        self.request_id = self.request_id or f"req_{uuid.uuid4().hex[:10]}"


class RequestGateway:
    def __init__(self, key_manager: Callable[[], APIKeyManager], audit_log: Callable[[], AuditLog],
                 limiter: RateLimiter, public_paths: Collection[str] = ()):
        self._key_manager = key_manager
        self._audit_log = audit_log
        self.limiter = limiter
        self.public_paths = frozenset(public_paths)

    @traced('app.request_gateway.requestgateway.admit', '请求准入')
    def admit(self, admission: Admission, authorization: str | None) -> Rejection | None:
        """Authenticate -> authorize -> rate limit. None means the request may be dispatched."""
        if admission.path in self.public_paths:
            return None

        parsed = extract_api_key(authorization)
        try:
            auth = self._key_manager().authenticate(*parsed) if parsed else None
        except OpsStoreError:
            return self._reject(admission, "unavailable", "API key store unavailable",
                                503, "AUTH_STORE_UNAVAILABLE",
                                "API key store unavailable; retry after recovery")
        if auth is None:
            return self._reject(admission, "rejected", "missing or invalid API key",
                                401, "UNAUTHORIZED", "missing or invalid API key",
                                hint="Authorization: Bearer <key_id>:<key_secret>")
        admission.auth = auth

        required, known = permission_for(admission.endpoint)
        if not known:
            return self._reject(admission, "rejected", "unknown route", 404, "NOT_FOUND", "route not found")
        if required is not None and not auth.has_permission(required):
            return self._reject(admission, "rejected", f"role {auth.role.value} lacks {required.value}",
                                403, "FORBIDDEN", f"role '{auth.role.value}' is not allowed to call {admission.endpoint}",
                                required_permission=required.value)

        allowed, info = self._check_rate_limit(auth, admission.endpoint)
        if not allowed:
            return self._reject(admission, "rate_limited", f"rate limit {info.get('rule')}",
                                429, "RATE_LIMITED", "too many requests", limit=info.get("rule"),
                                reset_in=info.get("reset_in"), retry_after_s=info.get("reset_in"))
        admission.rate_limit = info
        return None

    @traced('app.request_gateway.requestgateway.record', '请求审计记录')
    def record(self, admission: Admission, status_code: int) -> None:
        """Audit the request, admitted or not; AuditLog degrades to memory instead of raising."""
        auth = admission.auth
        self._audit_log().record(AuditEvent(
            method=admission.method, endpoint=admission.endpoint,
            status=audit_status(status_code, admission.decision), status_code=status_code,
            request_id=admission.request_id, key_id=auth.key_id if auth else None,
            tenant_id=auth.tenant_id if auth else None,
            caller=f"{auth.key_id}({auth.role.value})" if auth else None,
            latency_ms=int((time.monotonic() - admission.started) * 1000),
            decision=admission.decision, reason=admission.reason, client_ip=admission.client_ip,
            detail={"path": admission.path, "scope": auth.data_scope() if auth else None}))

    @traced('app.request_gateway.requestgateway._check_rate_limit', '租户与接口限流')
    def _check_rate_limit(self, auth: AuthContext, endpoint: str) -> tuple[bool, dict[str, Any]]:
        # 租户级 +（租户|调用方|接口）级
        allowed, info = self.limiter.check(auth.tenant_id, TENANT_RULE)
        if not allowed:
            return False, info
        return self.limiter.check(f"{auth.tenant_id}|{auth.key_id}|{endpoint}",
                                  ENDPOINT_RULES.get(endpoint, DEFAULT_ENDPOINT_RULE))

    @staticmethod
    @traced('app.request_gateway.requestgateway._reject', '请求拒绝')
    def _reject(admission: Admission, decision: str, reason: str, status: int, code: str, message: str,
                **extra: Any) -> Rejection:
        admission.decision, admission.reason = decision, reason
        return Rejection(status, code, message, extra)

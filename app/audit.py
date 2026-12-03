"""Audit trail for the HTTP API.

Every request that reaches the API is recorded with caller, tenant, endpoint,
status, latency and — when it was refused — the reason. Events go to the
`audit_events` table of the ops database; when that database is unreachable the
event is kept in a bounded in-memory ring instead so the request still succeeds
and `/v1/audit/events` keeps returning something useful.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from typing import Any

from .ops_store import OpsStore, OpsStoreError

log = logging.getLogger(__name__)

INSERT_SQL = (
    "INSERT INTO audit_events (ts, request_id, key_id, tenant_id, caller, method, endpoint, status,"
    " status_code, latency_ms, decision, reason, client_ip, detail)"
    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
COLUMNS = ("event_id", "ts", "request_id", "key_id", "tenant_id", "caller", "method", "endpoint", "status",
           "status_code", "latency_ms", "decision", "reason", "client_ip", "detail")


from app.observability.runtime import traced

@dataclass
class AuditEvent:
    method: str
    endpoint: str
    status: str                      # ok | denied | rate_limited | error
    status_code: int
    ts: float = field(default_factory=time.time)
    request_id: str | None = None
    key_id: str | None = None
    tenant_id: str | None = None
    caller: str | None = None
    latency_ms: int | None = None
    decision: str | None = None      # allowed | rejected
    reason: str | None = None
    client_ip: str | None = None
    detail: dict[str, Any] | None = None

    def to_row(self) -> tuple:
        d = asdict(self)
        return (d["ts"], d["request_id"], d["key_id"], d["tenant_id"], d["caller"], d["method"], d["endpoint"],
                d["status"], d["status_code"], d["latency_ms"], d["decision"], (d["reason"] or "")[:255],
                d["client_ip"], json.dumps(d["detail"], ensure_ascii=False, default=str) if d["detail"] else None)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class AuditLog:
    """Write-through audit log: MySQL ops DB first, bounded memory as the degraded path."""

    def __init__(self, store: OpsStore | None = None, memory_limit: int = 500):
        self.store = store or OpsStore()
        self._memory: deque[dict[str, Any]] = deque(maxlen=memory_limit)
        self._lock = threading.Lock()
        self.written = 0
        self.degraded = 0

    @traced('app.audit.auditlog.record', '写入审计事件')
    def record(self, event: AuditEvent) -> bool:
        """Never raises: a failing audit write must not fail the answer."""
        if self.store.available:
            try:
                self.store.execute(INSERT_SQL, event.to_row())
                self.written += 1
                return True
            except OpsStoreError as exc:
                self.degraded += 1
                log.warning("audit write failed, kept in memory: %s", exc)
        else:
            self.degraded += 1
        with self._lock:
            self._memory.append(event.to_dict())
        return False

    @traced('app.audit.auditlog.query', '查询审计事件')
    def query(self, tenant_id: str | None = None, endpoint: str | None = None, limit: int = 100,
              since: float | None = None) -> dict[str, Any]:
        limit = max(1, min(int(limit or 100), 1000))
        if self.store.available:
            where, params = ["1 = 1"], []
            if tenant_id:
                where.append("tenant_id = %s")
                params.append(tenant_id)
            if endpoint:
                where.append("endpoint = %s")
                params.append(endpoint)
            if since:
                where.append("ts >= %s")
                params.append(float(since))
            params.append(limit)
            try:
                rows = self.store.execute(
                    f"SELECT {', '.join(COLUMNS)} FROM audit_events WHERE {' AND '.join(where)}"
                    " ORDER BY ts DESC LIMIT %s", params, fetch=True)
                return {"source": "mysql", "count": len(rows), "events": [_decode(r) for r in rows]}
            except OpsStoreError as exc:
                log.warning("audit query failed, falling back to memory: %s", exc)
        with self._lock:
            events = [e for e in reversed(self._memory)
                      if (not tenant_id or e.get("tenant_id") == tenant_id)
                      and (not endpoint or e.get("endpoint") == endpoint)
                      and (not since or (e.get("ts") or 0) >= since)]
        return {"source": "memory", "count": len(events[:limit]), "events": events[:limit]}

    def stats(self) -> dict[str, Any]:
        return {"written": self.written, "degraded": self.degraded, "memory_buffer": len(self._memory),
                "store": self.store.health()}


def _decode(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    if isinstance(out.get("detail"), (str, bytes)):
        try:
            out["detail"] = json.loads(out["detail"])
        except (json.JSONDecodeError, TypeError):
            pass
    return out


@lru_cache(maxsize=1)
def get_audit_log() -> AuditLog:
    return AuditLog()

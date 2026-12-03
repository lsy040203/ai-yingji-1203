"""Structured trace events.

Events stay in memory for the response; an optional sink receives each event
as it is emitted (the persistent TraceRepository plugs in here).
"""
from __future__ import annotations

from app.observability.runtime import traced, current_context
from app.observability.collector_core import EVENT_NAMES_ZH

import contextvars
import contextlib
import json
import threading
import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError as WriteTimeout
from contextvars import copy_context

_WRITERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="trace-writer")
_WRITE_SLOTS = threading.BoundedSemaphore(4)
import time
from typing import Any, Callable

Sink = Callable[[dict[str, Any]], None]


def summarize(value: Any, max_chars: int = 400) -> Any:
    """Keep trace payloads small: long strings and big lists are truncated."""
    if isinstance(value, str):
        return value if len(value) <= max_chars else value[:max_chars] + f"…(+{len(value) - max_chars})"
    if isinstance(value, list):
        head = [summarize(v, max_chars) for v in value[:5]]
        return head + ([f"…(+{len(value) - 5} items)"] if len(value) > 5 else [])
    if isinstance(value, dict):
        return {k: summarize(v, max_chars) for k, v in value.items()}
    return value


_durable = contextvars.ContextVar('durable_trace', default=None)

class DeferredEvents(list):
    def __init__(self):
        super().__init__()
        self.committed = False
        self.lock = threading.Lock()

    def defer(self, item):
        with self.lock:
            if self.committed: return False
            self.append(item)
            return True

    def seal(self):
        with self.lock:
            self.committed = True
            return list(self)

@contextlib.contextmanager
def durable_trace(store, run_id):
    deferred = DeferredEvents()
    marker = _durable.set((store, run_id, deferred, []))
    from app.observability.runtime import observe_failures
    def failed(reason):
        if hasattr(deferred,'trace'): deferred.trace.collection_error(reason)
    try:
        with observe_failures(failed): yield deferred
    finally: _durable.reset(marker)

def bind_durable_state(state):
    durable = _durable.get()
    if durable: durable[3][:] = [state]

class Trace:
    def __init__(self, trace_id: str, run_id: str, sink: Sink | None = None, *, diagnostic=None):
        self.trace_id, self.run_id = trace_id, run_id
        self.events: list[dict[str, Any]] = []
        self._sink = sink
        from app.observability.diagnostic import new_session
        self._diagnostic = diagnostic if diagnostic is not None else new_session(trace_id, run_id)
        self._lock = threading.Lock()
        self._seq = 0
        # Writes not confirmed within the per-event wait; confirmed or reported by settle().
        self._pending: list[Any] = []
        self._t0 = time.monotonic()
        self.phase = "NEW"
        self._durable = _durable.get()
        if self._durable: self._durable[2].trace = self

    def bind(self, task_id, attempt_id, deadline=None, token=None):
        closed = threading.Event()
        def emit(event, **payload):
            terminal = self.phase in {'SUCCEEDED','PARTIAL','FAILED','WAITING_INPUT','CANCELLED','BUDGET_EXCEEDED'}
            return self.emit(event, **{**payload, 'task_id': task_id, 'task_attempt_id': attempt_id, 'attempt_id': payload.get('attempt_id', attempt_id),
                                     'adopted': payload.get('adopted', True) and not closed.is_set() and not terminal and (deadline is None or time.monotonic() < deadline) and not (token and token.cancelled)})
        emit.close = closed.set
        return emit

    @traced('agent.trace.Trace.emit', '记录业务追踪事件')
    def emit(self, event: str, _sink_only: bool = False, **payload: Any) -> dict[str, Any]:
        """Emit one event.

        `_sink_only=True` sends the record to the sink but keeps it out of the
        in-memory list that the HTTP response returns. The trace sink uses it for
        `answer.text`: the ops database needs the answer text for the trial
        reports, while the response already carries `answer` and must not grow
        by another copy of it.
        """
        diagnostic_body = payload.pop("_diagnostic_body", None)
        if event.startswith('llm.'):
            from app.observability.integration import _snapshot
            task_attempt = payload.get('task_attempt_id') or _snapshot().get('attempt_id')
            model_attempt = payload.get('model_attempt_id')
            if model_attempt is None and payload.get('attempt_id') != task_attempt:
                model_attempt = payload.get('attempt_id')
            payload.update(model_attempt_id=model_attempt, attempt_id=task_attempt)
        with self._lock:
            self._seq += 1
            # node_zh comes from the single event label map, so API responses, stored traces and
            # evaluation records all carry the Chinese node name; an unlisted event stays visible.
            record = {"seq": self._seq, "event": event, "node_zh": EVENT_NAMES_ZH.get(event, "未登记事件"),
                      "run_id": self.run_id, "trace_id": self.trace_id, "phase": self.phase,
                      "t_ms": int((time.monotonic() - self._t0) * 1000), **payload}
            node_context = current_context()
            if node_context:
                record.update(node_trace_id=node_context.trace_id, node_span_id=node_context.span_id)
            if not _sink_only:
                self.events.append(record)
        if self._diagnostic is not None:
            self._diagnostic.record(record, diagnostic_body)
        durable = self._durable or _durable.get()
        if durable and durable[1] == self.run_id:
            terminal = self.phase in {'SUCCEEDED','PARTIAL','FAILED','WAITING_INPUT','CANCELLED','BUDGET_EXCEEDED'}
            if terminal and durable[2].defer((record, self.deliver_sink)):
                return record
            state = durable[3][0] if durable[3] else None
            snapshot = {'status': 'running', 'plan': state.plan.to_dict() if state.plan else None} if state else None
            self.bounded_write(lambda: durable[0].event(record, snapshot))
        self.deliver_sink(record)
        return record

    def bounded_write(self, callback, report=True):
        if not _WRITE_SLOTS.acquire(blocking=False):
            if report: self.collection_error('observation writer capacity exhausted')
            return
        context = copy_context()
        def write():
            try: return context.run(callback)
            finally: _WRITE_SLOTS.release()
        try:
            future = _WRITERS.submit(write)
        except Exception as exc:
            _WRITE_SLOTS.release()
            if report: self.collection_error(type(exc).__name__)
            return
        try:
            if future.result(timeout=max(.001, min(.1, float(os.getenv('TRACE_WRITE_TIMEOUT_MS', '20')) / 1000))) is False:
                if report: self.collection_error('observation sink reported failure')
        except WriteTimeout:
            # Still running in the worker: not a loss yet. settle() confirms it before the response.
            if report:
                with self._lock: self._pending.append(future)
        except Exception as exc:
            if report: self.collection_error(type(exc).__name__)

    def settle(self, budget_s: float | None = None) -> int:
        """Wait (bounded, shared budget) for writes that outlived the per-event wait.

        Only writes still unfinished at the deadline, or finished with a failure, are
        reported as collection errors, so the trace reflects real gaps rather than slow
        but successful writes. Returns the number of writes reported.
        """
        if budget_s is None:
            budget_s = max(0.0, float(os.getenv('TRACE_SETTLE_BUDGET_MS', '500')) / 1000)
        with self._lock:
            pending, self._pending = self._pending, []
        deadline = time.monotonic() + budget_s
        reported = 0
        for future in pending:
            try:
                if future.result(timeout=max(0.0, deadline - time.monotonic())) is False:
                    self.collection_error('observation sink reported failure'); reported += 1
            except WriteTimeout:
                self.collection_error('observation write still pending at run end; worker not terminated'); reported += 1
            except Exception as exc:
                self.collection_error(type(exc).__name__); reported += 1
        return reported

    def deliver_sink(self, record):
        if self._sink:
            self.bounded_write(lambda: self._sink(record))

    def collection_error(self, reason):
        with self._lock:
            self._seq += 1
            record = {"seq": self._seq, "event": "trace.collection.error", "node_zh": EVENT_NAMES_ZH["trace.collection.error"],
                      "run_id": self.run_id, "trace_id":self.trace_id,
                      "incomplete": True, "dropped_events": 0 if "pending" in reason else 1,
                      "pending_events": int("pending" in reason), "reason": reason}
            self.events.append(record)
        if self._durable:
            if self._durable[2].defer((record, None)): return
            self.bounded_write(lambda: self._durable[0].event(record), report=False)

    def to_list(self) -> list[dict[str, Any]]:
        return json.loads(json.dumps(self.events, ensure_ascii=False, default=str))

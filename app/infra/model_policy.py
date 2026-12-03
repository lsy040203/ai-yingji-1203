"""Trusted process policy; never read request context for execution policy."""
from app.observability.runtime import traced
import os
from contextvars import ContextVar
from contextlib import contextmanager

_rules_snapshot = ContextVar("rules_snapshot", default=None)

@contextmanager
def pinned_policy():
    value = _rules_snapshot.get()
    marker = _rules_snapshot.set(os.getenv("AI_YINGJI_RULE_TEST_MODE") == "1" if value is None else value)
    try: yield
    finally: _rules_snapshot.reset(marker)

model_deadline = ContextVar("model_deadline", default=None)
model_cancel_token = ContextVar("model_cancel_token", default=None)

def check_cancel():
    token = model_cancel_token.get()
    if token is not None: token.throw_if_cancelled()

@traced("infra.model_policy.rules_enabled", "检查可信规则测试策略")
def rules_enabled() -> bool:
    value = _rules_snapshot.get()
    return os.getenv("AI_YINGJI_RULE_TEST_MODE") == "1" if value is None else value


model_event_emit = ContextVar("model_event_emit", default=None)

@contextmanager
def observed_attempt(route, model, backend, budget_s, retry=0, *, request=None):
    import time, uuid
    emit = model_event_emit.get()
    details = dict(route=route, model=model, backend=backend, budget_s=budget_s, retry=retry,
                   attempt_id=uuid.uuid4().hex, started_at=time.time())
    details.update(model_attempt_id=details['attempt_id'], requested_model=model, actual_model=None)
    def observe(event, **payload):
        if emit:
            try: emit(event, **payload)
            except Exception: details['observation_error'] = True
    status = 'success'
    observe('llm.attempt.started', _diagnostic_body={'request':request}, **details)
    try:
        yield details
    except BaseException:
        status = 'failed'
        raise
    finally:
        token = model_cancel_token.get()
        adopted = not (token and token.cancelled) and (model_deadline.get() is None or time.monotonic() < model_deadline.get())
        usage = details.pop('usage', {'prompt_tokens':None,'completion_tokens':None})
        response = details.pop('response', {'available':False})
        observe('llm.called', **details, status=status, adopted=adopted, ended_at=time.time(),
                _diagnostic_body={'response':response},
                latency_ms=int((time.time()-details['started_at'])*1000), usage=usage)

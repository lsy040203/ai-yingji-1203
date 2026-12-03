"""Budget, cancellation and per-step timeouts for the single Agent Loop.

Every step that may block (skill calls, capability calls, model polishing) runs
through `run_step`: the work executes on a worker thread while the Loop waits
in short slices, so a cancel request is honoured within ~0.1s even if a model
call is still in flight. A timed-out or cancelled worker is abandoned, not
killed; its own HTTP/DB timeout ends it.
"""
from __future__ import annotations

from app.observability.runtime import traced, submit_with_context

import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, TypeVar

import yaml

from ..infra.settings import ROOT

T = TypeVar("T")
_POOL = ThreadPoolExecutor(max_workers=32, thread_name_prefix="agent-step")
POLL_S = 0.1


class CancellationRequested(Exception):
    def __init__(self, reason: str = "user_requested"):
        self.reason = reason
        super().__init__(reason)


class StepTimeout(Exception):
    def __init__(self, step: str, timeout_s: float):
        self.step, self.timeout_s = step, timeout_s
        super().__init__(f"{step} timed out after {timeout_s:.1f}s")


class CancellationToken:
    """Thread-safe cancellation signal shared by an Agent Run and its caller."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._reason = "user_requested"

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str:
        return self._reason

    def cancel(self, reason: str = "user_requested") -> None:
        self._reason = reason or "user_requested"
        self._event.set()

    def wait(self, timeout):
        self._event.wait(timeout)
        self.throw_if_cancelled()

    def throw_if_cancelled(self) -> None:
        if self.cancelled:
            raise CancellationRequested(self.reason)


class Deadline:
    def __init__(self, max_seconds: float):
        self.max_seconds = max_seconds
        self.started = time.monotonic()

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started

    @property
    def remaining(self) -> float:
        return max(0.0, self.max_seconds - self.elapsed)

    @property
    def expired(self) -> bool:
        return self.remaining <= 0

    def clamp(self, timeout_s: float) -> float:
        return max(0.0, min(timeout_s, self.remaining))


@traced('agent.control.run_step', '执行受预算约束的步骤')
def run_step(fn: Callable[[], T], timeout_s: float, token: CancellationToken, step: str) -> T:
    """Run fn on a worker thread; raise StepTimeout or CancellationRequested instead of waiting forever."""
    token.throw_if_cancelled()
    if timeout_s <= 0:
        raise StepTimeout(step, 0)
    from ..infra.model_policy import model_deadline, model_cancel_token
    deadline = time.monotonic() + timeout_s
    inherited = model_deadline.get()
    if inherited is not None:
        deadline = min(deadline, inherited)
    handle = model_deadline.set(deadline)
    cancel_handle = model_cancel_token.set(token)
    try:
        future = submit_with_context(_POOL, fn)
    finally:
        model_deadline.reset(handle)
        model_cancel_token.reset(cancel_handle)
    while True:
        try:
            result = future.result(timeout=min(POLL_S, max(0.0, deadline - time.monotonic())))
            token.throw_if_cancelled()
            if time.monotonic() >= deadline:
                raise StepTimeout(step, timeout_s)
            return result
        except FutureTimeout:
            if token.cancelled:
                future.cancel()
                raise CancellationRequested(token.reason)
            if time.monotonic() >= deadline:
                future.cancel()
                raise StepTimeout(step, timeout_s)
            if future.done():
                raise
        except BaseException:
            token.throw_if_cancelled()
            if time.monotonic() >= deadline:
                raise StepTimeout(step, timeout_s)
            raise


@dataclass(frozen=True)
class AgentConfig:
    max_loops: int
    max_seconds: float
    max_replans: int
    intent_timeout_s: float
    routing_timeout_s: float
    agent_timeout_s: float
    compose_timeout_s: float
    compose_max_chars: int
    tasks: dict[str, dict[str, Any]]

    def task_defaults(self, capability: str) -> dict[str, Any]:
        return {"timeout_ms": 15000, "max_retries": 1, **self.tasks.get(capability, {})}


@lru_cache(maxsize=1)
@traced('agent.control.load_agent_config', '加载智能体预算配置')
def load_agent_config(path: Path | None = None) -> AgentConfig:
    raw = yaml.safe_load((path or ROOT / "config/agent.yaml").read_text(encoding="utf-8"))
    loop, steps = raw["loop"], raw["steps"]
    return AgentConfig(int(loop["max_loops"]), float(loop["max_seconds"]), int(loop.get("max_replans", 1)),
                       float(steps["intent_timeout_s"]), float(steps["routing_timeout_s"]),
                       float(steps.get("agent_timeout_s", 25)), float(steps["compose_timeout_s"]),
                       int(steps.get("compose_max_chars", 400)), raw.get("tasks", {}))

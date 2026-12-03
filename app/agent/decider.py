"""DECIDE step of the single Agent Loop.

Decisions depend only on task dependencies, task status and call status; the
decider never judges answer content.
"""
from __future__ import annotations

from app.observability.runtime import traced

from dataclasses import dataclass
from typing import Literal

from .control import Deadline
from .state import AgentState, Task

DecisionKind = Literal["act", "retry", "clarify", "replan", "integrate", "fail", "budget_exceeded"]


@dataclass
class Decision:
    kind: DecisionKind
    reason: str
    task: Task | None = None


class Decider:
    def __init__(self, max_loops: int, max_replans: int):
        self.max_loops, self.max_replans = max_loops, max_replans

    @traced('agent.decider.Decider.decide', '决策执行重试或结束')
    def decide(self, state: AgentState, deadline: Deadline) -> Decision:
        tasks = state.plan.tasks if state.plan else []

        retryable = any(t.status == "failed" and t.observation and t.observation.retryable
                        and t.retry_count < t.max_retries for t in tasks)
        if not retryable or state.run.loop_count >= self.max_loops:
            self.refresh(tasks)
        terminal = all(t.status in ("succeeded", "partial", "failed", "cancelled", "skipped") for t in tasks)
        clarify = any(t.observation and t.observation.status == "need_clarify" for t in tasks)
        if terminal and not retryable and not clarify and not deadline.expired and state.run.loop_count <= self.max_loops:
            return Decision("integrate", "all tasks terminal")
        if state.run.loop_count >= self.max_loops:
            return Decision("budget_exceeded", f"max_loops={self.max_loops} reached")
        if deadline.expired:
            return Decision("budget_exceeded", f"max_seconds={deadline.max_seconds:.0f} reached")

        for t in tasks:
            if t.status == "failed" and t.observation and t.observation.retryable and t.retry_count < t.max_retries:
                return Decision("retry", f"retryable error {t.error.get('code') if t.error else ''}; retry {t.retry_count + 1}/{t.max_retries}", t)

        for t in tasks:
            if t.observation and t.observation.status == "need_clarify":
                return Decision("clarify", f"task {t.task_id} needs user input", t)

        self.refresh(tasks)
        ready = next((t for t in tasks if t.status == "ready"), None)
        if ready:
            return Decision("act", "dependencies satisfied", ready)
        if all(t.status in ("succeeded", "partial", "failed", "cancelled", "skipped") for t in tasks):
            return Decision("integrate", "all tasks terminal")
        if state.run.replan_count < self.max_replans:
            return Decision("replan", "unfinished tasks but none ready")
        return Decision("fail", "unfinished tasks, none ready and replan budget used")

    @staticmethod
    @traced('agent.decider.Decider.refresh', '更新任务依赖状态')
    def refresh(tasks: list[Task]) -> None:
        """pending -> ready when all dependencies succeeded; -> failed when one failed."""
        by_id = {t.task_id: t for t in tasks}
        changed = True
        while changed:
            changed = False
            for t in tasks:
                if t.status != "pending":
                    continue
                deps = [by_id.get(d) for d in t.depends_on]
                if any(d is None or d.status in ("partial", "failed", "cancelled", "skipped") for d in deps):
                    t.status = "failed"
                    t.error = {"code": "DEPENDENCY_FAILED", "message": f"upstream task failed: {t.depends_on}", "retryable": False}
                    changed = True
                elif all(d.status == "succeeded" for d in deps):
                    t.status = "ready"
                    changed = True

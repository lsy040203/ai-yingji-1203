"""Capability contract and registry.

The Loop dispatches a task by looking up `task.capability` in the registry;
there is no per-capability branching in the Loop. A capability is called once
per task attempt, returns an Observation and has no loop of its own.
"""
from __future__ import annotations

from app.observability.runtime import traced

from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, runtime_checkable

from ..agent.state import Observation


@dataclass
class RunContext:
    run_id: str
    trace_id: str
    tenant_id: str
    emit: Callable[..., Any]
    timeout_s: float
    references: Any = None                    # ReferenceSnapshot pinned for this run
    extra: dict[str, Any] = field(default_factory=dict)
    # Tenant data scope, resolved from the auth context only. None = unrestricted.
    data_scope: dict[str, Any] | None = None


@runtime_checkable
class Capability(Protocol):
    name: str
    kind: str        # "skill" | "internal"
    version: str

    def invoke(self, inputs: dict[str, Any], ctx: RunContext) -> Observation: ...

    def describe(self) -> dict[str, Any]: ...


class CapabilityRegistry:
    def __init__(self) -> None:
        self._items: dict[str, Capability] = {}

    @traced('capabilities.base.CapabilityRegistry.register', '注册领域能力')
    def register(self, capability: Capability) -> "CapabilityRegistry":
        self._items[capability.name] = capability
        return self

    @traced('capabilities.base.CapabilityRegistry.get', '选择领域能力')
    def get(self, name: str) -> Capability | None:
        return self._items.get(name)

    def names(self) -> list[str]:
        return list(self._items)

    def describe(self) -> list[dict[str, Any]]:
        return [c.describe() for c in self._items.values()]

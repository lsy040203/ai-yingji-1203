"""Capability adapter: Business Metrics Skill (direct Python call, not MCP)."""
from __future__ import annotations

from app.observability.runtime import traced

from typing import Any

from ..agent.state import SQL_CAPABILITY, Observation
from ..skills.metrics.skill import BusinessMetricsSkill
from .base import RunContext


class SQLMetricsCapability:
    name = SQL_CAPABILITY
    kind = "skill"

    def __init__(self, skill: BusinessMetricsSkill):
        self.skill = skill

    @property
    def version(self) -> str:
        return self.skill.version

    @traced('capabilities.sql_metrics.SQLMetricsCapability.invoke', '调用业务数据领域能力')
    def invoke(self, inputs: dict[str, Any], ctx: RunContext) -> Observation:
        return self.skill.execute(inputs, ctx.references, ctx.emit, ctx.timeout_s, data_scope=ctx.data_scope)

    def describe(self) -> dict[str, Any]:
        return self.skill.describe()

"""Pass upstream observations into a dependent task's inputs (deterministic, no model).

For an SQL -> RAG dependency the upstream rows become (a) a short business
context for the answer and (b) topic terms appended to the retrieval query, so
"这些隐患按规定应当如何处置" searches for the actual hazard types found.
"""
from __future__ import annotations

from app.observability.runtime import traced

from typing import Any

from .state import RAG_CAPABILITY, SQL_CAPABILITY, AgentState, Task


class Binder:
    def __init__(self, routing_rules: dict[str, Any]):
        cfg = routing_rules.get("binding", {})
        self.topic_columns: list[str] = cfg.get("topic_columns", [])
        self.max_topics = int(cfg.get("max_topics", 5))
        self.max_fact_rows = int(cfg.get("max_fact_rows", 5))

    @traced('agent.binder.Binder.bind', '绑定上游事实')
    def bind(self, task: Task, state: AgentState) -> dict[str, Any]:
        inputs = dict(task.inputs)
        upstream = [state.task(d) for d in task.depends_on]
        upstream = [u for u in upstream if u and u.status == "succeeded" and u.observation and u.observation.status in ("success", "empty")]
        if not upstream:
            return inputs
        facts, topics = [], []
        for u in upstream:
            if u.capability == SQL_CAPABILITY:
                f, t = self._sql_facts(u)
                facts.append(f)
                topics += t
            elif u.capability == RAG_CAPABILITY:
                facts.append(f"上游法规结论：{str(u.observation.data.get('answer', ''))[:300]}")
        topics = list(dict.fromkeys(topics))[: self.max_topics]
        if task.capability == RAG_CAPABILITY:
            inputs["context"] = "；".join(facts)
            if topics:
                inputs["retrieval_query"] = f"{task.task_question} {' '.join(topics)}"
        else:
            inputs["context"] = "；".join(facts)
        task.bound_from = [u.task_id for u in upstream]
        return inputs

    def _sql_facts(self, task: Task) -> tuple[str, list[str]]:
        data = task.observation.data
        metric = data.get("metric", {}).get("title", "")
        filters = "，".join(f"{k}：{v}" for k, v in data.get("filters_display", {}).items())
        rows = data.get("rows", [])[: self.max_fact_rows]
        rendered = "；".join("，".join(f"{k}{v}" if k == "数量" else f"{v}" for k, v in r.items()) for r in rows)
        # retrieval topics are business categories (hazard level, work type ...), never enterprise names
        topics = [str(v) for k, v in data.get("filters_display", {}).items() if k in self.topic_columns]
        topics += [str(v) for col in self.topic_columns for r in rows for k, v in r.items() if k == col and v]
        return f"{metric}（{filters or '无过滤条件'}）：{rendered or '无数据'}", topics

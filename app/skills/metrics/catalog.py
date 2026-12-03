"""Typed view over metrics.yaml + codes.yaml from a pinned reference snapshot."""
from __future__ import annotations

from app.observability.runtime import traced

import os
from dataclasses import dataclass, field
from typing import Any


@dataclass
class CodeTable:
    name: str
    label: str
    values: dict[str, str]
    aliases: dict[str, str]
    extra_aliases: dict[str, dict[str, str]] = field(default_factory=dict)   # e.g. fire_aliases
    confirmed: bool = True
    extra_labels: dict[str, dict[str, str]] = field(default_factory=dict)    # e.g. fire_labels
    note: str = ""

    def label_of(self, code: Any, label_set: str | None = None) -> str:
        if code is None:
            return ""
        key = str(code)
        if key.endswith(".0"):
            key = key[:-2]
        return (self.extra_labels.get(label_set, {}) if label_set else {}).get(key) or self.values.get(key, key)

    def lookup(self, text: str, alias_set: str | None = None) -> str | None:
        """Map a code, label or alias to a code."""
        text = str(text).strip()
        if text in self.values:
            return text
        aliases = {**self.aliases, **(self.extra_aliases.get(alias_set, {}) if alias_set else {})}
        if text in aliases:
            return aliases[text]
        for code, label in self.values.items():
            if text == label or (len(text) >= 2 and text in label.split("（")[0]):
                return code
        return None

    def scan(self, question: str, alias_set: str | None = None) -> str | None:
        """Find the longest alias/label mentioned in the question."""
        aliases = {**self.aliases, **(self.extra_aliases.get(alias_set, {}) if alias_set else {})}
        candidates = list(aliases.items()) + [(label.split("（")[0], code) for code, label in self.values.items()
                                              if not label.startswith("待业务确认")]
        for text, code in sorted(candidates, key=lambda kv: len(kv[0]), reverse=True):
            if len(text) >= 2 and text in question:
                return code
        return None


@dataclass
class Metric:
    name: str
    title: str
    domain: str
    definition: str
    kind: str
    sql_from: str
    where: str
    measure: str | None
    time_column: str | None
    filters: dict[str, Any]
    dimensions: dict[str, dict[str, Any]]
    select: dict[str, dict[str, Any]]
    order_by: str | None
    examples: list[str]
    # 敏感列片段（metrics.yaml 顶层 forbidden_columns）。挂在 Metric 上，
    # build_sql(metric, spec) 不必换签名就能拦：skill.py 只按这个签名调用。
    forbidden_columns: tuple[str, ...] = ()

    def brief(self, slots: dict[str, dict]) -> dict[str, Any]:
        return {
            "name": self.name, "title": self.title, "kind": self.kind, "definition": self.definition,
            "filters": {k: slots.get(k, {}).get("desc", "") for k in self.filters}
            | ({"time_range": slots["time_range"]["desc"]} if self.time_column else {}),
            "dimensions": list(self.dimensions), "examples": self.examples,
        }


class MetricCatalog:
    @traced('skills.metrics.catalog.MetricCatalog.__init__', '构建指标与码表目录')
    def __init__(self, metrics_doc: dict[str, Any], codes_doc: dict[str, Any]):
        self.version = metrics_doc.get("version", "")
        # 生效的数据截至日期：metrics.yaml 的值是默认值，环境变量 DATA_AS_OF 可覆盖
        # （口径见 metrics.yaml 该字段的注释、app/skills/metrics/skill.py 的换算）。
        # skill 的换算是 `DATA_AS_OF or 文件值`；这里也取同一个生效值，否则文件值与环境变量不同时，
        # `describe_for_model()` 给模型的日期与代码换算的日期不一致，模型会按错误的基准日解释“今年”。
        self.data_as_of = str(os.getenv("DATA_AS_OF") or metrics_doc.get("data_as_of", ""))
        self.default_limit = int(metrics_doc.get("default_limit", 20))
        self.max_limit = int(metrics_doc.get("max_limit", 200))
        self.slots: dict[str, dict] = metrics_doc["slots"]
        # Data-scope column. Changing the 口径 is a references-only change.
        self.data_scope: dict[str, Any] = metrics_doc.get("data_scope") or {}
        # 词 -> 固定槽位（rule_hints.term_filters）：像“危化企业”这种有确定码值含义的说法，
        # 在 references 里声明一次，模型路径与规则路径共用同一份口径。
        self.term_filters: list[dict[str, Any]] = (metrics_doc.get("rule_hints") or {}).get("term_filters") or []
        # 敏感列防护：列名或列名片段，如作业表的 zyryxx（姓名:身份证号）、
        # 监护人证件号 jhrzjbh。check_references.py 静态自检 + build_sql 运行时拦截共用这一份声明。
        self.forbidden_columns: tuple[str, ...] = tuple(
            str(c).strip() for c in (metrics_doc.get("forbidden_columns") or []) if str(c).strip())
        self.codes: dict[str, CodeTable] = {}
        for name, spec in codes_doc.items():
            if not isinstance(spec, dict) or "values" not in spec:
                continue
            extra = {k.removesuffix("_aliases"): v for k, v in spec.items() if k.endswith("_aliases") and k != "aliases"}
            labels = {k.removesuffix("_labels"): v for k, v in spec.items() if k.endswith("_labels")}
            self.codes[name] = CodeTable(name, spec.get("label", name), {str(k): str(v) for k, v in spec["values"].items()},
                                         {str(k): str(v) for k, v in (spec.get("aliases") or {}).items()},
                                         {k: {str(a): str(c) for a, c in v.items()} for k, v in extra.items()},
                                         bool(spec.get("confirmed", True)),
                                         {k: {str(c): str(l) for c, l in v.items()} for k, v in labels.items()},
                                         str(spec.get("note", "")))
        self.metrics: dict[str, Metric] = {}
        for m in metrics_doc["metrics"]:
            self.metrics[m["name"]] = Metric(
                m["name"], m["title"], m["domain"], m["definition"], m["kind"], m["from"], m.get("where", "1 = 1"),
                m.get("measure"), m.get("time_column"), m.get("filters", {}), m.get("dimensions", {}),
                m.get("select", {}), m.get("order_by"), m.get("examples", []), self.forbidden_columns,
            )

    def slot_label(self, slot: str) -> str:
        return self.slots.get(slot, {}).get("desc", slot).split("，")[0].split("（")[0]

    def code_table_for_slot(self, slot: str) -> CodeTable | None:
        spec = self.slots.get(slot, {})
        return self.codes.get(spec.get("codes", "")) if spec.get("type") == "code" else None

    @traced('skills.metrics.catalog.MetricCatalog.describe_for_model', '生成指标模型目录')
    def describe_for_model(self) -> dict[str, Any]:
        slot_values = {}
        for slot, spec in self.slots.items():
            table = self.code_table_for_slot(slot)
            entry = {"type": spec["type"], "desc": spec.get("desc", "")}
            if table:
                entry["values"] = {c: l for c, l in table.values.items() if not l.startswith("待业务确认")}
            slot_values[slot] = entry
        return {"data_as_of": self.data_as_of, "metrics": [m.brief(self.slots) for m in self.metrics.values()],
                "slots": slot_values, "max_limit": self.max_limit}

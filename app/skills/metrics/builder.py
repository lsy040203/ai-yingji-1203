"""Deterministic SQL from a metric template plus validated slots.

User text never reaches the SQL string: every value is a %s placeholder and
every column expression comes from metrics.yaml.
"""
from __future__ import annotations

from app.observability.runtime import traced

from dataclasses import dataclass, field
from typing import Any

from .catalog import Metric, MetricCatalog


class ForbiddenColumnError(ValueError):
    """模板里出现了 metrics.yaml `forbidden_columns` 声明的敏感列。

    继承 ValueError：`BusinessMetricsSkill.execute` 已经把它转成 `INVALID_QUERY` 失败观察，
    不会走到 executor，也就不会有任何 SQL 发到业务库。
    """


def metric_expressions(metric: Metric) -> list[tuple[str, str]]:
    """模板里所有会拼进 SQL 的片段 -> [(位置, 表达式)]。

    check_references.py 的自检与 build_sql 的运行时拦截共用这一份清单，
    避免“自检过的列”和“生成 SQL 的列”两套口径（漏一处就等于没拦）。
    """
    out: list[tuple[str, str]] = [("from", metric.sql_from), ("where", metric.where)]
    if metric.measure:
        out.append(("measure", metric.measure))
    if metric.time_column:
        out.append(("time_column", metric.time_column))
    if metric.order_by:
        out.append(("order_by", metric.order_by))
    for name, spec in (metric.filters or {}).items():
        if isinstance(spec, str):
            out.append((f"filters.{name}", spec))
        elif isinstance(spec, dict):
            for key, value in spec.items():
                if isinstance(value, str):
                    out.append((f"filters.{name}.{key}", value))
    for name, spec in (metric.dimensions or {}).items():
        if isinstance(spec, dict) and spec.get("expr"):
            out.append((f"dimensions.{name}", str(spec["expr"])))
    for name, spec in (metric.select or {}).items():
        if isinstance(spec, dict) and spec.get("expr"):
            out.append((f"select.{name}", str(spec["expr"])))
    return out


def forbidden_hits(metric: Metric) -> list[tuple[str, str]]:
    """命中 forbidden_columns 的 (位置, 敏感列片段)；列名匹配不区分大小写、按片段包含。"""
    hits: list[tuple[str, str]] = []
    for where, text in metric_expressions(metric):
        low = text.lower()
        for column in metric.forbidden_columns:
            if column and column.lower() in low:
                hits.append((where, column))
    return hits


@traced('skills.metrics.builder.ensure_no_forbidden', '检查禁用查询字段')
def ensure_no_forbidden(metric: Metric) -> None:
    """生成 SQL 前的最后一道闸：命中即抛错，不返回任何 SQL。"""
    hits = forbidden_hits(metric)
    if hits:
        detail = "；".join(f"{where} 引用了 {column!r}" for where, column in hits)
        raise ForbiddenColumnError(
            f"指标 {metric.name} 引用了敏感列（metrics.yaml forbidden_columns）：{detail}。"
            "人员姓名/身份证号等个人信息不得进入 SQL、答案与 Trace，请改用不含敏感列的模板。")


@dataclass
class QuerySpec:
    metric: str
    filters: dict[str, Any] = field(default_factory=dict)      # slot -> code | [codes] | bool | text | [org_codes]
    time_range: dict[str, str] | None = None
    dimensions: list[str] = field(default_factory=list)
    limit: int = 20
    order: str = "desc"
    display: dict[str, str] = field(default_factory=dict)     # slot -> human readable value
    warnings: list[str] = field(default_factory=list)
    # Tenant data scope resolved from the auth context:
    # {"column": "e.addr_county", "values": ["高邮市"], "label": "高邮市"} or None for 不限.
    scope: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"metric": self.metric, "filters": self.filters, "time_range": self.time_range,
                "dimensions": self.dimensions, "limit": self.limit, "order": self.order, "scope": self.scope}


def _filter_clause(spec: Any, value: Any) -> tuple[str, list[Any]]:
    if isinstance(spec, str):
        if isinstance(value, list):
            return f"{spec} IN ({', '.join(['%s'] * len(value))})", list(value)
        return f"{spec} = %s", [value]
    if "true" in spec or "false" in spec:
        return f"({spec['true' if value else 'false']})", []
    op = spec.get("op")
    if op == "like":
        return f"{spec['expr']} LIKE %s", [f"%{value}%"]
    if op == "bool":
        return f"{spec['expr']} = %s", [1 if value else 0]
    raise ValueError(f"unsupported filter spec {spec!r}")


@traced('skills.metrics.builder.build_sql', '生成参数化只读查询')
def build_sql(metric: Metric, q: QuerySpec) -> tuple[str, list[Any]]:
    ensure_no_forbidden(metric)          # 敏感列在这里断掉，SQL 不生成
    where, params = [f"({metric.where})"], []
    for slot, value in q.filters.items():
        clause, p = _filter_clause(metric.filters[slot], value)
        where.append(clause)
        params += p
    if q.time_range and metric.time_column:
        where.append(f"{metric.time_column} >= %s AND {metric.time_column} < %s")
        params += [q.time_range["start"], q.time_range["end"]]
    if q.scope and q.scope.get("values"):
        # Tenant data scope is appended on top of the template WHERE, never taken from the
        # request body; values stay parameterised like every other filter.
        values = list(q.scope["values"])
        clause, p = _filter_clause(q.scope["column"], values)
        where.append(clause)
        params += p
    where_sql = " AND ".join(where)

    if metric.kind == "aggregate":
        dims = [(d, metric.dimensions[d]["expr"]) for d in q.dimensions]
        select = ", ".join([f"{expr} AS `{d}`" for d, expr in dims] + [f"{metric.measure} AS `value`"])
        sql = f"SELECT {select} FROM {metric.sql_from} WHERE {where_sql}"
        if dims:
            # a monthly breakdown reads as a time series; everything else ranks by the measure
            order = "`month` ASC" if "month" in q.dimensions else f"`value` {'ASC' if q.order == 'asc' else 'DESC'}"
            sql += f" GROUP BY {', '.join(expr for _, expr in dims)} ORDER BY {order} LIMIT %s"
            params.append(q.limit)
        return sql, params

    select = ", ".join(f"{col['expr']} AS `{label}`" for label, col in metric.select.items())
    sql = f"SELECT {select} FROM {metric.sql_from} WHERE {where_sql}"
    if metric.order_by:
        sql += f" ORDER BY {metric.order_by}"
    sql += " LIMIT %s"
    params.append(q.limit)
    return sql, params


@traced('skills.metrics.builder.label_rows', '转换业务结果标签')
def label_rows(metric: Metric, q: QuerySpec, rows: list[dict[str, Any]], catalog: MetricCatalog) -> list[dict[str, Any]]:
    """Translate code columns to their Chinese labels and rename dimension keys to readable names."""
    if metric.kind == "aggregate":
        columns = {d: metric.dimensions[d] for d in q.dimensions}
        names = {d: (catalog.codes[spec["codes"]].label if spec.get("codes") else DIMENSION_LABELS.get(d, d))
                 for d, spec in columns.items()}
    else:
        columns = metric.select
        names = {k: k for k in columns}
    work_type = q.filters.get("work_type")
    level_labels = ("fire" if work_type == "1" else "other") if isinstance(work_type, str) else None
    out = []
    for row in rows:
        labelled = {}
        for key, value in row.items():
            spec = columns.get(key, {})
            if spec.get("codes") and value is not None:
                table = catalog.codes[spec["codes"]]
                if table.name == "work_level" and metric.kind == "list":
                    # list rows carry their own work type; 动火 levels use the fire labels
                    row_type = str(row.get("作业类型", ""))
                    value = table.label_of(value, "fire" if row_type in ("1", "1.0") else "other" if row_type else None)
                else:
                    value = table.label_of(value, level_labels if table.name == "work_level" else None)
            labelled[names.get(key, "数量" if key == "value" else key)] = value
        out.append(labelled)
    return out


DIMENSION_LABELS = {"enterprise": "企业", "month": "月份", "chemical": "危险化学品", "process": "高危工艺",
                    "reaction_type": "反应类型", "warning_content": "报警内容"}

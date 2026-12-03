"""Business Metrics Skill: business question -> registered metric + slots -> read-only SQL.

Input contract keeps the existing fields (metric_name / filters / dimensions /
time_range / limit). When only `question` is given the skill fills the slots
itself from its own references (model first, rules as fallback).

Follow-ups are handled before this skill runs: the Front Door hands it a
self-contained rewritten question, so the metric and every condition come from
that sentence. The data scope is *never* inherited — it is always resolved from
the authenticated run context.
"""
from __future__ import annotations

from app.observability.runtime import traced

import json
import os
import re
import threading
from functools import lru_cache
import time
from dataclasses import replace
from datetime import date, timedelta
from typing import Any, Callable

from ...agent.state import SQL_CAPABILITY, Observation
from ...infra.gateway import ModelGateway
from ..base import model_or_rule, safe_skill_emit, validation_attempt_id
from ..references import ReferenceManager, ReferenceSnapshot
from .builder import QuerySpec, build_sql, label_rows
from .catalog import Metric, MetricCatalog
from .executor import ExecutorError, SQLExecutor, default_executor
from .slots import NeedClarification, normalize, rule_fill, _resolve_scope
from .timeparse import parse_time_range

ROUTE = "sql_slots"
ENTERPRISE_SQL = ("SELECT org_code, enterprise_name, short_name, addr_county FROM base_t_enterprise_draft "
                  "WHERE delete_status = 0")
# 地名不能被当成企业名（“高邮市有多少家企业”）。只算一次，之后复用。
_NON_ENTERPRISE_TERMS = {"全市", "扬州市", "扬州"}
# 业务通用词不是企业名：“企业的安全承诺一共有多少条”“列出涉及甲醇的企业”里的“企业”
# 不该被当成企业名去解析（镜像库里 enterprise_name 是脱敏的“企业78”，前缀匹配会全表命中）。
GENERIC_NAME_FRAGMENTS = frozenset({
    "企业", "公司", "工厂", "单位", "集团", "厂", "有限公司", "股份公司", "化工厂", "化工",
    "全市", "园区", "隐患", "作业", "报警", "承诺", "装置", "仓库", "库房", "工艺", "化学品", "名单", "明细",
})


@lru_cache(maxsize=1)
def _county_terms() -> frozenset[str]:
    terms = set(_NON_ENTERPRISE_TERMS)
    try:
        ref = ReferenceManager().snapshot()["metrics"]
        table = MetricCatalog(ref.yaml("metrics"), ref.yaml("codes")).codes.get("county")
        if table:
            terms |= set(table.values.values()) | set(table.values) | set(table.aliases)
    except Exception:  # references 不可用时不阻塞，只是少一层防误判
        pass
    return frozenset(terms)


class ChemicalDirectory:
    """Cached 危险化学品名称（`v_sds.sds_name`，实测 254 个），用于把“甲醇/液氨”认成危险化学品问题。

    规则路径原本只认“危险化学品/危化品/剧毒”这类通称，写具体化学品名（“涉及甲醇的企业有多少家”）
    会落到企业指标上。名称从数据里取，不往 references 里塞 254 行清单。
    """

    TTL_S = 600
    SQL = "SELECT DISTINCT sds_name FROM v_sds WHERE sds_name IS NOT NULL AND sds_name <> ''"

    def __init__(self, executor: SQLExecutor):
        self.executor = executor
        self._terms: list[str] = []
        self._loaded = 0.0
        self._lock = threading.Lock()

    @traced('skills.metrics.skill.ChemicalDirectory.terms', '加载化学品目录')
    def terms(self) -> list[str]:
        with self._lock:
            if not self._terms or time.monotonic() - self._loaded > self.TTL_S:
                rows = self.executor.execute(self.SQL, [], 5000)
                self._terms = sorted({str(r.get("sds_name") or "").strip() for r in rows if r.get("sds_name")},
                                     key=len, reverse=True)
                self._loaded = time.monotonic()
            return self._terms

    def scan(self, question: str) -> list[str]:
        return [t for t in self.terms() if len(t) >= 2 and t in question]


class EnterpriseDirectory:
    """Cached enterprise names for resolving 企业名称/简称 -> org_code."""

    TTL_S = 600

    def __init__(self, executor: SQLExecutor):
        self.executor = executor
        self._rows: list[dict[str, str]] = []
        self._loaded = 0.0
        self._lock = threading.Lock()

    def scoped(self, scope):
        if scope is None:
            return self
        import copy
        view = copy.copy(self)
        column = str(scope.get('column', '')).split('.')[-1]
        allowed = {str(v) for v in scope.get('values', [])}
        view.rows = lambda: [r for r in self.rows() if r.get(column) in allowed]
        return view

    @traced('skills.metrics.skill.EnterpriseDirectory.rows', '加载企业目录')
    def rows(self) -> list[dict[str, str]]:
        with self._lock:
            if not self._rows or time.monotonic() - self._loaded > self.TTL_S:
                fetched = self.executor.execute(ENTERPRISE_SQL, [], 5000)
                self._rows = [{k: str(v or "") for k, v in r.items()} for r in fetched]
                self._loaded = time.monotonic()
            return self._rows

    @traced('skills.metrics.skill.EnterpriseDirectory.resolve', '解析企业实体')
    def resolve(self, text: str) -> list[dict[str, str]]:
        text = text.strip()
        if len(text) < 2 or text in GENERIC_NAME_FRAGMENTS:
            return []            # “企业/公司”这类通用词不是企业名
        rows = self.rows()
        exact = [r for r in rows if text in (r["short_name"], r["enterprise_name"], r["org_code"])]
        if exact:
            return exact
        hits = [r for r in rows if len(text) >= 2 and (text in r["short_name"] or text in r["enterprise_name"]
                                                        or (len(r["short_name"]) >= 2 and r["short_name"] in text))]
        if hits:
            return hits
        core = re.sub(r"(有限公司|股份公司|公司|集团|化工厂|厂)$", "", text)   # "气体公司" -> 气体
        return [r for r in rows if len(core) >= 2 and (core in r["short_name"] or core in r["enterprise_name"])]

    def scan(self, question: str) -> list[str]:
        hits = [r["short_name"] for r in self.rows() if len(r["short_name"]) >= 2 and r["short_name"] in question]
        return sorted(set(hits), key=len, reverse=True)

    def scan_partial(self, question: str) -> list[str]:
        """问题里出现的企业名前缀（≥2 字），按长度倒序。

        用于“海源有多少条隐患”这类只写了简称前半段的问题：先把候选词交给 `resolve()`，
        由它决定是唯一命中还是多义；多义时 Skill 会返回澄清问题和候选企业。
        行政区划名（高邮市/仪征市等）被排除，避免“高邮市有多少家企业”被当成企业名；
        “企业/公司/工厂”这类业务通用词同样排除——它们出现在几乎每个问题里，一旦被当成
        企业名，就会把“企业的安全承诺一共有多少条”变成“请确认是哪一家企业”。
        """
        rows = self.rows()
        blocked = self._county_terms() | GENERIC_NAME_FRAGMENTS
        hits: set[str] = set()
        for r in rows:
            for name in (r["short_name"], r["enterprise_name"]):
                for length in range(min(6, len(name)), 1, -1):
                    prefix = name[:length]
                    if prefix in question and prefix not in blocked:
                        hits.add(prefix)
                        break
        return sorted(hits, key=len, reverse=True)

    def _county_terms(self) -> set[str]:
        """行政区划的码值与中文名（含别名），这些词不能当企业名。"""
        return set(_county_terms())


class BusinessMetricsSkill:
    name = SQL_CAPABILITY
    kind = "skill"

    def __init__(self, gateway: ModelGateway | None = None, executor: SQLExecutor | None = None):
        self.gateway = gateway
        self.executor = executor or default_executor(getattr(gateway, "settings", None))
        self.data_as_of = getattr(getattr(gateway, "settings", None), "data_as_of", None) or os.getenv("DATA_AS_OF")
        self.enterprises = EnterpriseDirectory(self.executor)
        self.chemicals = ChemicalDirectory(self.executor)
        self.version = ""

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "kind": self.kind, "executor": self.executor.name}

    @traced('skills.metrics.skill.BusinessMetricsSkill.execute', '执行业务指标领域查询')
    def execute(self, inputs: dict[str, Any], refs: ReferenceSnapshot, emit: Callable[..., Any],
                timeout_s: float, data_scope: dict[str, Any] | None = None) -> Observation:
        started = time.monotonic()
        ref = refs["metrics"]
        catalog = MetricCatalog(ref.yaml("metrics"), ref.yaml("codes"))
        hints = ref.yaml("metrics").get("rule_hints") or {}
        self.version = catalog.version
        as_of = date.fromisoformat(self.data_as_of or catalog.data_as_of)
        base = {"capability": self.name, "capability_version": catalog.version, "backend": self.executor.name}

        try:
            spec, source = self._spec(inputs, catalog, ref, as_of, emit, data_scope)
            metric = catalog.metrics[spec.metric]
            # 词义过滤（“危化企业”= 危化品生产/经营/使用/存储）在两条路径之后统一落一次，
            # 保证模型路径与规则路径口径一致；问题里已明确写了性质时不覆盖。
            self._apply_term_filters(spec, metric, str(inputs.get("question") or ""), catalog, emit)
            # 多取一行来判断是否真的被截断：行数恰好等于 limit 时不能就说“已达返回上限”
            # （那只是刚好有这么几行），只有拿到 limit+1 行才证明后面还有数据。
            # 对外展示/留痕的 SQL 仍按用户看到的 limit 生成，probe 只用于探测。
            sql, params = build_sql(metric, spec)
            probe_sql, probe_params = build_sql(metric, replace(spec, limit=spec.limit + 1))
            remaining_ms = int(max(1.0, timeout_s - (time.monotonic() - started)) * 1000)
            q_started = time.monotonic()
            emit("sql.execution.started", metric_name=metric.name, executor=self.executor.name,
                 _diagnostic_body={"generated_sql": sql, "generated_params": params,
                                   "executed_sql": probe_sql, "executed_params": probe_params,
                                   "data_scope": data_scope, "validated_spec": True})
            fetched = self.executor.execute(probe_sql, probe_params, remaining_ms)
            truncated = len(fetched) > spec.limit
            rows = fetched[: spec.limit]
            emit("sql.executed", metric_name=metric.name, latency_ms=int((time.monotonic() - q_started) * 1000),
                 row_count=len(rows), truncated=truncated, executor=self.executor.name)
        except NeedClarification as exc:
            return Observation(status="need_clarify", data={"clarification_question": exc.question, "candidates": exc.candidates},
                               latency_ms=int((time.monotonic() - started) * 1000), **base)
        except ExecutorError as exc:
            emit('sql.execution.failed', status='failed', _diagnostic_body={'error_code':exc.code,'error':str(exc)})
            return Observation.failure(exc.code, str(exc), exc.retryable, latency_ms=int((time.monotonic() - started) * 1000), **base)
        except ValueError as exc:
            emit('sql.validation.failed', status='failed', _diagnostic_body={'error':str(exc),'data_scope':data_scope})
            return Observation.failure("INVALID_QUERY", str(exc), False, latency_ms=int((time.monotonic() - started) * 1000), **base)

        labelled = label_rows(metric, spec, rows, catalog)
        used = [metric.dimensions[d] for d in spec.dimensions] + (list(metric.select.values()) if metric.kind == "list" else [])
        unconfirmed = sorted({catalog.codes[c["codes"]].label for c in used if c.get("codes") and not catalog.codes[c["codes"]].confirmed})
        if "trouble_closed" in spec.filters:
            unconfirmed.append("隐患“已整改闭环”（暂按整改状态=5）")
        warnings = spec.warnings + ([f"口径待业务确认：{'、'.join(unconfirmed)}"] if unconfirmed else [])
        if spec.scope:
            # The caller must be able to see that the answer is scoped.
            spec.display["数据范围"] = str(spec.scope.get("label") or "、".join(spec.scope["values"]))
        empty = not rows or (metric.kind == "aggregate" and not spec.dimensions and not rows[0].get("value"))
        return Observation(
            status="empty" if empty else "success",
            data={
                "metric": {"name": metric.name, "title": metric.title, "definition": metric.definition, "kind": metric.kind},
                "query_spec": spec.to_dict(), "filters_display": spec.display,
                "dimensions": spec.dimensions, "query": {"sql": sql, "params": params, "read_only": True},
                "rows": labelled, "row_count": len(labelled), "truncated": truncated,
                "data_as_of": as_of.isoformat(), "decision_source": source, "warnings": warnings,
                "reference_hash": ref.hash,
                # 追问继承用：槽位键的中文值 + 本指标的业务词。会话摘要从这里取，
                # 不走 filters_display——后者是给人看的标签键，且带“数据范围”这一行。
                "follow_up_hints": self._follow_up_hints(spec, metric, catalog, hints),
            },
            latency_ms=int((time.monotonic() - started) * 1000), **base,
        )

    # ------------------------------------------------------------------ follow-up
    @staticmethod
    def _follow_up_hints(spec: QuerySpec, metric: Metric, catalog: MetricCatalog,
                         hints: dict[str, Any]) -> dict[str, Any]:
        """给会话摘要用的继承信息：槽位中文值 + 本指标的业务词。

        `terms` 用于判断下一句是否还在同一个业务对象上（“那受限空间呢”跟在动火后面仍是特殊作业，
        “那危化品呢”跟在隐患后面就是新问题）；`display` 用于把被覆盖的旧条件从上一轮问题里删掉。
        """
        display = {}
        for slot in spec.filters:
            # 码值槽位的显示键是码表的完整 label（“行政区划（县/市/区）”），其余槽位是短 desc，
            # 两个键都试一遍，避免追问改写拿不到旧条件的中文值。
            code_table = catalog.code_table_for_slot(slot)
            for key in (code_table.label if code_table else None, catalog.slot_label(slot)):
                if key and key in spec.display:
                    display[slot] = spec.display[key]
                    break
        domain_keywords = next((list(d["keywords"]) for d in hints.get("domains") or []
                                if d.get("domain") == metric.domain), [])
        terms = [metric.title, metric.domain, *domain_keywords,
                 *list((hints.get("metric_keywords") or {}).get(metric.name) or [])]
        county_table = catalog.codes.get("county")
        if county_table and spec.filters.get("county"):
            terms.append(county_table.label_of(spec.filters["county"]))     # “高邮市”也算同域词
        return {"domain": metric.domain, "display": display, "terms": terms}

    # ------------------------------------------------------------------ term filters
    @staticmethod
    @traced('skills.metrics.skill.BusinessMetricsSkill._apply_term_filters', '应用业务口径过滤')
    def _apply_term_filters(spec: QuerySpec, metric: Metric, question: str, catalog: MetricCatalog,
                            emit: Callable[..., Any]) -> QuerySpec:
        """把 references 里声明的“词 -> 固定槽位”落成过滤条件（只改 metrics.yaml）。

        例：“危化企业”按平台码表 = 危化品生产/经营/使用/存储。放在 `_spec` 之后、`build_sql`
        之前统一执行，模型路径与规则路径共用同一份口径，避免两边答出不同数字。
        指标不支持该槽位、或问题里已经明确指定了该槽位（“危化品生产企业”）时不覆盖。
        """
        if not question:
            return spec
        for rule in catalog.term_filters:
            if not any(term in question for term in rule.get("terms") or []):
                continue
            for slot, value in (rule.get("filters") or {}).items():
                if slot not in metric.filters:
                    continue
                table = catalog.code_table_for_slot(slot)
                if spec.filters.get(slot):
                    # 已经填了：只有声明 override 的定义性词义才覆盖（实测模型会把“危化企业”
                    # 窄化成“危化品生产”，两条路径答案不一致）；但问题里另写了明确码值
                    # （“危化企业里的生产企业”）时仍然尊重那个写法。
                    if not rule.get("override") or (table and table.scan(question) is not None):
                        continue
                codes = value if isinstance(value, list) else [value]
                spec.filters[slot] = codes if len(codes) > 1 else codes[0]
                labels = [table.label_of(c) for c in codes] if table else [str(c) for c in codes]
                spec.display[catalog.slot_label(slot)] = "、".join(labels)
                emit("skill.term_filter", metric=metric.name, slot=slot, value=value,
                     terms=list(rule.get("terms") or [])[:3], note=rule.get("note"))
        return spec

    # ------------------------------------------------------------------ time alignment
    @staticmethod
    @traced('skills.metrics.skill.BusinessMetricsSkill._align_time_range', '校正业务时间范围')
    def _align_time_range(spec: QuerySpec, question: str, as_of: date, emit: Callable[..., Any]) -> QuerySpec:
        """相对时间的区间以确定性解析为准。

        实测问题（2026-10-08 真实环境）：问"今年""近30天"时，模型把 time_range.end 填成
        data_as_of 当天（2025-08-12），而区间是 end 不含的，等于把最后一天的数据漏掉。
        规则的 parse_time_range 对相对时间给的是 as_of+1 天。当两者起点一致、模型终点更早时，
        采用规则区间并记一条 Trace，避免静默丢数据。
        """
        if not (spec.time_range and spec.time_range.get("start")):
            return spec
        rule = parse_time_range(question, as_of)
        if not rule or rule["start"] != spec.time_range["start"] or spec.time_range["end"] >= rule["end"]:
            return spec
        emit("skill.time_range_corrected", skill=BusinessMetricsSkill.name,
             model_range={"start": spec.time_range["start"], "end": spec.time_range["end"]},
             rule_range={"start": rule["start"], "end": rule["end"]}, label=rule["label"])
        spec.time_range = {"start": rule["start"], "end": rule["end"], "label": rule["label"]}
        spec.display["时间范围"] = f"{rule['label']}（{rule['start']} 至 {rule['end']}，不含结束日）"
        return spec

    # ------------------------------------------------------------------ slot filling
    @traced('skills.metrics.skill.BusinessMetricsSkill._spec', '选择指标并填写参数')
    def _spec(self, inputs: dict[str, Any], catalog: MetricCatalog, ref, as_of: date,
              emit: Callable[..., Any], data_scope: dict[str, Any] | None = None) -> tuple[QuerySpec, str]:
        import copy
        original_emit=emit
        def observe(event,**payload):
            payload.setdefault('model_attempt_id',validation_attempt_id.get())
            safe_skill_emit(original_emit,event,**payload)
        emit=observe
        enterprises = self.enterprises.scoped(_resolve_scope(catalog, data_scope))
        if inputs.get("metric_name"):
            spec=normalize(dict(inputs),catalog,as_of,enterprises.resolve,data_scope)
            emit('skill.slots.validated',decision_source='input',_diagnostic_body={'raw':dict(inputs),'normalized':copy.deepcopy(spec.to_dict()),'corrected':copy.deepcopy(spec.to_dict()),'correction_applied':False})
            return spec,"input"
        question = str(inputs.get("question") or "").strip()
        if not question:
            raise ValueError("either metric_name or question is required")
        hints = ref.yaml("metrics")["rule_hints"]
        # 追问已在 Front Door 被模型改写成自包含问题：这里只按普通问题填参，
        # 继承来的条件（区县、时间、作业类型…）都已经写在这句话里。
        upstream = inputs.get("context") or ""

        def prompt() -> tuple[str, str]:
            system = (
                "你是业务指标查询技能的参数填写模块。只能从给定指标目录中选择一个指标并填写槽位，不能写 SQL。\n"
                f"指标目录与槽位：{json.dumps(catalog.describe_for_model(), ensure_ascii=False)}\n"
                "规则：1) metric 必须是目录中的 name；2) filters 的键必须是该指标 filters 中的槽位，code 类槽位填码值或中文含义；"
                "enterprise 填企业名称原文；bool 填 true/false；**只有问题里明确提到的槽位才能填，不要替用户补全条件**："
                "问“全市/扬州市/扬州”时不填 county（“全市”就是不限区县）；只问“企业”时不填 nature（只有明确写了"
                "危化品生产/经营/使用/储存/化工类/医药类等才填）；问“多少家企业”时不填 dimensions；"
                f"3) 只有当问题里出现明确时间表达（如“上个月”“2024年”“近30天”）时才填 time_range，按 data_as_of={as_of.isoformat()} 换算成 "
                "{\"start\":\"YYYY-MM-DD\",\"end\":\"YYYY-MM-DD\"}；end 不含，要填区间最后一天的下一天，"
                f"例如“今年”应为 {{\"start\":\"{as_of.year}-01-01\",\"end\":\"{(as_of + timedelta(days=1)).isoformat()}\"}}"
                f"、“近30天”应为 {{\"start\":\"{(as_of - timedelta(days=29)).isoformat()}\",\"end\":\"{(as_of + timedelta(days=1)).isoformat()}\"}}；"
                "问题没有时间表达时 time_range 必须为 null，不要用 data_as_of 代替；"
                "“最近N次/最近N条/前N名”里的“最近”只表示取前 N 条（填 limit），不是时间条件；"
                "只有带时间单位的才算（“近30天”“最近3个月”）；"
                "4) dimensions 只用于 aggregate 指标，取该指标 dimensions 中的值；“其中…多少”表示按该维度拆分；“哪些企业最多”用 enterprise 维度；"
                "5) 无法确定查询对象时 metric 填 null 并给出 clarification_question。\n"
                "只输出 JSON：{\"metric\": ..., \"filters\": {...}, \"time_range\": ..., \"dimensions\": [...], \"limit\": null, "
                "\"order\": \"desc\", \"clarification_question\": null}"
            )
            user = f"问题：{question}" + (f"\n上游结果：{upstream}" if upstream else "")
            return system, user

        def validate(raw: dict[str, Any]) -> QuerySpec:
            original_slots=copy.deepcopy(raw)
            if not raw.get("metric") and raw.get("clarification_question"):
                raise NeedClarification(str(raw["clarification_question"]))
            spec = normalize(raw, catalog, as_of, enterprises.resolve, data_scope)
            normalized=copy.deepcopy(spec.to_dict())
            corrected=self._align_time_range(spec,question,as_of,emit)
            emit('skill.slots.validated',decision_source='model',_diagnostic_body={'raw':original_slots,
                 'normalized':normalized,'corrected':copy.deepcopy(corrected.to_dict()),
                 'normalization_warnings':copy.deepcopy(corrected.warnings),'display':copy.deepcopy(corrected.display),
                 'correction_applied':normalized!=corrected.to_dict(),
                 'correction_reason':'relative_time_end_alignment' if normalized!=corrected.to_dict() else None})
            return corrected

        def rule() -> QuerySpec:
            raw = rule_fill(question, catalog, hints, as_of, enterprises.scan, enterprises.scan_partial,
                            self.chemicals.scan)
            return normalize(raw, catalog, as_of, enterprises.resolve, data_scope)

        try:
            return model_or_rule(gateway=self.gateway, route=ROUTE, skill=self.name, emit=emit,
                                 prompt=prompt, validate=validate, rule=rule)
        except NeedClarification:
            raise

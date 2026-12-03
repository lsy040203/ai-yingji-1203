"""Fill and validate metric slots.

`normalize` is the single gate for both sources: model JSON and rule output go
through the same validation (metric exists, slot allowed for the metric, code
in codes.yaml, enterprise resolvable, limit within bounds).
"""
from __future__ import annotations

from app.observability.runtime import traced

import re
from datetime import date
from typing import Any, Callable

from .builder import QuerySpec
from .catalog import MetricCatalog
from .timeparse import normalize_time_range, parse_time_range

EnterpriseResolver = Callable[[str], list[dict[str, str]]]


class NeedClarification(Exception):
    def __init__(self, question: str, candidates: list[str] | None = None):
        self.question, self.candidates = question, candidates or []
        super().__init__(question)


LIMIT_RE = re.compile(r"(?:最近|前|top\s*)(\d+)|(\d+)\s*(?:条|个|家|名|项)", re.I)
PROCESS_RE = re.compile(r"(?:涉及|采用|使用|有)?([一-鿿]{2,4}?)工艺")
GENERIC_PROCESS = {"高危", "危险", "重点监管", "重点", "监管", "涉及", "化工", "相关"}
WARNING_RE = re.compile(r"超过\s*(\d+)\s*(小时|天)")
# "君睿气体公司" / "XX化工厂": a named entity the question is about
ENTERPRISE_MENTION_RE = re.compile(r"([一-鿿A-Za-z0-9]{2,20}?(?:有限公司|股份公司|公司|集团|化工厂|厂))")
# 只用于“名字像企业但解析不到 → 澄清”的判断（“联环药业”“君睿气体”没有“公司/厂”后缀）。
# 不参与取 filter，避免把“化工企业”这类通称当企业名。
ENTERPRISE_NAME_RE = re.compile(r"([一-鿿]{2,6}(?:药业|气体|化工|石化|化纤|新材|科技|实业|能源|涂料|树脂|股份|有限))")
REQUEST_PREFIX_RE = re.compile(r"^(?:请|麻烦)?(?:帮我|帮忙|给我)?(?:查查|查一下|查询|看看|看一下|统计|列出|关于)?")
GENERIC_ENTERPRISE = {"公司", "企业", "化工厂", "工厂", "各公司", "哪些公司", "哪家公司", "全市公司"}
# “承包商在厂区里做的动火作业有多少次？”会被 ENTERPRISE_MENTION_RE 抠出“承包商在厂”：
# 带方位/指代/疑问词的片段不是企业名，拿去查企业只会弹出无意义的澄清。
MENTION_BLOCK_WORDS = ("哪些", "哪家", "多少", "几个", "各", "在", "到", "进", "入", "该", "此", "这", "那", "里", "内", "外", "的")


def _is_enterprise_mention(text: str) -> bool:
    """Extracted name mention -> is it plausible as an enterprise name."""
    return text not in GENERIC_ENTERPRISE and not any(w in text for w in MENTION_BLOCK_WORDS)



@traced('skills.metrics.slots._resolve_scope', '解析业务数据权限范围')
def _resolve_scope(catalog: MetricCatalog, data_scope: dict[str, Any] | None) -> dict[str, Any] | None:
    """Translate the authenticated data scope into a WHERE fragment.

    The request body never reaches this function: `data_scope` comes from the auth context.
    An unrestricted scope (admin / service) or an unconfigured catalog yields None.
    """
    if data_scope is None or data_scope.get("unrestricted"):
        return None
    raw_values = [str(v) for v in (data_scope.get("counties") or data_scope.get("values") or []) if v]
    column = (catalog.data_scope or {}).get("column")
    if not raw_values or not column:
        raise ValueError("restricted data scope is empty or unsupported")
    # Values may be given as DB codes ("321084") or Chinese names ("高邮市"); run them through the
    # configured code table so an API key can be written either way.
    table = catalog.codes.get(str((catalog.data_scope or {}).get("codes") or ""))
    values, labels = [], []
    for value in raw_values:
        code = table.lookup(value) if table else value
        if code is None:
            raise ValueError(f"data scope value {value!r} is not a valid {getattr(table, 'label', 'scope')} code")
        values.append(code)
        labels.append(table.label_of(code) if table else value)
    return {"column": column, "values": values,
            "label": str(data_scope.get("label") or "、".join(labels))}


@traced('skills.metrics.slots.normalize', '归一化并验证指标槽位')
def normalize(raw: dict[str, Any], catalog: MetricCatalog, as_of: date, resolve_enterprise: EnterpriseResolver,
              data_scope: dict[str, Any] | None = None) -> QuerySpec:
    name = raw.get("metric") or raw.get("metric_name")
    if name not in catalog.metrics:
        raise ValueError(f"unknown metric {name!r}")
    metric = catalog.metrics[name]
    spec = QuerySpec(metric=name)
    spec.scope = _resolve_scope(catalog, data_scope)
    raw_filters = raw.get("filters") or {}
    work_type = raw_filters.get("work_type")
    work_type_code = catalog.codes["work_type"].lookup(work_type) if work_type not in (None, "", []) and not isinstance(work_type, list) else None
    level_aliases = "fire" if work_type_code == "1" else "other"   # 动火“特级/一级/二级”与其他作业级别编码不同

    for slot, value in raw_filters.items():
        if value in (None, "", []):
            continue
        if slot == "time_range":
            raw.setdefault("time_range", value)
            continue
        if slot not in metric.filters:
            raise ValueError(f"slot {slot!r} not allowed for {name}")
        slot_type = catalog.slots[slot]["type"]
        if slot_type == "code":
            table = catalog.code_table_for_slot(slot)
            alias_set = level_aliases if slot == "work_level" else None
            values = value if isinstance(value, list) else [value]
            codes = [table.lookup(v, alias_set) for v in values]
            if None in codes:
                raise ValueError(f"value {value!r} not valid for {slot}")
            spec.filters[slot] = codes if len(codes) > 1 else codes[0]
            spec.display[table.label] = "、".join(table.label_of(c, alias_set) for c in codes)
        elif slot_type == "bool":
            flag = value if isinstance(value, bool) else str(value).lower() in ("1", "true", "是", "yes")
            spec.filters[slot] = flag
            spec.display[catalog.slot_label(slot)] = "是" if flag else "否"
        elif slot_type == "enterprise":
            matches = resolve_enterprise(str(value))
            if not matches:
                raise NeedClarification(f"没有找到名称包含“{value}”的企业，请提供更完整的企业名称。")
            if len(matches) > 1:
                raise NeedClarification(f"“{value}”匹配到多家企业，请确认是哪一家。",
                                        [m["short_name"] or m["enterprise_name"] for m in matches[:8]])
            spec.filters[slot] = [matches[0]["org_code"]]
            spec.display["企业"] = matches[0]["short_name"] or matches[0]["enterprise_name"]
        else:
            spec.filters[slot] = str(value)[:50]
            spec.display[catalog.slot_label(slot)] = str(value)[:50]

    time_range = normalize_time_range(raw.get("time_range"), as_of)
    if time_range:
        if metric.time_column:
            spec.time_range = time_range
            spec.display["时间范围"] = f"{time_range['label']}（{time_range['start']} 至 {time_range['end']}，不含结束日）"
        else:
            spec.warnings.append(f"指标“{metric.title}”不按时间统计，已忽略时间条件“{time_range['label']}”。")

    dims = [d for d in raw.get("dimensions") or [] if d]
    if metric.kind == "aggregate":
        bad = [d for d in dims if d not in metric.dimensions]
        if bad:
            raise ValueError(f"dimensions {bad} not allowed for {name}")
        spec.dimensions = dims[:2]
    limit = raw.get("limit") or catalog.default_limit
    spec.limit = max(1, min(int(limit), catalog.max_limit))
    spec.order = "asc" if raw.get("order") == "asc" else "desc"
    return spec


@traced('skills.metrics.slots.rule_fill', '规则填写指标槽位')
def rule_fill(question: str, catalog: MetricCatalog, hints: dict[str, Any], as_of: date,
              scan_enterprises: Callable[[str], list[str]],
              scan_partial_enterprises: Callable[[str], list[str]] | None = None,
              scan_chemicals: Callable[[str], list[str]] | None = None) -> dict[str, Any]:
    """Keyword rules producing the same raw shape the model returns."""
    q = question
    # 多目标句按第一句选指标：第二句往往属于另一个业务域（“全市有多少家危化企业？另外，企业主要负责人
    # 对重大危险源要负什么责任？”里的“重大危险源”是法规问题），不能拿它去判指标缺口。
    metric_clause = re.split(r"[？?]", q)[0].strip() or q
    # 没有注册指标的业务对象（例如“重大危险源”）不能静默退化成“全部企业”这种答案，
    # 要明确说清楚并请用户换问法。
    unsupported = [t for t in hints.get("unsupported_metric_terms", []) if t in metric_clause]
    if unsupported:
        raise NeedClarification(
            f"当前指标目录里没有“{'、'.join(unsupported)}”对应的口径，无法给出数量。"
            "可以问：企业数量、特殊作业、超期报警、隐患治理、危险化学品、高危工艺、装置仓库、安全承诺。")
    # 写了具体化学品名（“甲醇”“液氨”）算危险化学品问题；但通称已经命中的业务域（隐患/作业/报警…）优先，
    # 只有落到“企业”这个兜底域或没命中时才改判。
    chemicals = scan_chemicals(q) if scan_chemicals else []
    # domain_overrides 先于 domains：像“危化品生产企业”这种词里出现“危化品”但问的是企业性质的
    # 情况，必须锁定到企业域，否则会落到危险化学品台账指标上。
    override = next((d["domain"] for d in hints.get("domain_overrides") or [] if any(k in q for k in d["keywords"])), None)
    matched = next((d["domain"] for d in hints["domains"] if any(k in q for k in d["keywords"])), None)
    domain = override or ("危险化学品" if (chemicals and matched in (None, "企业")) else matched)
    if domain is None:
        raise NeedClarification("没有识别出要查询的业务数据类型，请说明是企业、特殊作业、超期报警、隐患、危险化学品、高危工艺、装置仓库还是安全承诺。")
    candidates = [m for m in catalog.metrics.values() if m.domain == domain]
    keyed = [m for m in candidates if any(k in q for k in hints.get("metric_keywords", {}).get(m.name, []))]
    candidates = keyed or [m for m in candidates if m.name not in hints.get("metric_keywords", {})] or candidates
    wants_list = any(w in q for w in hints["list_words"]) and not any(w in q for w in hints["aggregate_words"])
    kind = "list" if wants_list else "aggregate"
    metric = next((m for m in candidates if m.kind == kind), candidates[0])

    raw: dict[str, Any] = {"metric": metric.name, "filters": {}, "dimensions": []}
    # 码值只从第一句里扫：多目标句（“哪些企业重大隐患最多？这些企业涉及哪些高危工艺？”）的第二句
    # 属于另一个业务域，让它的词去命中本指标的码表会把答案过滤成 0 行。
    filter_text = metric_clause
    if metric.kind == "aggregate" and any(t in q for t in hints["dimension_triggers"]):
        if "其中" in q:   # "……有多少次，其中特级多少" -> break down by the dimension named after 其中
            before, after = q.split("其中", 1)
            for dim in metric.dimensions:
                table = catalog.code_table_for_slot(dim)
                alias_set = ("fire" if "动火" in q else "other") if dim == "work_level" else None
                # the broken-down dimension is the one named only after 其中 (动火 in both halves is a filter)
                if table and table.scan(after, alias_set) and not table.scan(before, alias_set):
                    raw["dimensions"].append(dim)
                    filter_text = q.split("其中", 1)[0]
                    break
        for word in sorted(hints["dimension_words"], key=len, reverse=True):
            if word in q and len(raw["dimensions"]) < 2:
                dim = next((d for d in hints["dimension_words"][word] if d in metric.dimensions), None)
                if dim and dim not in raw["dimensions"]:
                    raw["dimensions"].append(dim)
        raw["order"] = "asc" if "最少" in q else "desc"
    if metric.kind == "aggregate" and not raw["dimensions"] and any(t in q for t in ("最多", "最少", "排名", "排行")):
        raw["dimensions"].append("enterprise") if "enterprise" in metric.dimensions else None

    scan_filters(raw["filters"], filter_text, q, metric, catalog, hints, dimensions=raw["dimensions"],
                 scan_enterprises=scan_enterprises, scan_partial_enterprises=scan_partial_enterprises,
                 chemicals=chemicals)

    if (tr := parse_time_range(q, as_of)) is not None:
        raw["time_range"] = tr
    if m := LIMIT_RE.search(q):
        raw["limit"] = int(m.group(1) or m.group(2))
    return raw


def scan_filters(filters: dict[str, Any], filter_text: str, question: str, metric: Metric,
                 catalog: MetricCatalog, hints: dict[str, Any], *, dimensions: list[str] | None = None,
                 scan_enterprises: Callable[[str], list[str]],
                 scan_partial_enterprises: Callable[[str], list[str]] | None = None,
                 scan_chemicals: Callable[[str], list[str]] | None = None,
                 chemicals: list[str] | None = None, work_type_hint: Any = None) -> dict[str, Any]:
    """把问句里**明确写出**的过滤条件填进 `filters`（rule_fill 与追问继承共用同一段扫描）。

    `filter_text` 是扫码值的文本（多目标句只取第一句），`question` 是扫企业名/工艺名的全文；
    与 rule_fill 的行为逐字一致，追问继承只是换一个调用点（当前问题覆盖继承值，见 skill.py）。
    `work_type_hint` 只在追问继承时用：作业级别的别名表按作业类型分（动火的“特级”），
    当前句子只写“那特级呢”时得靠上一轮继承来的作业类型才能选对别名表。
    """
    if chemicals is None:
        chemicals = scan_chemicals(question) if scan_chemicals else []
    for slot in metric.filters:
        if slot in (dimensions or []):
            continue
        spec = catalog.slots[slot]
        if spec["type"] == "code":
            work_type = filters.get("work_type", work_type_hint)
            alias_set = ("fire" if work_type == "1" else "other") if slot == "work_level" else None
            code = catalog.code_table_for_slot(slot).scan(filter_text, alias_set)
            if code is not None:
                filters[slot] = code
        elif spec["type"] == "bool":
            words = hints["bool_keywords"].get(slot, {})
            for flag in ("false", "true"):   # negative phrases first: 未整改 contains 整改
                if any(w in filter_text for w in words.get(flag, [])):
                    filters[slot] = flag == "true"
                    break
        elif spec["type"] == "enterprise":
            names = scan_enterprises(question)
            if names:
                filters[slot] = names[0]
            elif (m := ENTERPRISE_MENTION_RE.search(question)) and _is_enterprise_mention(m.group(1)):
                filters[slot] = REQUEST_PREFIX_RE.sub("", m.group(1))   # normalize() resolves it or asks the user
            elif scan_partial_enterprises and (partial := scan_partial_enterprises(question)):
                # “海源有多少条隐患”：只写了简称的前半段。交给 normalize() 判定唯一命中还是多义，
                # 多义时返回澄清问题和候选企业。
                filters[slot] = partial[0]
            elif (m := ENTERPRISE_NAME_RE.search(question)):
                # 名字明显是企业（“联环药业”“君睿气体”），但目录里解析不到：按“找不到 → need_clarify”
                # 处理，而不是静默返回全部企业。
                name = REQUEST_PREFIX_RE.sub("", m.group(1))
                raise NeedClarification(f"没有找到名称包含“{name}”的企业，请提供更完整的企业名称。")
        elif slot == "process_name":
            name = next((m.group(1) for m in PROCESS_RE.finditer(question) if m.group(1) not in GENERIC_PROCESS), None)
            if name:
                filters[slot] = name
        elif slot == "chemical_name":
            if chemicals:
                filters[slot] = chemicals[0]   # 已按长度倒序，最长的那个名称最具体
        elif slot == "warning_content":
            if m := WARNING_RE.search(question):
                filters[slot] = f"超过{m.group(1)}{m.group(2)}"
    return filters

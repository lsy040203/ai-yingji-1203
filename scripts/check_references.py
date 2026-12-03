#!/usr/bin/env python3
"""检查 references 是否自洽（新增指标只改 metrics.yaml / codes.yaml，不改代码）。

业务答复落地时只动这两个文件，一次手误（指标引用了不存在的码表、槽位没在
slots 里声明、rule_hints 指向不存在的业务域）在运行时表现为"某个问题答错"，
要跑 9 分钟的评测集才看得出来。这个脚本 1 秒给出结论。

补两段自检：
  * 法规目录自检：catalog.yaml 每份文件都存在、元数据齐全且格式正确、同一法规只有一个现行版、
    废止文件不在检索索引里；来源字段（source_url/retrieved_at）要么都不写、要么都写对。
  * 敏感列自检：metrics.yaml 的 `forbidden_columns`（作业表的 zyryxx / jhrzjbh 等）
    在任何指标、槽位、from/where/select/dimensions 里出现即报错。
    与 app/skills/metrics/builder.py 的运行时拦截共用 builder.metric_expressions 一份清单。

Usage:
  .venv/bin/python scripts/check_references.py            # 有问题退出码 1
  .venv/bin/python scripts/check_references.py --json out.json
  # 拿临时副本演练自检（不碰仓库里的目录）：
  .venv/bin/python scripts/check_references.py --catalog /tmp/x/catalog.yaml --documents-dir /tmp/x
"""
from __future__ import annotations

# yingji-observe: bootstrap-begin
try:
    from ._observe_entry import install as _yingji_observe_install
except ImportError:
    from _observe_entry import install as _yingji_observe_install
_yingji_observe_install()
del _yingji_observe_install
# yingji-observe: bootstrap-end

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.infra.settings import ROOT  # noqa: E402
from app.skills.metrics.builder import forbidden_hits  # noqa: E402
from app.skills.metrics.catalog import MetricCatalog  # noqa: E402
from app.skills.references import ReferenceManager  # noqa: E402

DEFAULT_CATALOG = ROOT / "data/regulations/catalog.yaml"
DEFAULT_DOCUMENTS = ROOT / "data/raw/rag_documents"
DEFAULT_CHUNKS = ROOT / "data/regulations/chunks.jsonl"

# catalog.yaml 的取值域。写错（例如 structure: artical）会让切分走错分支，必须报错。
LEVELS = {"国家", "省", "市", "县", "区"}
STRUCTURES = {"article", "standard", "notice"}
STATUSES = {"现行", "废止"}
REQUIRED_FIELDS = ("doc_id", "file", "title", "doc_no", "issuer", "level", "year", "status", "structure")
KNOWN_FIELDS = set(REQUIRED_FIELDS) | {"effective_date", "skip_headings", "source_url", "retrieved_at",
                                      "source_note", "tenant_scope"}
# “未知字段留空，不要猜测”（catalog.yaml 首行注释）：这些占位值等于猜，要报错。
PLACEHOLDERS = {"待确认", "待定", "待补充", "未知", "不详", "不清楚", "todo", "tbd", "n/a", "?", "？", "-", "无"}
DOC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9.\-]*$")
URL_RE = re.compile(r"^https?://\S+$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


from app.observability.runtime import traced

def _is_placeholder(value) -> bool:
    return isinstance(value, str) and value.strip().lower() in PLACEHOLDERS


def _iter_strings(node) -> list[str]:
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        return [s for v in node.values() for s in _iter_strings(v)]
    if isinstance(node, (list, tuple)):
        return [s for v in node for s in _iter_strings(v)]
    return []


def check_regulations(catalog_path: Path, documents_dir: Path, chunks_path: Path,
                      problems: list[str], warnings: list[str]) -> dict:
    """法规目录自检。返回给 --json 用的统计块。"""
    info: dict = {"catalog": str(catalog_path), "documents": 0, "current": 0, "repealed": 0,
                  "levels": {}, "structures": {}, "doc_ids": [], "current_titles": [], "repealed_doc_ids": [],
                  "index_chunks": 0, "index_docs": [], "index_missing_current": [], "index_repealed_present": [],
                  "unregistered_files": [], "without_source": []}
    if not catalog_path.is_file():
        problems.append(f"法规目录不存在：{catalog_path}")
        return info
    try:
        doc = yaml.safe_load(catalog_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        problems.append(f"法规目录不是合法 YAML：{exc}")
        return info

    documents = doc.get("documents") or []
    info["documents"] = len(documents)
    if not documents:
        problems.append("法规目录里没有任何文件")
    seen_ids: dict[str, int] = {}
    families: dict[str, list[str]] = {}
    registered_files: set[str] = set()

    for i, entry in enumerate(documents, start=1):
        where = f"法规目录第 {i} 条"
        if not isinstance(entry, dict):
            problems.append(f"{where}不是映射")
            continue
        doc_id = str(entry.get("doc_id") or "")
        label = f"法规 {doc_id or where}"
        for field in REQUIRED_FIELDS:
            value = entry.get(field)
            if value is None or (isinstance(value, str) and not value.strip()):
                problems.append(f"{label} 缺 {field}（元数据必须齐全；不知道就留空并说明，不要猜）")
            elif _is_placeholder(value):
                problems.append(f"{label} 的 {field} 是占位值 {value!r}：不要猜，待确认时留空并写进 source_note")

        for key in entry:
            if key not in KNOWN_FIELDS:
                warnings.append(f"{label} 有未知字段 {key!r}：拼写错误会让元数据静默丢失，确认后补进 KNOWN_FIELDS")

        if doc_id:
            if not DOC_ID_RE.match(doc_id):
                problems.append(f"{label} 的 doc_id 只允许小写字母/数字/中划线/点：{doc_id!r}")
            if doc_id in seen_ids:
                problems.append(f"{label} 的 doc_id 与第 {seen_ids[doc_id]} 条重复")
            seen_ids[doc_id] = i
            info["doc_ids"].append(doc_id)

        level, status, structure = entry.get("level"), entry.get("status"), entry.get("structure")
        info["levels"][str(level)] = info["levels"].get(str(level), 0) + 1
        info["structures"][str(structure)] = info["structures"].get(str(structure), 0) + 1
        if level not in LEVELS:
            problems.append(f"{label} 的 level={level!r} 不在 {sorted(LEVELS)} 内")
        if status not in STATUSES:
            problems.append(f"{label} 的 status={status!r} 不在 {sorted(STATUSES)} 内")
            status = None
        if structure not in STRUCTURES:
            problems.append(f"{label} 的 structure={structure!r} 不在 {sorted(STRUCTURES)} 内")

        year = entry.get("year")
        if not isinstance(year, int) or not 1949 <= year <= date.today().year + 1:
            problems.append(f"{label} 的 year={year!r} 不是合理的年份整数")

        effective = entry.get("effective_date")
        if effective in (None, ""):
            warnings.append(f"{label} 未登记 effective_date（施行日期）；对外答复引用该文件时要说明")
        elif isinstance(effective, str):
            iso = effective.strip()
            if len(iso) == 7:                     # YYYY-MM，容许但提示补到日
                warnings.append(f"{label} 的 effective_date={effective!r} 只精确到月")
            elif not DATE_RE.match(iso):
                problems.append(f"{label} 的 effective_date={effective!r} 不是 YYYY-MM-DD")

        file_name = entry.get("file")
        if isinstance(file_name, str) and file_name.strip():
            registered_files.add(file_name.strip())
            target = documents_dir / file_name.strip()
            if not target.is_file():
                problems.append(f"{label} 的 file 不存在：{target}")
            elif target.suffix.lower() != ".md":
                warnings.append(f"{label} 的 file 不是 .md（{target.suffix}），切分按 Markdown 处理")

        # 原文来源证据：两个字段要么都不写，要么都写且格式正确（新增的文件必须写）
        source_url, retrieved_at = entry.get("source_url"), entry.get("retrieved_at")
        if (source_url is None) != (retrieved_at is None):
            problems.append(f"{label} 的 source_url / retrieved_at 必须同时登记或同时留空")
        elif source_url:
            if not URL_RE.match(str(source_url)):
                problems.append(f"{label} 的 source_url 不是 http(s) 链接：{source_url!r}")
            if not DATE_RE.match(str(retrieved_at)):
                problems.append(f"{label} 的 retrieved_at={retrieved_at!r} 不是 YYYY-MM-DD")
            elif str(retrieved_at) > date.today().isoformat():
                problems.append(f"{label} 的 retrieved_at={retrieved_at!r} 晚于今天，日期不可信")
        elif status == "现行":
            info["without_source"].append(doc_id or where)

        if status == "现行":
            info["current"] += 1
            info["current_titles"].append(str(entry.get("title") or ""))
            family = re.sub(r"[\s《》（）()]", "", str(entry.get("title") or doc_id))
            families.setdefault(family, []).append(doc_id or where)
        elif status == "废止":
            info["repealed"] += 1
            info["repealed_doc_ids"].append(doc_id or where)

    # 同一法规只能有一个现行版：同名（去掉书名号/空白）视为同一法规家族
    for family, ids in families.items():
        if len(ids) > 1:
            problems.append(f"同一法规 {family!r} 有 {len(ids)} 个现行版：{ids}；旧版必须标 废止")

    # 目录与检索索引（chunks.jsonl）必须一致：现行文件要在索引里，废止文件绝不能在里面
    if chunks_path.is_file():
        index_docs: set[str] = set()
        repealed_in_index: set[str] = set()
        for line in chunks_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                problems.append(f"{chunks_path} 里有非法 JSON 行，索引可能损坏")
                break
            meta = row.get("metadata") or {}
            index_docs.add(str(row.get("doc_id")))
            if meta.get("status") == "废止":
                repealed_in_index.add(str(row.get("doc_id")))
        info["index_chunks"] = sum(1 for line in chunks_path.read_text(encoding="utf-8").splitlines() if line.strip())
        info["index_docs"] = sorted(index_docs)
        info["index_missing_current"] = sorted(set(info["doc_ids"]) - index_docs - set(info["repealed_doc_ids"]))
        info["index_repealed_present"] = sorted(repealed_in_index)
        for doc_id in info["index_missing_current"]:
            warnings.append(f"现行法规 {doc_id} 不在检索索引里：重跑 scripts/ingest_regulations.py")
        for doc_id in info["index_repealed_present"]:
            problems.append(f"废止法规 {doc_id} 出现在检索索引里：重跑 scripts/ingest_regulations.py")
    else:
        warnings.append(f"没有检索索引 {chunks_path}：跳过目录与索引的一致性检查")

    if documents_dir.is_dir():
        info["unregistered_files"] = sorted(p.name for p in documents_dir.glob("*.md")
                                            if p.name not in registered_files)
        for name in info["unregistered_files"]:
            warnings.append(f"{documents_dir} 下的 {name} 没有登记到 catalog.yaml：要么登记，要么删掉")

    if info["without_source"]:
        warnings.append(f"{len(info['without_source'])} 份现行法规未登记原文来源（source_url/retrieved_at）："
                        f"{info['without_source']}；新增文件必须登记")
    return info


def check_forbidden_columns(catalog: MetricCatalog, doc: dict,
                            problems: list[str], warnings: list[str]) -> dict:
    """敏感列自检：与 builder.build_sql 的运行时拦截共用同一份表达式清单。"""
    declared = list(catalog.forbidden_columns)
    info: dict = {"declared": declared, "hits": [], "slot_hits": []}
    if not declared:
        problems.append("metrics.yaml 没有 forbidden_columns：作业表的姓名/身份证号列无防护")
        return info
    for metric in catalog.metrics.values():
        for where, column in forbidden_hits(metric):
            info["hits"].append({"metric": metric.name, "where": where, "column": column})
            problems.append(f"指标 {metric.name} 的 {where} 引用了敏感列 {column!r}"
                            "（metrics.yaml forbidden_columns）")
    for slot, spec in (doc.get("slots") or {}).items():
        for text in _iter_strings(spec):
            for column in declared:
                if column.lower() in text.lower():
                    info["slot_hits"].append({"slot": slot, "column": column, "text": text})
                    problems.append(f"槽位 {slot} 引用了敏感列 {column!r}（{text!r}）")
    scope_column = str((doc.get("data_scope") or {}).get("column") or "")
    for column in declared:
        if column.lower() in scope_column.lower():
            problems.append(f"data_scope.column={scope_column!r} 引用了敏感列 {column!r}")
    return info


@traced('scripts.check_references.main', '校验技能引用入口')
def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", default="", help="同时把结果写到该路径")
    parser.add_argument("--catalog", default=str(DEFAULT_CATALOG), help="法规目录 YAML（默认仓库内）")
    parser.add_argument("--documents-dir", default=str(DEFAULT_DOCUMENTS), help="法规原文目录")
    parser.add_argument("--chunks", default=str(DEFAULT_CHUNKS), help="检索索引 chunks.jsonl")
    args = parser.parse_args()

    refs = ReferenceManager().snapshot()
    metrics_ref = refs["metrics"]
    doc = metrics_ref.yaml("metrics")
    codes = metrics_ref.yaml("codes")
    catalog = MetricCatalog(doc, codes)

    problems: list[str] = []
    warnings: list[str] = []

    # 1) 指标引用的码表必须存在
    referenced: set[str] = set()
    for m in doc["metrics"]:
        for where, group in (("filters", m.get("filters", {})), ("dimensions", m.get("dimensions", {})),
                             ("select", m.get("select", {}))):
            for key, spec in group.items():
                if isinstance(spec, dict) and spec.get("codes"):
                    referenced.add(spec["codes"])
                    if spec["codes"] not in catalog.codes:
                        problems.append(f"指标 {m['name']} 的 {where}.{key} 引用了不存在的码表 {spec['codes']!r}")
    for slot, spec in doc["slots"].items():
        if spec.get("type") == "code":
            table = spec.get("codes")
            if not table:
                problems.append(f"槽位 {slot} 是 code 类型但没有 codes 字段")
            elif table not in catalog.codes:
                problems.append(f"槽位 {slot} 引用了不存在的码表 {table!r}")
            else:
                referenced.add(table)

    # 2) 指标的 filters 必须是 slots 里声明过的槽位；必须有 from / where
    for m in doc["metrics"]:
        for slot in m.get("filters", {}):
            if slot not in doc["slots"]:
                problems.append(f"指标 {m['name']} 的 filters.{slot} 没在顶层 slots 里声明")
        if not m.get("from"):
            problems.append(f"指标 {m['name']} 缺 from")
        if m.get("kind") == "aggregate" and not m.get("measure"):
            problems.append(f"指标 {m['name']} 是 aggregate 但没有 measure")
        if m.get("kind") == "list" and not m.get("select"):
            problems.append(f"指标 {m['name']} 是 list 但没有 select")
        if m.get("time_column") is None and m.get("filters") and "time_range" in m.get("filters", {}):
            warnings.append(f"指标 {m['name']} 声明了 time_range 槽位但没有 time_column")

    # 3) 租户数据范围列必须存在
    scope = doc.get("data_scope") or {}
    if not scope.get("column"):
        problems.append("data_scope.column 为空：租户数据范围会静默失效")
    elif scope.get("codes") and scope["codes"] not in catalog.codes:
        problems.append(f"data_scope.codes 引用了不存在的码表 {scope['codes']!r}")

    # 4) rule_hints 指向的业务域必须真的存在，关键词不能为空
    hints = doc.get("rule_hints", {})
    domains = {m["domain"] for m in doc["metrics"]}
    for i, entry in enumerate(hints.get("domains", []) + hints.get("domain_overrides", [])):
        if entry.get("domain") not in domains:
            problems.append(f"rule_hints 第 {i + 1} 条指向不存在的业务域 {entry.get('domain')!r}（现有：{sorted(domains)}）")
        if not entry.get("keywords"):
            problems.append(f"rule_hints 第 {i + 1} 条（{entry.get('domain')}）没有 keywords")
    for m in doc["metrics"]:
        if m["name"] not in {x["name"] for x in doc["metrics"]}:
            problems.append(f"rule_hints.metric_keywords 提到了不存在的指标 {m['name']!r}")
    for name in hints.get("metric_keywords", {}):
        if name not in catalog.metrics:
            problems.append(f"rule_hints.metric_keywords 提到了不存在的指标 {name!r}")

    # 5) 码表本身
    for name, spec in codes.items():
        if not isinstance(spec, dict) or "values" not in spec:
            continue
        if not spec.get("label"):
            problems.append(f"码表 {name} 缺 label")
        if spec.get("confirmed", True) is False and not spec.get("status"):
            warnings.append(f"码表 {name} 仍是 confirmed: false 且未标“暂不使用”→ 用到它的指标答案会带“口径待业务确认”")

    # 6) 法规目录自检
    regulations = check_regulations(Path(args.catalog), Path(args.documents_dir), Path(args.chunks),
                                    problems, warnings)

    # 7) 敏感列自检
    forbidden = check_forbidden_columns(catalog, doc, problems, warnings)

    used = referenced
    unused = sorted(set(catalog.codes) - used)
    result = {
        "ok": not problems,
        "metrics": len(doc["metrics"]),
        "code_tables": len(catalog.codes),
        "code_tables_used": sorted(used),
        "code_tables_unused": unused,
        "unconfirmed": {n: c.label for n, c in catalog.codes.items() if not c.confirmed},
        "problems": problems,
        "warnings": warnings,
        "regulations": regulations,
        "forbidden_columns": forbidden,
    }

    print(f"metrics.yaml: {result['metrics']} 个指标 | codes.yaml: {result['code_tables']} 个码表"
          f"（被指标引用 {len(used)} 个，未引用 {len(unused)} 个）")
    print(f"未确认码表：{result['unconfirmed'] or '无'}")
    print(f"catalog.yaml: {regulations['documents']} 份文件（现行 {regulations['current']} / 废止 "
          f"{regulations['repealed']}）| 检索索引 {regulations['index_chunks']} 条 / {len(regulations['index_docs'])} 份文件")
    print(f"敏感列：声明 {len(forbidden['declared'])} 个片段 {forbidden['declared']}，命中 {len(forbidden['hits'])} 处")
    for w in warnings:
        print(f"  WARN  {w}")
    for p in problems:
        print(f"  ERROR {p}")
    print("references 自洽" if not problems else f"references 有 {len(problems)} 处问题")

    if args.json:
        Path(args.json).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"wrote {args.json}")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())

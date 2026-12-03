"""INTEGRATING step: template draft first, then model polishing with consistency checks."""
from __future__ import annotations

from app.observability.runtime import traced

import re
from typing import Any, Callable

from ..infra.gateway import ModelGateway
from ..infra.llm import LLMError
from .state import RAG_CAPABILITY, SQL_CAPABILITY, AgentState, Task

# dates/times are single tokens so "12" inside 2025-08-12 cannot vouch for a made-up "12 条"
NUMBER_RE = re.compile(r"\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}(?::\d{2})?)?|\d+(?:\.\d+)?")
CN_DATE_RE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日")
CN_MONTH_RE = re.compile(r"(\d{4})年(\d{1,2})月(?!\d)")
CITE_RE = re.compile(r"\[(\d+)\]")
LIST_MARKER_RE = re.compile(r"(?m)^\s*(?:\d{1,2}[.、)）]|[（(]\d{1,2}[)）])\s*")
SECTION_DATA, SECTION_LAW, SECTION_NOTE = "【业务数据】", "【法规依据】", "【说明】"
MAX_ROWS = 20

# “1,234”是千分位写法，不是新数字；比对前先去掉分隔符，避免把 1234 误判成新数字。
THOUSANDS_RE = re.compile(r"(?<=\d)[,，](?=\d{3}(?!\d))")
# 中文数字：多字写法（“二十三”）一律算数字；单字（“3”→“三”）只有在带量词时才当数字，
# 否则“一般隐患”“三级”里的“一/三”会被误当成数字。
CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
CN_UNITS = {"十": 10, "百": 100, "千": 1000}
CN_MEASURES = "个条家次起套项人台座处张辆天年月日时分秒%％"
CN_NUMBER_RE = re.compile(rf"[零一二两三四五六七八九十百千万]{{2,}}|[零一二两三四五六七八九十](?=\s*[{CN_MEASURES}])")


def _cn_to_int(text: str) -> int | None:
    """“二十三” -> 23；“十五” -> 15。不认识的写法返回 None（调用方忽略该片段）。"""
    total = section = number = 0
    for char in text:
        if char in CN_DIGITS:
            number = CN_DIGITS[char]
        elif char in CN_UNITS:
            section += (number or 1) * CN_UNITS[char]
            number = 0
        elif char == "万":
            total = (total + section + number) * 10000
            section = number = 0
        else:
            return None
    return total + section + number


def _fact_numbers(text: str) -> set[str]:
    """润色稿与草稿比对用的数字集合：引用编号、列表序号剥离，日期与中文数字统一成同一写法。"""
    body = LIST_MARKER_RE.sub("", CITE_RE.sub("", text))
    body = CN_DATE_RE.sub(lambda m: f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}", body)
    body = CN_MONTH_RE.sub(lambda m: f"{m.group(1)}-{int(m.group(2)):02d}", body)
    body = THOUSANDS_RE.sub("", body)
    numbers = set(NUMBER_RE.findall(body))
    for cn in CN_NUMBER_RE.findall(body):
        value = _cn_to_int(cn)
        if value is not None:
            numbers.add(str(value))
    return numbers



# Drafts longer than this are returned as-is: rewriting a long, already-correct draft costs
# 13-20s of model time for wording only (measured 2026-10-08).
DEFAULT_MAX_POLISH_CHARS = 400


class Composer:
    def __init__(self, gateway: ModelGateway | None, max_polish_chars: int = DEFAULT_MAX_POLISH_CHARS):
        self.gateway = gateway
        self.max_polish_chars = max_polish_chars

    # ------------------------------------------------------------------ draft
    @traced('agent.composer.Composer.draft', '生成答案模板')
    def draft(self, state: AgentState) -> dict[str, Any]:
        """Deterministic answer built only from observations; also the fallback answer."""
        data_parts, law_parts, notes, evidence = [], [], [], []
        offset = 0
        for t in state.plan.tasks if state.plan else []:
            obs = t.observation
            if obs is not None:
                search = obs.data.get("search") or {}
                if search.get("retrieval_mode") == "bm25_fallback":
                    notes.append("向量检索不可用，本次使用 BM25 关键词检索。")
                if (search.get("rerank") or {}).get("status") in ("unavailable", "failed", "error", "fallback", "empty"):
                    notes.append("重排不可用或结果不满足要求，本次使用检索原始排序。")
            if t.status == "partial" and obs is not None:
                notes.append(str(obs.data.get("answer") or self._failure_note(t)))
                continue
            if t.status != "succeeded" or obs is None:
                notes.append(self._failure_note(t))
                continue
            if t.capability == SQL_CAPABILITY:
                data_parts.append(self._render_sql(t))
                notes += obs.data.get("warnings", [])
            elif t.capability == RAG_CAPABILITY:
                answer = str(obs.data.get("answer", ""))
                # Renumber citations so several RAG tasks never collide. The offset must advance by
                # the highest number actually emitted, not by the highest retrieved evidence number:
                # otherwise a task that retrieves 5 evidence items but cites only [1] pushes the next
                # task to [6] and the 引用 list ends up with a gap ([1], [6]).
                base = offset
                cited = {int(n) + base for n in CITE_RE.findall(answer)}
                law_parts.append(CITE_RE.sub(lambda m: f"[{int(m.group(1)) + base}]", answer))
                for e in obs.evidence:
                    if e["n"] + base in cited:
                        evidence.append({**e, "n": e["n"] + base})
                offset = max(cited, default=base)
        sections = []
        if data_parts:
            sections.append(SECTION_DATA + "\n" + "\n\n".join(data_parts))
        if law_parts:
            sections.append(SECTION_LAW + "\n" + "\n\n".join(law_parts))
        if notes:
            sections.append(SECTION_NOTE + "\n" + "\n".join(f"- {n}" for n in dict.fromkeys(notes)))
        if evidence:
            refs = "\n".join(f"[{e['n']}] 《{e['title']}》{e.get('doc_no') and '（' + e['doc_no'] + '）' or ''} {e['citation']}" for e in evidence)
            sections.append("引用：\n" + refs)
        text = "\n\n".join(sections) or "未能生成结果。"
        return {"text": text, "evidence": evidence, "has_data": bool(data_parts), "has_law": bool(law_parts),
                "protected_notes": list(dict.fromkeys(notes))}

    @staticmethod
    def _render_sql(t: Task) -> str:
        d = t.observation.data
        metric = d["metric"]
        cond = "，".join(f"{k}：{v}" for k, v in d.get("filters_display", {}).items())
        head = f"{metric['title']}（口径：{metric['definition']}；{cond + '；' if cond else ''}数据截至 {d['data_as_of']}）"
        rows = d.get("rows", [])
        if metric["kind"] == "aggregate" and not d.get("dimensions") and rows:
            return f"{head}\n结果：{rows[0].get('数量') or 0}"
        if not rows:
            return head + "\n查询结果为空（没有符合条件的记录）。"
        cols = list(rows[0].keys())
        lines = [" | ".join(cols)] + [" | ".join(str(r.get(c, "") if r.get(c) is not None else "") for c in cols) for r in rows[:MAX_ROWS]]
        more = f"\n（共 {d['row_count']} 行，仅显示前 {MAX_ROWS} 行）" if len(rows) > MAX_ROWS else ""
        truncated = "\n（结果已达返回上限，可能未列全）" if d.get("truncated") else ""
        return head + "\n" + "\n".join(lines) + more + truncated

    @staticmethod
    def _failure_note(t: Task) -> str:
        err = t.error or (t.observation.error if t.observation else None) or {}
        what = "业务数据查询" if t.capability == SQL_CAPABILITY else "法规检索"
        return f"{what}未完成（{t.task_question}）：{err.get('code', 'UNKNOWN')} {err.get('message', '')}".strip()

    # ------------------------------------------------------------------ polish
    @traced('agent.composer.Composer.compose', '合成并润色答案')
    def compose(self, state: AgentState, timeout_s: float, emit: Callable[..., Any]) -> dict[str, Any]:
        draft = self.draft(state)
        emit("compose.template", _diagnostic_body={"template": draft["text"], "evidence": draft["evidence"]})
        result = {"answer": draft["text"], "evidence": draft["evidence"], "compose_backend": "template", "fallback_reason": None}
        if not (draft["has_data"] or draft["has_law"]):
            result["fallback_reason"] = "nothing to polish"
            return result
        if self.gateway is None or not self.gateway.available("compose"):
            result["fallback_reason"] = "compose model unavailable"
            return result
        if self.max_polish_chars and len(draft["text"]) > self.max_polish_chars:
            # The template draft already carries 口径/数据截至/引用; polishing a long draft only
            # rewrites wording while the model re-emits every character, so latency grows with
            # answer length (measured: 55 chars -> 1s, 1_100 chars -> 15s, 1_315 chars -> timeout).
            result["fallback_reason"] = f"draft too long to polish ({len(draft['text'])} > {self.max_polish_chars} chars)"
            return result
        system = ("你是危化品安全监管问答助手，负责把系统生成的答案草稿整理成通顺的中文回复。"
                  "严格要求：1) 不得新增草稿中没有的事实、数字、法规或结论；2) 数字原样保留；"
                  f"3) 保留分节标题 {SECTION_DATA} {SECTION_LAW} {SECTION_NOTE}（草稿有哪些就保留哪些）；"
                  "4) 法规结论后的 [n] 引用编号原样保留；5) 末尾的“引用：”列表原样保留；6) 表格可改写为列表但不能删行。")
        user = f"用户问题：{state.question}\n\n答案草稿：\n{draft['text']}"
        try:
            polished = self.gateway.chat("compose", system, user, timeout_s=timeout_s, emit=emit).text.strip()
        except Exception:
            result["fallback_reason"] = "compose failed: model_error"
            return result
        problem = ("required status notes changed" if any(polished.count(note) != 1 for note in draft["protected_notes"])
                   else self.check(draft["text"], polished))
        emit("compose.validation", adopted=not bool(problem), reason=problem,
             _diagnostic_body={"polished": polished, "validation_error": problem})
        if problem:
            emit("compose.rejected", reason=problem)
            result["fallback_reason"] = f"consistency check failed: {problem}"
            return result
        return {**result, "answer": polished, "compose_backend": "model"}

    @staticmethod
    @traced('agent.composer.Composer.check', '校验合成一致性')
    def check(draft: str, polished: str) -> str | None:
        # 数字比对前统一写法：引用编号与列表序号不是事实；“3”→“三”“1,234”→“1234”
        # 都是同一件事，不能被当成“新增数字”放过去，也不能因为换了写法就判成丢数字。
        draft_numbers, body_numbers = _fact_numbers(draft), _fact_numbers(polished)
        extra = sorted(n for n in body_numbers if n not in draft_numbers)
        if extra:
            return f"new numbers {extra[:5]}"
        # 反方向也要查：润色把“共 163 家”“数据截至 2025-08-12”整段丢掉同样是事实损失。
        missing = sorted(n for n in draft_numbers if n not in body_numbers)
        if missing:
            return f"dropped numbers {missing[:5]}"
        draft_cites, cites = set(CITE_RE.findall(draft)), set(CITE_RE.findall(polished))
        if not cites <= draft_cites:
            return f"unknown citations {sorted(cites - draft_cites)}"
        if draft_cites and not cites:
            return "citations removed"
        for section in (SECTION_DATA, SECTION_LAW):
            if section in draft and section not in polished:
                return f"section {section} removed"
        return None

    # ------------------------------------------------------------------ non-integrate endings
    @staticmethod
    @traced('agent.composer.Composer.clarification', '生成澄清问题')
    def clarification(state: AgentState) -> str:
        c = state.clarification or {}
        question = c.get("question") or (state.plan.clarification_question if state.plan else None) or "请补充问题信息。"
        if c.get("candidates"):
            question += "\n可选：" + "、".join(c["candidates"])
        return question

"""Shared session/word-list helpers for the single Agent.

Follow-up judgement is **model-driven**: `FrontDoorRouter.classify` receives the
previous-turn summary in its prompt and returns `is_follow_up` plus a
`rewritten_question` (a self-contained question that already carries every
inherited condition). There is no rule gate or keyword classifier behind it:
when the model is unavailable, the request is simply treated as a new question
and Planning decides what to do with it.

What stays here is what several stages share:

  * `SUB_INTENTS`   — intent -> sub-intent mapping used by the front door and routing;
  * `intent_rules()` — the single entry point for `intent-rules.yaml`, read by
    routing's rule fallback (metric/regulation/domain word lists);
  * `previous_turn()` — extract the server-injected previous-turn summary;
  * `hits()`        — "which of these words appear in the text" used by fallbacks.
"""
from __future__ import annotations

from app.observability.runtime import traced

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:                                    # pragma: no cover - 只为类型检查
    from .references import ReferenceSnapshot

FOLLOW_UP_INTENTS = ("metrics", "qa_rag", "hybrid")
SUB_INTENTS = {"metrics": ["metrics"], "qa_rag": ["qa_rag"], "hybrid": ["metrics", "qa_rag"]}

# 法规期限/距离里的“多少”不表示业务行数；有明确取数动作时仍按业务查询处理。
DURATION_QUANTITY_RE = re.compile(r"多少\s*(?:个)?\s*(?:天|日|小时|分钟|月|年|工作日|米)")
STRONG_METRIC_TERMS = ("几家", "几个", "几条", "几次", "几套", "哪些企业", "哪家企业", "列出", "列表", "名单",
                       "清单", "明细", "统计", "分布", "排名", "排行", "占比", "趋势", "总数", "合计", "汇总", "数量")


def hits(text: str, terms: list[str]) -> list[str]:
    """`terms` 里出现在 `text` 中的词（保持词表顺序）。"""
    return [t for t in terms if t in text]


def intent_rules(refs: "ReferenceSnapshot") -> dict[str, Any]:
    """`intent-rules.yaml` 的唯一读取入口（routing 的规则兜底用）。"""
    return refs.stage("intent").yaml("intent-rules")


@traced('skills.follow_up.previous_turn', '读取可继承会话摘要')
def previous_turn(context: dict[str, Any] | None) -> dict[str, Any]:
    """服务端注入的上一轮摘要（app/agent/service.py）；没有或不可继承时返回空 dict。

    只有三种意图可以继承：metrics / qa_rag / hybrid。clarify 与 unsupported 轮没有业务对象，
    跟着它们走没有意义。
    """
    previous = (context or {}).get("previous_turn")
    if not isinstance(previous, dict) or previous.get("intent") not in FOLLOW_UP_INTENTS:
        return {}
    return previous if previous.get("tasks") else {}

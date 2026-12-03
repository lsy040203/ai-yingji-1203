"""Resolve Chinese time expressions to a [start, end) date range relative to data_as_of."""
from __future__ import annotations

from app.observability.runtime import traced

import re
from datetime import date, timedelta

CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "半": 0}


def _num(text: str) -> int:
    if text.isdigit():
        return int(text)
    if text == "十":
        return 10
    if text.startswith("十"):
        return 10 + CN_DIGITS.get(text[1:], 0)
    if "十" in text:
        tens, _, ones = text.partition("十")
        return CN_DIGITS.get(tens, 1) * 10 + (CN_DIGITS.get(ones, 0) if ones else 0)
    return CN_DIGITS.get(text, 0)


def _month_start(d: date) -> date:
    return d.replace(day=1)


def _add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    return date(d.year + y, m + 1, 1)


NUM = r"(\d+|[一二两三四五六七八九十]+)"


@traced('skills.metrics.timeparse.parse_time_range', '解析业务时间表达')
def parse_time_range(text: str, as_of: date) -> dict[str, str] | None:
    """Return {"start", "end", "label"} (end exclusive) or None when no time expression is found."""
    def out(start: date, end: date, label: str) -> dict[str, str]:
        return {"start": start.isoformat(), "end": end.isoformat(), "label": label}

    if m := re.search(r"(\d{4})年(\d{1,2})月", text):
        start = date(int(m.group(1)), int(m.group(2)), 1)
        return out(start, _add_months(start, 1), m.group(0))
    if m := re.search(r"(\d{4})年(第?([一二三四1-4])季度)", text):
        q = _num(m.group(3))
        start = date(int(m.group(1)), 3 * (q - 1) + 1, 1)
        return out(start, _add_months(start, 3), m.group(0))
    if m := re.search(r"(\d{4})(?:年|年度)", text):
        y = int(m.group(1))
        return out(date(y, 1, 1), date(y + 1, 1, 1), m.group(0))
    today = as_of
    # 相对年 + 更细的粒度（"去年12月""今年第一季度""本季度"）必须排在"今年/去年"这类
    # 年粒度判断之前，否则会被整年吃掉：实测"去年12月"曾返回整年 2024，
    # "本季度"直接返回 None 导致静默全量统计。
    REL_YEARS = {"今年": 0, "本年": 0, "去年": -1, "前年": -2, "明年": 1}
    if m := re.search(r"(今年|本年|去年|前年|明年)\s*(\d{1,2})\s*月", text):
        start = date(today.year + REL_YEARS[m.group(1)], int(m.group(2)), 1)
        return out(start, _add_months(start, 1), m.group(0))
    if m := re.search(r"(今年|本年|去年|前年|明年)\s*(?:第)?\s*([一二三四1-4])\s*季度", text):
        start = date(today.year + REL_YEARS[m.group(1)], 3 * (_num(m.group(2)) - 1) + 1, 1)
        return out(start, _add_months(start, 3), m.group(0))
    if m := re.search(r"(?:本|这个|当)\s*季度", text):
        start = date(today.year, 3 * ((today.month - 1) // 3) + 1, 1)
        return out(start, today + timedelta(days=1), m.group(0))   # 到基准日为止（含当天）
    if "今年" in text or "本年" in text:
        return out(date(today.year, 1, 1), today + timedelta(days=1), "今年")
    if "去年" in text:
        return out(date(today.year - 1, 1, 1), date(today.year, 1, 1), "去年")
    if "本月" in text or "这个月" in text:
        return out(_month_start(today), today + timedelta(days=1), "本月")
    if "上个月" in text or "上月" in text:
        start = _add_months(_month_start(today), -1)
        return out(start, _month_start(today), "上个月")
    if "今天" in text or "当天" in text:
        return out(today, today + timedelta(days=1), "今天")
    if "昨天" in text:
        return out(today - timedelta(days=1), today, "昨天")
    if "本周" in text:
        start = today - timedelta(days=today.weekday())
        return out(start, today + timedelta(days=1), "本周")
    if m := re.search(rf"(?:近|最近|过去){NUM}(?:个)?月", text):
        n = _num(m.group(1))
        return out(_add_months(_month_start(today), -(n - 1)) if n > 0 else _month_start(today), today + timedelta(days=1), m.group(0))
    if m := re.search(rf"(?:近|最近|过去){NUM}天", text):
        n = _num(m.group(1))
        return out(today - timedelta(days=n - 1), today + timedelta(days=1), m.group(0))
    if m := re.search(rf"(?:近|最近|过去){NUM}周", text):
        n = _num(m.group(1))
        return out(today - timedelta(days=7 * n - 1), today + timedelta(days=1), m.group(0))
    if m := re.search(rf"(?:近|最近|过去){NUM}年", text):
        n = _num(m.group(1))
        return out(date(today.year - n + 1, 1, 1), today + timedelta(days=1), m.group(0))
    return None


@traced('skills.metrics.timeparse.normalize_time_range', '归一化业务时间区间')
def normalize_time_range(value, as_of: date) -> dict[str, str] | None:
    """Accept {"start","end"} from the model or a text expression; validate ISO dates."""
    if not value:
        return None
    if isinstance(value, str):
        return parse_time_range(value, as_of)
    if isinstance(value, dict) and value.get("start") and value.get("end"):
        start, end = date.fromisoformat(str(value["start"])[:10]), date.fromisoformat(str(value["end"])[:10])
        if end <= start:
            raise ValueError(f"time_range end {end} not after start {start}")
        return {"start": start.isoformat(), "end": end.isoformat(), "label": str(value.get("label") or f"{start}至{end}")}
    raise ValueError(f"unsupported time_range {value!r}")

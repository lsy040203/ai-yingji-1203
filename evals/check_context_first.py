#!/usr/bin/env python3
"""Supplemental live HTTP conversation checks; separate from the frozen v1 benchmark."""
import json
from pathlib import Path
import uuid

from evalkit.common import AgentClient


SCENARIOS = {
    "切换话题": [
        ("帮我查那个企业的隐患数量", "clarify", "new_request"),
        ("全市超期报警一共有多少条？", "simple_sql", "new_request"),
    ],
    "连续补充": [
        ("帮我查那个企业的隐患数量", "clarify", "new_request"),
        ("今年的", "clarify", "clarification_reply"),
        ("企业121", "simple_sql", "clarification_reply"),
        ("那去年呢？", "simple_sql", "follow_up"),
    ],
    "替换待澄清问题": [
        ("帮我查那个企业的隐患数量", "clarify", "new_request"),
        ("换个问题，那个作业有多少条超期报警？", "clarify", "new_request"),
        ("算了，全市企业一共有多少家？", "simple_sql", "new_request"),
    ],
    "普通追问": [
        ("江都区有多少条隐患？", "simple_sql", "new_request"),
        ("那高邮呢？", "simple_sql", "follow_up"),
    ],
    "范围外天气": [("明天扬州天气怎么样？", "unsupported", "new_request")],
    "范围外写作": [("帮我写一份公司年会的主持词。", "unsupported", "new_request")],
    "范围外视频": [("帮我把这份安全培训海报做成一分钟的视频。", "unsupported", "new_request")],
    "双指标": [("全市企业总数和隐患总数分别是多少？", "complex", "new_request")],
    "总数与子集": [("今年隐患一共有多少条，其中重大隐患有多少条？", "complex", "new_request")],
}


def main():
    out = Path(__file__).resolve().parents[1] / "artifacts/context-first" / ("live-" + uuid.uuid4().hex[:8])
    out.mkdir(parents=True)
    client, checks = AgentClient(), []
    for name, turns in SCENARIOS.items():
        sid = "context-check-" + uuid.uuid4().hex
        for index, (question, mode, relation) in enumerate(turns, 1):
            record = client.ask(question, session_id=sid, run_id="ctx-" + uuid.uuid4().hex, timeout=180)
            response = record.get("response") or {}
            front = response.get("frontdoor") or {}
            errors = []
            for field, actual, expected in (
                ("mode", front.get("mode"), mode),
                ("conversation_relation", front.get("conversation_relation"), relation),
                ("question", response.get("question"), question),
                ("need_clarify", front.get("need_clarify"), mode == "clarify"),
                ("status", response.get("status"), "clarify" if mode in ("clarify", "unsupported") else "succeeded"),
            ):
                if actual != expected:
                    errors.append({"field": field, "actual": actual, "expected": expected})
            if mode in ("clarify", "unsupported") and response.get("results"):
                errors.append({"field": "results", "expected": []})
            if name in ("双指标", "总数与子集"):
                tasks = response.get("results") or []
                if len(tasks) != 2:
                    errors.append({"field": "results", "expected_task_count": 2, "actual": len(tasks)})
                if name == "总数与子集":
                    for task in tasks:
                        if "今年" not in task.get("task_question", ""):
                            errors.append({"field": "task_question", "missing_condition": "今年"})
            if name == "连续补充" and index in (2, 3, 4):
                required = ["今年" if index in (2, 3) else "去年"]
                if index in (3, 4):
                    required.append("企业121")
                for term in required:
                    if term not in (response.get("effective_question") or ""):
                        errors.append({"field": "effective_question", "missing_condition": term})
            check = {"scenario": name, "turn": index, "question": question, "passed": not errors,
                     "frontdoor": front, "status": response.get("status"),
                     "effective_question": response.get("effective_question"), "errors": errors,
                     "answer": response.get("answer"), "run_id": response.get("run_id")}
            checks.append(check)
            with (out / "runs.jsonl").open("a") as f:
                f.write(json.dumps({"scenario": name, "turn": index, **record}, ensure_ascii=False) + "\n")
            print(json.dumps(check, ensure_ascii=False), flush=True)
    report = {"passed": sum(c["passed"] for c in checks), "total": len(checks), "checks": checks}
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"REPORT {out / 'report.json'}", flush=True)
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

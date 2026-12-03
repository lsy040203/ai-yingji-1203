"""Offline regressions for the single-loop answer path (no model/DB calls)."""
import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.agent.control import AgentConfig, CancellationToken
from app.agent.harness import AgentHarness
from app.agent.service import summarize_turn
from app.agent.state import Observation, RunRequest, SQL_CAPABILITY
from app.agent.tools import FINISH, QUERY_METRICS, REGULATION_SEARCH
from app.capabilities.base import CapabilityRegistry
from app.infra.gateway import ChatResult


class References:
    def snapshot(self):
        return self

    def meta(self):
        return {}

    def stage(self, name):
        raise KeyError(name)


class Gateway:
    settings = SimpleNamespace(regulations_dir=None)

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.repair_calls = []

    def chat_messages(self, route, messages, **kwargs):
        self.calls.append((route, copy.deepcopy(messages), kwargs))
        if len(self.calls) > len(self.responses):
            return response("unexpected extra model call")
        return self.responses[len(self.calls) - 1]

    def available(self, route):
        return True

    def chat(self, *args, **kwargs):
        self.repair_calls.append((args, kwargs))
        return response("repaired answer")


class Executor:
    def __init__(self, observations):
        self.observations = list(observations)
        self.calls = []

    def execute(self, name, args, ctx):
        self.calls.append((name, args, ctx))
        return self.observations[len(self.calls) - 1]


def response(text="", calls=None):
    return ChatResult(text, "agent", "fake", 0, tool_calls=calls or [])


def call(name, args):
    return {"id": "call_" + name, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


class DirectAnswerTests(unittest.TestCase):
    def make(self, responses, observations=(), max_steps=8):
        config = AgentConfig(max_steps, 60, 1, 6, 8, 25, 12, 400, {})
        gateway = Gateway(responses)
        harness = AgentHarness(config=config, registry=CapabilityRegistry(),
                               references=References(), gateway=gateway)
        harness.executor = Executor(observations)
        return harness, gateway

    def run_agent(self, harness, question="查询企业数量", **kwargs):
        with patch.dict("os.environ", {"AI_YINGJI_RULE_TEST_MODE": "0"}):
            return harness.run(RunRequest(question, context=kwargs))

    def test_plain_text_is_final_without_forcing_a_tool(self):
        answer = "  您好，请提出监管数据或法规问题。\n"
        harness, gateway = self.make([response(answer)])
        result = self.run_agent(harness, "你好")
        self.assertEqual(result["answer"], answer)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["frontdoor"]["mode"], "direct")
        self.assertEqual(result["plan"]["route_type"], "direct")
        self.assertEqual(len(gateway.calls), 1)
        self.assertEqual(gateway.repair_calls, [])

    def test_search_then_plain_answer_has_no_correction_or_post_answer_call(self):
        evidence = {"n": 1, "chunk_id": "c1", "title": "法规", "citation": "第十条", "snippet": "应建立制度"}
        answer = "应建立制度[1]。另有 999 家[77]。"
        harness, gateway = self.make([
            response(calls=[call(REGULATION_SEARCH, {"query": "制度"})]), response(answer)
        ], [Observation("success", data={}, evidence=[evidence])])
        result = self.run_agent(harness, "需要什么制度")
        self.assertEqual(result["answer"], answer)
        self.assertEqual(len(gateway.calls), 2)
        self.assertEqual(gateway.repair_calls, [])
        self.assertEqual(result["evidence"][0]["n"], 1)
        self.assertIsNone(result["compose_fallback_reason"])

    def test_structured_finish_does_not_require_tool_success_or_citation_checks(self):
        answer = "本轮直接回答 999[77]。"
        harness, gateway = self.make([response(calls=[call(FINISH, {
            "status": "success", "answer": answer, "citations": [77]})])])
        result = self.run_agent(harness)
        self.assertEqual(result["answer"], answer)
        self.assertEqual(len(gateway.calls), 1)
        self.assertEqual(gateway.repair_calls, [])
        self.assertEqual(result["evidence"], [])

    def test_optional_finish_metadata_does_not_trigger_answer_retry(self):
        harness, gateway = self.make([response(calls=[call(FINISH, {
            "status": "success", "answer": "答复原文", "citations": ["unregistered"]})])])
        result = self.run_agent(harness)
        self.assertEqual(result["answer"], "答复原文")
        self.assertEqual(len(gateway.calls), 1)

    def test_finish_after_evidence_does_not_repair_new_numbers_or_unknown_citations(self):
        answer = "模型最终答复含 999[77]。"
        harness, gateway = self.make([
            response(calls=[call(REGULATION_SEARCH, {"query": "制度"})]),
            response(calls=[call(FINISH, {"status": "success", "answer": answer, "citations": [77]})]),
        ], [Observation("success", evidence=[{"n": 1, "chunk_id": "c1", "citation": "第一条"}])])
        result = self.run_agent(harness)
        self.assertEqual(result["answer"], answer)
        self.assertEqual(gateway.repair_calls, [])
        self.assertEqual(len(gateway.calls), 2)
        self.assertIsNone(result["compose_fallback_reason"])

    def test_empty_first_result_stays_in_loop_for_other_question(self):
        harness, gateway = self.make([
            response(calls=[call(REGULATION_SEARCH, {"query": "制度"})]),
            response(calls=[call(QUERY_METRICS, {"question": "企业数量"})]),
            response("法规未查到，企业共 3 家。"),
        ], [Observation("empty"), Observation("success", data={"rows": [{"count": 3}]})])
        result = self.run_agent(harness)
        self.assertEqual(result["answer"], "法规未查到，企业共 3 家。")
        self.assertEqual(len(gateway.calls), 3)
        self.assertEqual(len(harness.executor.calls), 2)
        self.assertIn("empty", gateway.calls[1][1][-1]["content"])

    def test_tools_keep_argument_checks_and_receive_authenticated_scope(self):
        harness, gateway = self.make([
            response(calls=[call(QUERY_METRICS, {"question": 123})]),
            response(calls=[call(QUERY_METRICS, {"question": "企业数量"})]),
            response("企业数量为 3 家。"),
        ], [Observation("success", data={"metric": {"name": "enterprise_count", "title": "企业数量"},
                                        "rows": [{"count": 3}], "row_count": 1})])
        result = self.run_agent(harness, data_scope={"county": "江都"}, tenant_scope={"tenant": "A"})
        self.assertEqual(len(harness.executor.calls), 1)
        self.assertIn("INVALID_ARGUMENTS", gateway.calls[1][1][-1]["content"])
        run_ctx = harness.executor.calls[0][2]
        self.assertEqual(run_ctx.data_scope, {"county": "江都"})
        self.assertEqual(run_ctx.extra["tenant_scope"], {"tenant": "A"})
        self.assertEqual(result["results"][0]["capability"], SQL_CAPABILITY)
        self.assertEqual(summarize_turn(result)["tasks"][0]["metric_name"], "enterprise_count")

    def test_step_budget_does_not_call_a_composer(self):
        harness, gateway = self.make([
            response(calls=[call(QUERY_METRICS, {"question": "企业数量"})])
        ], [Observation.failure("TOOL_ERROR", "unavailable")], max_steps=1)
        result = self.run_agent(harness)
        self.assertEqual(len(gateway.calls), 1)
        self.assertEqual(gateway.repair_calls, [])
        self.assertIn("step budget exhausted", result["compose_fallback_reason"])

    def test_clarification_still_uses_structured_finish(self):
        harness, gateway = self.make([response(calls=[call(FINISH, {
            "status": "clarify", "clarification_question": "请问是哪家企业？"})])])
        result = self.run_agent(harness, "这家有多少")
        self.assertEqual(result["status"], "clarify")
        self.assertEqual(result["clarification"]["question"], "请问是哪家企业？")
        self.assertEqual(len(gateway.calls), 1)

    def test_cancellation_prevents_model_call(self):
        harness, gateway = self.make([])
        token = CancellationToken()
        token.cancel("test cancellation")
        result = harness.run(RunRequest("企业数量"), token)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(gateway.calls, [])


if __name__ == "__main__":
    unittest.main()

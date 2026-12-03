"""Model gateway: route each pipeline step to its own model.

Callers name a route ("intent", "compose", ...), never a model. The gateway
resolves the model chain, applies the route timeout, tries fallbacks once each
and reports every attempt through the optional `emit` callback as an
`llm.called` trace event. When every model fails it raises LLMError and the
required-stage caller fails; only final polishing may use its checked template.
"""
from __future__ import annotations

from app.observability.runtime import traced

import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import yaml

from .llm import LLMClient, LLMError
from .model_policy import model_deadline, model_cancel_token, check_cancel
from .settings import ROOT, Settings, get_settings

Emit = Callable[..., None]
CONFIG_PATH = ROOT / "config/models.yaml"


@dataclass
class Route:
    name: str
    provider: str
    models: list[str]
    timeout_s: float
    temperature: float


@dataclass
class ChatResult:
    text: str
    route: str
    model: str
    latency_ms: int
    usage: dict[str, int] = field(default_factory=dict)
    fallback_used: bool = False
    model_attempt_id: str | None = None
    # OpenAI-compatible tool calls, kept in the same shape the next request needs:
    # [{"id": ..., "type": "function", "function": {"name": ..., "arguments": "<json>"}}]
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    finish_reason: str | None = None


class ModelGateway:
    @traced('infra.gateway.ModelGateway.__init__', '加载模型路由配置')
    def __init__(self, config_path: Path | None = None, settings: Settings | None = None):
        self.settings = settings or get_settings()
        config = yaml.safe_load((config_path or CONFIG_PATH).read_text(encoding="utf-8"))
        self.version = config.get("version", "")
        self.providers: dict[str, dict] = config["providers"]
        self.routes: dict[str, Route] = {}
        for name, spec in config["routes"].items():
            primary = os.getenv(f"LLM_ROUTE_{name.upper()}") or spec["model"]
            chain = [primary] + [m for m in spec.get("fallback", []) if m != primary]
            self.routes[name] = Route(name, spec["provider"], chain, float(spec.get("timeout_s", 20)), float(spec.get("temperature", 0)))
        self._provider_credentials = {}
        for name, provider in self.providers.items():
            base = self.settings.llm_base_url if provider['base_url_env'] == 'OPENAI_API_BASE' else os.getenv(provider['base_url_env'], '')
            key = self.settings.llm_api_key if provider['api_key_env'] == 'OPENAI_API_KEY' else os.getenv(provider['api_key_env'], '')
            self._provider_credentials[name] = (base, key)
        self._clients: dict[str, Any] = {}
        self._embedder = LLMClient(self.settings)

    # ------------------------------------------------------------------ status
    @traced('infra.gateway.ModelGateway.available', '检查模型路由配置')
    def available(self, route: str) -> bool:
        if self.settings.offline or route not in self.routes:
            return False
        base, key = self._provider_credentials[self.routes[route].provider]
        return bool(base and key)

    def describe(self) -> dict[str, Any]:
        return {"version": self.version,
                "routes": {n: {"models": r.models, "timeout_s": r.timeout_s, "temperature":r.temperature, "provider":r.provider, "available": self.available(n)} for n, r in self.routes.items()}}

    # ------------------------------------------------------------------ calls
    def _observe(self, emit, event, **payload):
        if emit is None: return
        try: emit(event, **payload)
        except Exception:
            # Diagnostic failure must not enter the model retry path.
            self.observation_errors = getattr(self, 'observation_errors', 0) + 1

    def _client(self, provider_name: str):
        if provider_name not in self._clients:
            from openai import OpenAI
            base, key = self._provider_credentials[provider_name]
            self._clients[provider_name] = OpenAI(base_url=base.rstrip("/"), api_key=key, max_retries=0)
        return self._clients[provider_name]

    @traced('infra.gateway.ModelGateway.chat', '调用路由对话模型')
    def chat(self, route: str, system: str, user: str, *, json_mode: bool = False,
             timeout_s: float | None = None, emit: Emit | None = None) -> ChatResult:
        return self.chat_messages(
            route,
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            json_mode=json_mode, timeout_s=timeout_s, emit=emit)

    @staticmethod
    def _normalize_tool_calls(message: Any) -> list[dict[str, Any]]:
        """Keep tool calls in the exact shape the following request must send back."""
        calls: list[dict[str, Any]] = []
        for tool in getattr(message, "tool_calls", None) or []:
            function = getattr(tool, "function", None)
            arguments = getattr(function, "arguments", None) if function is not None else None
            if isinstance(arguments, (dict, list)):
                arguments = json.dumps(arguments, ensure_ascii=False)
            calls.append({
                "id": getattr(tool, "id", None) or uuid.uuid4().hex,
                "type": getattr(tool, "type", None) or "function",
                "function": {"name": getattr(function, "name", None) or "",
                             "arguments": arguments if isinstance(arguments, str) else "{}"},
            })
        return calls

    @traced('infra.gateway.ModelGateway.chat_messages', '调用带工具声明的路由对话模型')
    def chat_messages(self, route: str, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None = None,
                      tool_choice: str | None = "auto", json_mode: bool = False,
                      timeout_s: float | None = None, emit: Emit | None = None) -> ChatResult:
        """One chat completion over a full message transcript, with optional tool declarations."""
        if not self.available(route):
            raise LLMError(f"route '{route}' unavailable (model not configured or offline mode)")
        r = self.routes[route]
        timeout = min(r.timeout_s, timeout_s) if timeout_s is not None else r.timeout_s
        deadline = time.monotonic() + max(0, timeout)
        if model_deadline.get() is not None:
            deadline = min(deadline, model_deadline.get())
        errors = []
        previous_model_attempt_id = None
        for i, model in enumerate(r.models):
            check_cancel()
            started = time.monotonic()
            timeout = deadline - started
            if timeout <= 0:
                errors.append("budget_exhausted")
                self._observe(emit, 'llm.budget.exhausted', route=route,
                              previous_model_attempt_id=previous_model_attempt_id,
                              requested_model=model, budget_before_s=max(0, timeout), budget_after_s=0)
                break
            attempt_id = uuid.uuid4().hex
            started_at = time.time()
            attempt = {'attempt_id': attempt_id, 'model_attempt_id': attempt_id, 'started_at': started_at, 'retry': i,
                       'backend': r.provider, 'budget_s': timeout, 'budget_before_s': timeout,
                       'previous_model_attempt_id':previous_model_attempt_id,
                       'switch_reason':'initial' if previous_model_attempt_id is None else 'previous_model_call_failed'}
            kwargs: dict[str, Any] = {"model": model, "temperature": r.temperature, "timeout": timeout,
                                      "messages": messages}
            if tools:
                kwargs["tools"] = tools
                kwargs["tool_choice"] = tool_choice or "auto"
            if json_mode:
                kwargs["response_format"] = {"type": "json_object"}
            if emit:
                self._observe(emit, 'llm.attempt.started', route=route, model=model, requested_model=model, actual_model=None,
                     _diagnostic_body={'request': kwargs}, **attempt)
            try:
                resp = self._client(r.provider).chat.completions.create(**kwargs)
                message = resp.choices[0].message
                usage = resp.usage.model_dump() if getattr(resp, "usage", None) else {}
                tool_calls = self._normalize_tool_calls(message)
                result = ChatResult(message.content or "", route, model,
                                    int((time.monotonic() - started) * 1000),
                                    {k: usage.get(k) for k in ("prompt_tokens", "completion_tokens")}, i > 0, attempt_id,
                                    tool_calls=tool_calls,
                                    finish_reason=getattr(resp.choices[0], "finish_reason", None))
                if emit:
                    self._observe(emit, "llm.called", route=route, model=model, requested_model=model, actual_model=getattr(resp, "model", None),
                         _diagnostic_body={"response": {"content": result.text, "finish_reason": result.finish_reason,
                             "id": getattr(resp, "id", None), "model": getattr(resp, "model", None), "usage": result.usage,
                             "tool_calls": result.tool_calls}}, status="success", latency_ms=result.latency_ms,
                         usage=result.usage, fallback_used=result.fallback_used, ended_at=time.time(),
                         budget_after_s=max(0,deadline-time.monotonic()),
                         adopted=time.monotonic() < deadline and not (model_cancel_token.get() and model_cancel_token.get().cancelled), **attempt)
                return result
            except Exception as exc:
                latency = int((time.monotonic() - started) * 1000)
                errors.append(f"{model}: model_call_failed")
                if emit:
                    self._observe(emit, "llm.called", route=route, model=model, requested_model=model, actual_model=None,
                         _diagnostic_body={"error_type": type(exc).__name__, "response_available": False}, status="failed", latency_ms=latency, error="model_call_failed", ended_at=time.time(), usage={"prompt_tokens":None,"completion_tokens":None}, budget_after_s=max(0,deadline-time.monotonic()), **attempt)
                previous_model_attempt_id = attempt_id
        raise LLMError(f"route '{route}' failed: " + " | ".join(errors))

    @traced('infra.gateway.ModelGateway.chat_json', '调用结构化对话模型')
    def chat_json(self, route: str, system: str, user: str, *, timeout_s: float | None = None,
                  emit: Emit | None = None) -> tuple[dict[str, Any], ChatResult]:
        result = self.chat(route, system, user, json_mode=True, timeout_s=timeout_s, emit=emit)
        try:
            match = re.search(r"\{.*\}", result.text, re.S)
            if not match: raise LLMError(f"route '{route}' returned no JSON")
            parsed = json.loads(match.group(0))
            if not isinstance(parsed, dict): raise LLMError(f"route '{route}' JSON is not an object")
        except (LLMError, json.JSONDecodeError) as exc:
            self._observe(emit, 'llm.output.validated', route=route, model_attempt_id=result.model_attempt_id,
                          semantic_adopted=False, _diagnostic_body={'parse_error_type':type(exc).__name__})
            if isinstance(exc, LLMError): raise
            raise LLMError(f"route '{route}' returned invalid JSON") from exc
        self._observe(emit, 'llm.output.validated', route=route, model_attempt_id=result.model_attempt_id,
                      validation_kind='json_object', validation_passed=True, semantic_adopted=None, _diagnostic_body={'parsed':parsed})
        return parsed, result

    @traced('infra.gateway.ModelGateway.embed', '调用路由向量模型')
    def embed(self, texts: list[str]) -> list[list[float]]:
        return self._embedder.embed(texts)


@lru_cache(maxsize=1)
@traced('infra.gateway.get_gateway', '获取模型网关')
def get_gateway() -> ModelGateway:
    return ModelGateway()

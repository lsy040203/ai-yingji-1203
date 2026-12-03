#!/usr/bin/env python3
"""Verify that every model named in config/models.yaml is usable.

For each gateway route it calls the primary model and each fallback with a
minimal JSON request, then checks the embedding model and its dimension. Only
model availability is tested: failures are reported, not repaired.

Usage:
  .venv/bin/python scripts/check_models.py [--json model_check.json]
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
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import load_dotenv  # noqa: E402
from app.infra.gateway import ModelGateway  # noqa: E402
from app.infra.llm import LLMClient  # noqa: E402
from app.infra.settings import get_settings  # noqa: E402

PROBE_SYSTEM = "你是连通性检查工具。只输出 JSON。"
PROBE_USER = '请只输出 {"ok": true}'


from app.observability.runtime import traced
from app.observability.diagnostic import trusted_model_entry

@trusted_model_entry("model-check")
def check_chat(model: str, base_url: str, api_key: str, timeout_s: float) -> dict:
    from openai import OpenAI

    client = OpenAI(base_url=base_url, api_key=api_key, max_retries=0)
    started = time.monotonic()
    request = dict(model=model,temperature=0,timeout=timeout_s,response_format={"type":"json_object"},
                   messages=[{"role":"system","content":PROBE_SYSTEM},{"role":"user","content":PROBE_USER}])
    from app.infra.model_policy import observed_attempt
    try:
        with observed_attempt('model-check',model,'openai-compatible',timeout_s,request=request) as observation:
            resp = client.chat.completions.create(**request)
            usage = getattr(resp,'usage',None)
            observation['actual_model'] = getattr(resp,'model',None)
            observation['usage'] = {key:getattr(usage,key,None) for key in ('prompt_tokens','completion_tokens','total_tokens')}
            observation['response'] = {'content':resp.choices[0].message.content or '',
                                       'id':getattr(resp,'id',None), 'finish_reason':getattr(resp.choices[0],'finish_reason',None)}
        text = (resp.choices[0].message.content or "").strip()
        return {"model": model, "ok": True, "latency_ms": int((time.monotonic() - started) * 1000), "reply": text[:60]}
    except Exception as exc:  # noqa: BLE001 - report any failure verbatim
        return {"model": model, "ok": False, "latency_ms": int((time.monotonic() - started) * 1000),
                "error": f"{type(exc).__name__}: {exc}"[:300]}


@traced('scripts.check_models.main', '检查模型可用性入口')
def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", default="", help="also write the report to this path")
    args = parser.parse_args()

    import os

    load_dotenv()
    settings = get_settings()
    gateway = ModelGateway(settings=settings)
    report: dict = {"routes": {}, "embedding": {}, "ok": True}

    for name, route in gateway.routes.items():
        provider = gateway.providers[route.provider]
        base_url = os.getenv(provider["base_url_env"], "").rstrip("/")
        api_key = os.getenv(provider["api_key_env"], "")
        print(f"\n[{name}] timeout={route.timeout_s}s chain={route.models}")
        entries = []
        for i, model in enumerate(route.models):
            entry = check_chat(model, base_url, api_key, route.timeout_s)
            entry["role"] = "primary" if i == 0 else "fallback"
            entries.append(entry)
            state = "OK  " if entry["ok"] else "FAIL"
            detail = entry.get("reply") or entry.get("error")
            print(f"  {state} {model:18s} {entry['latency_ms']:6d}ms  {detail}")
        report["routes"][name] = entries
        if not entries[0]["ok"]:
            report["ok"] = False

    print(f"\n[embedding] model={settings.embedding_model} dim={settings.embedding_dimension} "
          f"base={settings.embedding_base_url or '(unset)'}")
    started = time.monotonic()
    try:
        vectors = LLMClient(settings).embed(["重大危险源的辨识和评估有什么要求"])
        dim = len(vectors[0])
        entry = {"model": settings.embedding_model, "ok": dim == settings.embedding_dimension, "dim": dim,
                 "expected_dim": settings.embedding_dimension, "latency_ms": int((time.monotonic() - started) * 1000)}
        print(f"  {'OK  ' if entry['ok'] else 'FAIL'} dim={dim} (expected {settings.embedding_dimension}) "
              f"{entry['latency_ms']}ms")
    except Exception as exc:  # noqa: BLE001
        entry = {"model": settings.embedding_model, "ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
        print(f"  FAIL {entry['error']}")
    report["embedding"] = entry
    report["ok"] = report["ok"] and entry["ok"]

    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nwrote {args.json}")
    print("\nall models usable" if report["ok"] else "\nsome models unusable")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

"""OpenAI-compatible embedding client.

Failures raise LLMError instead of silently returning a
fallback: callers decide how to degrade and record it in the trace.
"""
from __future__ import annotations

from app.observability.runtime import traced

import time

from openai import OpenAI

from .settings import Settings, get_settings


class LLMError(RuntimeError):
    pass


class LLMClient:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self._embed = None

    @traced('infra.llm.LLMClient.embed', '执行向量模型请求')
    def embed(self, texts: list[str]) -> list[list[float]]:
        s = self.settings
        if not (s.embedding_base_url and s.embedding_api_key) or s.offline:
            raise LLMError("embedding model not configured (EMBEDDING_API_BASE / EMBEDDING_API_KEY)")
        if self._embed is None:
            self._embed = OpenAI(base_url=s.embedding_base_url, api_key=s.embedding_api_key, timeout=s.llm_timeout, max_retries=0)
        from .model_policy import model_deadline, model_cancel_token, check_cancel, observed_attempt
        deadline = min(time.monotonic() + s.llm_timeout, model_deadline.get() or float('inf'))
        vectors: list[list[float]] = []
        for i in range(0, len(texts), s.embedding_batch):
            batch = texts[i:i + s.embedding_batch]
            for attempt in range(3):
                check_cancel()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LLMError("embedding budget exhausted")
                try:
                    with observed_attempt("embedding",s.embedding_model,"openai-compatible",remaining,attempt, request={"model":s.embedding_model,"input":batch,"dimensions":s.embedding_dimension,"encoding_format":"float"}) as metadata:
                        resp = self._embed.embeddings.create(model=s.embedding_model, input=batch,
                                                             dimensions=s.embedding_dimension, encoding_format="float", timeout=remaining)
                        metadata['actual_model'] = getattr(resp, 'model', None)
                        metadata['response'] = {'vector_count':len(resp.data),
                                                'dimensions':[len(item.embedding) for item in resp.data]}
                        usage = getattr(resp, 'usage', None)
                        if usage is not None:
                            metadata['usage'] = {k: usage.get(k) if isinstance(usage,dict) else getattr(usage,k,None)
                                                 for k in ('prompt_tokens','completion_tokens','total_tokens')}
                    if time.monotonic() >= deadline:
                        raise LLMError("embedding returned after deadline")
                    vectors.extend(item.embedding for item in sorted(resp.data, key=lambda d: d.index))
                    break
                except Exception as exc:
                    if attempt == 2:
                        raise LLMError(f"embedding failed: {exc}") from exc
                    delay = 1.5 * (attempt + 1)
                    if deadline - time.monotonic() <= delay:
                        raise LLMError("embedding retry budget exhausted") from exc
                    check_cancel()
                    token = model_cancel_token.get()
                    token.wait(delay) if token else time.sleep(delay)
        return vectors

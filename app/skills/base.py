"""Required model decisions, with rules available only in trusted test mode.

Every model result passes the skill validator. Production failures raise LLMError;
the explicitly configured rule test mode preserves deterministic fixture coverage.
"""
from __future__ import annotations

from app.observability.runtime import traced

from typing import Any, Callable, TypeVar
from contextvars import ContextVar
import copy

validation_attempt_id=ContextVar("domain_validation_model_attempt_id",default=None)

def safe_skill_emit(emit,event,**payload):
    try: emit(event,**payload)
    except Exception: pass

from ..infra.gateway import ModelGateway
from ..infra.llm import LLMError
from ..infra.model_policy import rules_enabled
from .metrics.slots import NeedClarification

T = TypeVar("T")


@traced('skills.base.model_or_rule', '模型优先与规则回退')
def model_or_rule(*, gateway: ModelGateway | None, route: str, skill: str, emit: Callable[..., Any],
                  prompt: Callable[[], tuple[str, str]], validate: Callable[[dict[str, Any]], T],
                  rule: Callable[[], T], timeout_s: float | None = None) -> tuple[T, str]:
    """Return (result, decision_source) where decision_source is 'model' or 'rule'."""
    original_emit=emit
    emit=lambda event,**payload:safe_skill_emit(original_emit,event,**payload)
    reason = "model_unavailable"
    if gateway is not None and gateway.available(route):
        try:
            system, user = prompt()
            raw, response = gateway.chat_json(route, system, user, timeout_s=timeout_s, emit=emit)
        except Exception:
            reason = "model_error"
        else:
            raw_snapshot=copy.deepcopy(raw)
            attempt=getattr(response,'model_attempt_id',None)
            marker=validation_attempt_id.set(attempt)
            try:
                result=validate(raw)
                emit('skill.model.validated',skill=skill,route=route,model_attempt_id=attempt,
                     semantic_adopted=True,_diagnostic_body={'raw':raw_snapshot,'validation_status':'passed'})
                return result, "model"
            except NeedClarification as exc:
                emit('skill.model.validated',skill=skill,route=route,model_attempt_id=attempt,
                     status='needs_clarification',semantic_adopted=False,
                     _diagnostic_body={'raw':raw_snapshot,'validation_status':'needs_clarification',
                         'reason':exc.question,'candidates':list(exc.candidates)})
                raise
            except (ValueError, KeyError, TypeError) as exc:
                emit('skill.model.validated',skill=skill,route=route,model_attempt_id=attempt,
                     semantic_adopted=False,_diagnostic_body={'raw':raw_snapshot,'validation_status':'failed',
                         'error_type':type(exc).__name__,'error_details':[arg for arg in exc.args if type(arg) in (str,int,float,bool,type(None))],
                         'field':exc.args[0] if isinstance(exc,KeyError) and exc.args and type(exc.args[0]) is str else None})
                reason = "invalid_model_output"
                if rules_enabled():
                    reason += f": {str(exc)[:200]}"
            finally: validation_attempt_id.reset(marker)
    if not rules_enabled():
        emit("skill.failed", skill=skill, route=route, reason=reason)
        raise LLMError(f"{route}: {reason}") from None
    emit("skill.fallback", skill=skill, route=route, reason=reason)
    return rule(), "rule"

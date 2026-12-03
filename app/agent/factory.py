"""Assemble the single Agent with its skills and capabilities."""
from __future__ import annotations

from app.observability.runtime import traced

import os
from functools import lru_cache

from ..capabilities.base import CapabilityRegistry
from ..capabilities.qa_rag import QARagCapability
from ..capabilities.sql_metrics import SQLMetricsCapability
from ..infra.gateway import get_gateway, ModelGateway
from ..infra.settings import get_settings
from ..infra.model_policy import rules_enabled
from ..rag.service import RegulationService
from ..skills.metrics.skill import BusinessMetricsSkill
from ..skills.references import ReferenceManager
from ..skills.understanding_routing import UnderstandingRoutingSkill
from .composer import Composer
from .control import load_agent_config
from .harness import AgentHarness
from .loop import AgentLoop
from .trace import Sink

ENGINE_ENV = "AGENT_ENGINE"
DEFAULT_ENGINE = "harness"


def engine_name() -> str:
    """`harness` (default) is the single-loop engine; `legacy` keeps the routed loop."""
    value = (os.getenv(ENGINE_ENV) or DEFAULT_ENGINE).strip().lower()
    return value if value in {"harness", "legacy"} else DEFAULT_ENGINE


@traced('agent.factory.build_agent', '装配问答智能体')
def build_agent(trace_sink: Sink | None = None, *, config=None, pin_snapshot=True,
                engine: str | None = None) -> AgentLoop | AgentHarness:
    settings = get_settings.__wrapped__()
    gateway = ModelGateway(settings=settings)
    config = config or load_agent_config.__wrapped__()
    rag = RegulationService(settings=settings, gateway=gateway, load_business_terms=pin_snapshot)
    if pin_snapshot:
        try:
            rag._load()  # Pin one generation only after the service has registered this run.
        except Exception as exc:
            rag._snapshot_error = f"regulation index unavailable at run start: {type(exc).__name__}"
    registry = (CapabilityRegistry()
                .register(SQLMetricsCapability(BusinessMetricsSkill(gateway)))
                .register(QARagCapability(rag)))
    references = ReferenceManager(settings.skills_dir)
    reference_snapshot = references.snapshot() if pin_snapshot else None
    selected = engine or engine_name()
    if selected == "legacy":
        agent: AgentLoop | AgentHarness = AgentLoop(
            config=config, registry=registry, references=references,
            understanding=UnderstandingRoutingSkill(gateway),
            composer=Composer(gateway, max_polish_chars=config.compose_max_chars),
            gateway=gateway, trace_sink=trace_sink)
    else:
        agent = AgentHarness(config=config, registry=registry, references=references,
                             gateway=gateway, trace_sink=trace_sink)
    agent.reference_snapshot = reference_snapshot
    import hashlib, json
    from dataclasses import asdict
    agent.snapshot_meta = {'engine': selected, 'model_policy':{'rule_test_enabled':rules_enabled()}, 'references':reference_snapshot.meta() if reference_snapshot else {'status':'not_pinned'}, 'models': gateway.describe(), 'agent_config': asdict(config),
                           'rag_indexes': dict(rag.index_versions), 'capabilities':registry.describe(),
                           'data_as_of_override': settings.data_as_of or None,
                           'embedding': {'model':settings.embedding_model,'dimension':settings.embedding_dimension,
                                         'endpoint_id':hashlib.sha256(settings.embedding_base_url.encode()).hexdigest()},
                           'rerank': {**rag.rerank_status(),'config':rag.rerank_config,
                                      'endpoint_id':hashlib.sha256(rag._reranker.base_url.encode()).hexdigest()},
                           'vector_enabled':rag.vector_enabled,
                           'providers':{name:{'endpoint_id':hashlib.sha256(base.encode()).hexdigest()}
                                        for name,(base,key) in gateway._provider_credentials.items()}}
    agent.snapshot_meta['version'] = hashlib.sha256(json.dumps(agent.snapshot_meta,sort_keys=True,default=str).encode()).hexdigest()
    agent.live_config = True
    agent.snapshot_factory = lambda config=None: build_agent(trace_sink=trace_sink, config=config,
                                                             engine=selected)
    return agent


@lru_cache(maxsize=1)
@traced('agent.factory.get_agent', '获取智能体实例')
def get_agent() -> AgentLoop | AgentHarness:
    return build_agent()


@traced("agent.factory.build_service", "装配统一问答服务")
def build_service(*, agent=None, trace_sink=None):
    """Shared assembly for every supported question transport."""
    from .service import AgentService
    return AgentService(agent if agent is not None else build_agent(trace_sink=trace_sink,pin_snapshot=False))


@lru_cache(maxsize=1)
@traced("agent.factory.get_service", "获取统一问答服务")
def get_service():
    from .trace_sink import PersistentTraceSink
    return build_service(trace_sink=PersistentTraceSink())

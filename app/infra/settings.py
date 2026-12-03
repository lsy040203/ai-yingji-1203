"""Process-wide settings read from the environment (.env is loaded once)."""
from __future__ import annotations

from app.observability.runtime import traced

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from ..config import load_dotenv

ROOT = Path(__file__).resolve().parents[2]


def _env(name: str, default: str = "", *aliases: str) -> str:
    for key in (name, *aliases):
        value = os.getenv(key)
        if value:
            return value
    return default


@dataclass(frozen=True)
class Settings:
    # Chat model (OpenAI-compatible; DashScope compatible-mode in the current .env)
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_timeout: float
    offline: bool
    # Embeddings
    embedding_base_url: str
    embedding_api_key: str
    embedding_model: str
    embedding_dimension: int
    embedding_batch: int
    # MySQL business database
    mysql_host: str
    mysql_port: int
    mysql_user: str
    mysql_password: str
    mysql_database: str
    mysql_pool_size: int
    sql_timeout_ms: int
    # MySQL operations database (API keys, traces, audit)
    ops_mysql_host: str
    ops_mysql_port: int
    ops_mysql_database: str
    ops_mysql_user: str
    ops_mysql_password: str
    # Regulations knowledge base
    milvus_uri: str
    milvus_token: str
    regulations_collection: str
    regulations_dir: Path
    # Rerank (cross-encoder) after hybrid recall
    rerank_base_url: str
    rerank_api_key: str
    rerank_model: str
    rerank_timeout: float
    # Skills
    skills_dir: Path
    data_as_of: str

    @property
    def llm_configured(self) -> bool:
        return bool(self.llm_base_url and self.llm_api_key) and not self.offline


@lru_cache(maxsize=1)
def _default_rerank_base(llm_base: str) -> str:
    """Rerank 的默认根地址：当前用阿里云百炼时与 OpenAI 兼容地址同源。"""
    if "dashscope.aliyuncs.com" in llm_base:
        return "https://dashscope.aliyuncs.com"
    return ""


@traced('infra.settings.get_settings', '加载环境配置')
def get_settings() -> Settings:
    load_dotenv()
    llm_base = _env("OPENAI_API_BASE", "", "OPENAI_BASE_URL", "MODEL_API_BASE").rstrip("/")
    llm_key = _env("OPENAI_API_KEY", "", "MODEL_API_KEY")
    return Settings(
        llm_base_url=llm_base,
        llm_api_key=llm_key,
        llm_model=_env("LLM_MODEL", "qwen-plus", "MODEL_NAME"),
        llm_timeout=float(_env("LLM_TIMEOUT", "30")),
        offline=_env("AI_YINGJI_OFFLINE").lower() in {"1", "true", "yes"},
        embedding_base_url=_env("EMBEDDING_API_BASE", llm_base).rstrip("/"),
        embedding_api_key=_env("EMBEDDING_API_KEY", llm_key),
        embedding_model=_env("EMBEDDING_MODEL", "text-embedding-v3"),
        embedding_dimension=int(_env("EMBEDDING_DIMENSION", "1024")),
        embedding_batch=int(_env("EMBEDDING_BATCH", "10")),
        mysql_host=_env("SQL_MYSQL_HOST", "127.0.0.1"),
        mysql_port=int(_env("SQL_MYSQL_PORT", "3306")),
        mysql_user=_env("SQL_MYSQL_USER", "yingji_ro"),
        mysql_password=_env("SQL_MYSQL_PASSWORD"),
        mysql_database=_env("SQL_MYSQL_DATABASE", "yingji"),
        mysql_pool_size=int(_env("SQL_POOL_SIZE", "5")),
        sql_timeout_ms=int(_env("SQL_QUERY_TIMEOUT_MS", "5000")),
        ops_mysql_host=_env("OPS_MYSQL_HOST", "127.0.0.1"),
        ops_mysql_port=int(_env("OPS_MYSQL_PORT", "3306")),
        ops_mysql_database=_env("OPS_MYSQL_DATABASE", "yingji_ops"),
        ops_mysql_user=_env("OPS_MYSQL_USER", "yingji_ops_rw"),
        ops_mysql_password=_env("OPS_MYSQL_PASSWORD"),
        milvus_uri=_env("RAG_MILVUS_URI", str(ROOT / "data/milvus/yingji.db")),
        milvus_token=_env("RAG_MILVUS_TOKEN"),
        regulations_collection=_env("RAG_COLLECTION", "regulations_v1"),
        regulations_dir=Path(_env("RAG_DATA_DIR", str(ROOT / "data/regulations"))),
        rerank_base_url=_env("RERANK_API_BASE", _default_rerank_base(llm_base)).rstrip("/"),
        rerank_api_key=_env("RERANK_API_KEY", llm_key),
        rerank_model=_env("RERANK_MODEL"),
        rerank_timeout=float(_env("RERANK_TIMEOUT", "8")),
        skills_dir=Path(_env("SKILLS_DIR", str(ROOT / "skills"))),
        data_as_of=_env("DATA_AS_OF"),
    )

"""
API 认证和授权
支持 API Key、角色管理和权限控制
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:  # pragma: no cover - 只用于类型标注，避免 import 期依赖
    from .ops_store import OpsStore


from app.observability.runtime import traced

class Role(Enum):
    """用户角色"""
    ADMIN = "admin"       # 管理员：全部权限
    DEVELOPER = "developer" # 显式开发者，诊断权限不由服务角色继承
    USER = "user"         # 普通用户：读写权限
    READONLY = "readonly" # 只读用户：仅读权限
    SERVICE = "service"   # 机器调用方：跑 Agent + 读 Trace，不做密钥管理


class Permission(Enum):
    """权限定义"""
    # Agent 相关
    AGENT_RUN = "agent:run"
    AGENT_CANCEL = "agent:cancel"
    AGENT_STATUS = "agent:status"
    # 给一次运行打“有用 / 没用”。这是试用者唯一需要的写操作，只能写
    # 自己租户的 run，所以 readonly / service 也应当有（readonly 也可反馈）。
    AGENT_FEEDBACK = "agent:feedback"

    # SQL 相关
    SQL_QUERY = "sql:query"

    # RAG 相关
    RAG_SEARCH = "rag:search"
    RAG_ANSWER = "rag:answer"

    # 配置相关
    CONFIG_READ = "config:read"
    CONFIG_WRITE = "config:write"

    # 监控相关
    MONITOR_READ = "monitor:read"

    # Trace 相关
    TRACE_READ = "trace:read"
    TRACE_WRITE = "trace:write"

    # 运维相关（只有 admin / service 能管理密钥）
    KEY_MANAGE = "key:manage"


# 角色权限映射
ROLE_PERMISSIONS: dict[Role, set[Permission]] = {
    Role.ADMIN: {
        Permission.AGENT_RUN,
        Permission.AGENT_CANCEL,
        Permission.AGENT_STATUS,
        Permission.AGENT_FEEDBACK,
        Permission.SQL_QUERY,
        Permission.RAG_SEARCH,
        Permission.RAG_ANSWER,
        Permission.CONFIG_READ,
        Permission.CONFIG_WRITE,
        Permission.MONITOR_READ,
        Permission.TRACE_READ,
        Permission.TRACE_WRITE,
        Permission.KEY_MANAGE,
    },
    Role.USER: {
        Permission.AGENT_RUN,
        Permission.AGENT_CANCEL,
        Permission.AGENT_STATUS,
        Permission.AGENT_FEEDBACK,
        Permission.SQL_QUERY,
        Permission.RAG_SEARCH,
        Permission.RAG_ANSWER,
        Permission.CONFIG_READ,
        Permission.MONITOR_READ,
    },
    # 只读用户：可以提问（提问只是读——已注册指标 + 法规检索，业务库账号本身也只读），
    # 不能取消运行、不能改配置、不能管理 Key。
    Role.READONLY: {
        Permission.AGENT_RUN,
        Permission.AGENT_STATUS,
        Permission.AGENT_FEEDBACK,
        Permission.SQL_QUERY,
        Permission.RAG_SEARCH,
        Permission.CONFIG_READ,
        Permission.MONITOR_READ,
    },
    # Machine-to-machine caller: runs the Agent and reads traces, but cannot manage keys.
    Role.SERVICE: {
        Permission.AGENT_RUN,
        Permission.AGENT_CANCEL,
        Permission.AGENT_STATUS,
        Permission.AGENT_FEEDBACK,
        Permission.SQL_QUERY,
        Permission.RAG_SEARCH,
        Permission.RAG_ANSWER,
        Permission.CONFIG_READ,
        Permission.MONITOR_READ,
    },
}
ROLE_PERMISSIONS[Role.DEVELOPER] = ROLE_PERMISSIONS[Role.USER] | {Permission.TRACE_READ, Permission.TRACE_WRITE}


@dataclass
class APIKey:
    """API Key 模型"""
    key_id: str           # Key ID（公开）
    key_secret: str       # Key Secret（哈希存储）
    tenant_id: str        # 租户 ID
    role: Role            # 角色
    description: str      # 描述
    created_at: float     # 创建时间
    expires_at: float | None = None  # 过期时间
    enabled: bool = True  # 是否启用
    # 数据范围：行政区划码或中文名；None = 不限
    county_scope: list[str] | None = None

    def is_expired(self) -> bool:
        """检查是否过期"""
        if self.expires_at is None:
            return False
        return time.time() > self.expires_at

    def is_valid(self) -> bool:
        """检查是否有效"""
        return self.enabled and not self.is_expired()

    def verify_secret(self, secret: str) -> bool:
        """验证密钥"""
        # 使用 HMAC-SHA256 比较
        expected = hashlib.sha256(secret.encode()).hexdigest()
        return hmac.compare_digest(self.key_secret, expected)

    def to_dict(self) -> dict[str, Any]:
        """转换为字典（不包含密钥）"""
        return {
            "key_id": self.key_id,
            "tenant_id": self.tenant_id,
            "role": self.role.value,
            "description": self.description,
            "county_scope": self.county_scope,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "enabled": self.enabled,
            "is_expired": self.is_expired(),
        }


@dataclass
class AuthContext:
    """认证上下文"""
    key_id: str
    tenant_id: str
    role: Role
    permissions: set[Permission]
    # 数据范围：只来自 API Key 记录，绝不取自请求体。None = 不限。
    county_scope: list[str] | None = None

    @traced('app.auth.authcontext.has_permission', '接口权限校验')
    def has_permission(self, permission: Permission) -> bool:
        """检查是否有权限"""
        return permission in self.permissions

    def tenant_filter(self) -> str | None:
        """读运行、Trace、审计、Key 时的租户过滤条件：None 表示不过滤。

        只有 admin 能跨租户读；service 只是数据范围不受限（见 data_scope），读别人的
        运行记录同样不允许。所有按租户读数据的地方都走这里或 can_access_tenant。
        """
        return None if self.role == Role.ADMIN else self.tenant_id

    @traced('app.auth.authcontext.can_access_tenant', '租户访问校验')
    def can_access_tenant(self, tenant_id: str) -> bool:
        """检查是否可以访问指定租户的数据"""
        allowed = self.tenant_filter()
        return allowed is None or allowed == tenant_id

    def data_scope(self) -> dict[str, Any]:
        """SQL Skill 用的数据范围。label 交给 Skill 按码表翻译成中文。"""
        if self.role in (Role.ADMIN, Role.SERVICE) or not self.county_scope:
            return {"unrestricted": True, "label": "不限"}
        return {"unrestricted": False, "counties": list(self.county_scope)}

    def tenant_scope(self) -> list[str]:
        """RAG 检索用的可见范围：公共法规 + 本租户专属条款。"""
        return ["public", self.tenant_id] if self.tenant_id else ["public"]

    def to_dict(self) -> dict[str, Any]:
        """转换为字典"""
        return {
            "key_id": self.key_id,
            "tenant_id": self.tenant_id,
            "role": self.role.value,
            "permissions": [p.value for p in self.permissions],
            "county_scope": self.county_scope,
            "data_scope": self.data_scope(),
        }


class APIKeyStore(Protocol):
    """API Key 的存储后端（Key 持久化到运维库）。"""

    def get(self, key_id: str) -> "APIKey | None": ...
    def put(self, key: "APIKey") -> None: ...
    def revoke(self, key_id: str) -> bool: ...
    def delete(self, key_id: str) -> bool: ...
    def list(self, tenant_id: str | None = None) -> list["APIKey"]: ...


class MemoryAPIKeyStore:
    """进程内存储：仅供显式测试/诊断注入（重启即失效）。"""

    def __init__(self) -> None:
        self._keys: dict[str, APIKey] = {}

    def get(self, key_id: str) -> "APIKey | None":
        return self._keys.get(key_id)

    def put(self, key: "APIKey") -> None:
        self._keys[key.key_id] = key

    def revoke(self, key_id: str) -> bool:
        key = self._keys.get(key_id)
        if key is None:
            return False
        key.enabled = False
        return True

    def delete(self, key_id: str) -> bool:
        return self._keys.pop(key_id, None) is not None

    def list(self, tenant_id: str | None = None) -> list["APIKey"]:
        return [k for k in self._keys.values() if tenant_id is None or k.tenant_id == tenant_id]


class MySQLAPIKeyStore:
    """运维库 `yingji_ops.api_keys` 存储。

    只存 secret 的 sha256，行里不含明文；撤销即时生效（每次认证都读库）。
    """

    COLUMNS = "key_id, secret_hash, tenant_id, role, description, county_scope, created_at, expires_at, enabled"

    def __init__(self, store: "OpsStore | None" = None):
        from .ops_store import OpsStore

        self.store = store or OpsStore()

    @property
    def available(self) -> bool:
        return self.store.available

    @traced('app.auth.mysqlapikeystore.get', '读取持久化密钥')
    def get(self, key_id: str) -> "APIKey | None":
        rows = self.store.execute(f"SELECT {self.COLUMNS} FROM api_keys WHERE key_id = %s", [key_id], fetch=True)
        return self._row(rows[0]) if rows else None

    @traced('app.auth.mysqlapikeystore.put', '写入持久化密钥')
    def put(self, key: "APIKey") -> None:
        self.store.execute(
            "INSERT INTO api_keys (key_id, secret_hash, tenant_id, role, description, county_scope,"
            " created_at, expires_at, enabled) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " ON DUPLICATE KEY UPDATE secret_hash = VALUES(secret_hash), tenant_id = VALUES(tenant_id),"
            " role = VALUES(role), description = VALUES(description), county_scope = VALUES(county_scope),"
            " expires_at = VALUES(expires_at), enabled = VALUES(enabled)",
            [key.key_id, key.key_secret, key.tenant_id, key.role.value, key.description,
             json.dumps(key.county_scope, ensure_ascii=False) if key.county_scope else None,
             key.created_at, key.expires_at, 1 if key.enabled else 0])

    @traced('app.auth.mysqlapikeystore.revoke', '撤销持久化密钥')
    def revoke(self, key_id: str) -> bool:
        return int(self.store.execute("UPDATE api_keys SET enabled = 0 WHERE key_id = %s", [key_id]) or 0) > 0

    @traced('app.auth.mysqlapikeystore.delete', '删除持久化密钥')
    def delete(self, key_id: str) -> bool:
        return int(self.store.execute("DELETE FROM api_keys WHERE key_id = %s", [key_id]) or 0) > 0

    @traced('app.auth.mysqlapikeystore.list', '列出持久化密钥')
    def list(self, tenant_id: str | None = None) -> list["APIKey"]:
        if tenant_id:
            rows = self.store.execute(f"SELECT {self.COLUMNS} FROM api_keys WHERE tenant_id = %s ORDER BY created_at",
                                      [tenant_id], fetch=True)
        else:
            rows = self.store.execute(f"SELECT {self.COLUMNS} FROM api_keys ORDER BY created_at", fetch=True)
        return [self._row(r) for r in rows]

    @staticmethod
    def _row(row: dict[str, Any]) -> "APIKey":
        scope = row.get("county_scope")
        if isinstance(scope, (str, bytes)):
            try:
                scope = json.loads(scope)
            except (json.JSONDecodeError, TypeError):
                scope = None
        return APIKey(key_id=row["key_id"], key_secret=row["secret_hash"], tenant_id=row["tenant_id"],
                      role=Role(str(row["role"])), description=row.get("description") or "",
                      created_at=float(row.get("created_at") or 0),
                      expires_at=float(row["expires_at"]) if row.get("expires_at") is not None else None,
                      enabled=bool(row.get("enabled")), county_scope=list(scope) if scope else None)


class APIKeyManager:
    """API Key 管理器"""

    def __init__(self, store: APIKeyStore | None = None):
        # 默认进程内存储：旧调用方行为不变。
        self._store: APIKeyStore = store or MemoryAPIKeyStore()
        self._keys: dict[str, APIKey] = {}  # 进程内缓存，便于审计与测试断言

    @property
    def store(self) -> APIKeyStore:
        return self._store

    @traced('app.auth.apikeymanager.generate_key', '生成调用密钥')
    def generate_key(
        self,
        tenant_id: str,
        role: Role,
        description: str,
        expires_in_days: int | None = None,
        county_scope: list[str] | None = None,
    ) -> tuple[str, str]:
        """
        生成 API Key

        Returns:
            (key_id, key_secret) - key_id 用于标识，key_secret 需要安全存储
        """
        # 生成 Key ID 和 Secret
        key_id = f"ak_{secrets.token_urlsafe(16)}"
        key_secret = secrets.token_urlsafe(32)

        # 计算过期时间
        expires_at = None
        if expires_in_days:
            expires_at = time.time() + (expires_in_days * 86400)

        # 哈希存储 Secret
        key_secret_hash = hashlib.sha256(key_secret.encode()).hexdigest()

        # 创建 APIKey
        api_key = APIKey(
            key_id=key_id,
            key_secret=key_secret_hash,
            tenant_id=tenant_id,
            role=role,
            description=description,
            created_at=time.time(),
            expires_at=expires_at,
            enabled=True,
            county_scope=list(county_scope) if county_scope else None,
        )

        self._store.put(api_key)
        self._keys[key_id] = api_key

        # 返回原始 secret（仅此一次）
        return key_id, key_secret

    @traced('app.auth.apikeymanager.authenticate', '密钥认证')
    def authenticate(self, key_id: str, key_secret: str) -> AuthContext | None:
        """
        认证 API Key

        Returns:
            AuthContext 如果认证成功，否则 None
        """
        api_key = self._store.get(key_id)
        if not api_key:
            return None

        if not api_key.is_valid():
            return None

        if not api_key.verify_secret(key_secret):
            return None

        self._keys.setdefault(key_id, api_key)

        # 创建认证上下文；数据范围只来自 Key 记录
        return AuthContext(
            key_id=key_id,
            tenant_id=api_key.tenant_id,
            role=api_key.role,
            permissions=ROLE_PERMISSIONS[api_key.role],
            county_scope=api_key.county_scope,
        )

    @traced('app.auth.apikeymanager.revoke', '撤销调用密钥')
    def revoke(self, key_id: str) -> bool:
        """撤销 API Key"""
        if not self._store.revoke(key_id):
            return False
        if key_id in self._keys:
            self._keys[key_id].enabled = False
        return True

    @traced('app.auth.apikeymanager.delete_key', '删除调用密钥')
    def delete_key(self, key_id: str) -> bool:
        """彻底删除（撤销通常就够了；删除用于清理测试/轮换产生的记录）。"""
        self._keys.pop(key_id, None)
        return self._store.delete(key_id)

    @traced('app.auth.apikeymanager.list_keys', '查询调用密钥')
    def list_keys(self, tenant_id: str | None = None) -> list[dict[str, Any]]:
        """列出 API Keys"""
        return [k.to_dict() for k in self._store.list(tenant_id)]

    @traced('app.auth.apikeymanager.get_key', '读取调用密钥')
    def get_key(self, key_id: str) -> APIKey | None:
        """获取 API Key"""
        return self._store.get(key_id)


@traced('app.auth.authenticate_token', '认证请求令牌')
def authenticate_token(authorization: str | None, manager: "APIKeyManager | None" = None) -> AuthContext | None:
    """HTTP 入口：`Authorization: Bearer <key_id>:<key_secret>` -> AuthContext（失败为 None）。"""
    parsed = extract_api_key(authorization)
    if parsed is None:
        return None
    return (manager or get_key_manager()).authenticate(*parsed)


@lru_cache(maxsize=1)
@traced('app.auth.get_key_manager', '初始化密钥管理器')
def get_key_manager() -> APIKeyManager:
    """正式入口始终使用持久化 Key；每次操作重新连接，故障恢复无需清缓存。"""
    return APIKeyManager(MySQLAPIKeyStore())


def extract_api_key(authorization: str | None) -> tuple[str, str] | None:
    """
    从 Authorization header 提取 API Key

    格式: "Bearer <key_id>:<key_secret>"

    Returns:
        (key_id, key_secret) 或 None
    """
    if not authorization:
        return None

    if not authorization.startswith("Bearer "):
        return None

    token = authorization[7:].strip()

    if ":" not in token:
        return None

    key_id, key_secret = token.split(":", 1)
    return key_id.strip(), key_secret.strip()

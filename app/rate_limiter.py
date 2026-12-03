"""
API 限流
支持按租户、接口和时间窗口限流
"""
from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass
from threading import Lock
from typing import Any


from app.observability.runtime import traced

@dataclass
class RateLimitRule:
    """限流规则"""
    max_requests: int   # 最大请求数
    window_seconds: int  # 时间窗口（秒）

    def __repr__(self) -> str:
        return f"{self.max_requests} req/{self.window_seconds}s"


@dataclass
class RateLimitBucket:
    """限流桶（滑动窗口）"""
    rule: RateLimitRule
    requests: list[float]  # 请求时间戳列表

    def __init__(self, rule: RateLimitRule):
        self.rule = rule
        self.requests = []

    def is_allowed(self, now: float) -> bool:
        """
        检查是否允许请求

        使用滑动窗口算法：
        1. 清理过期请求
        2. 检查当前窗口内请求数
        """
        # 清理过期请求
        cutoff = now - self.rule.window_seconds
        self.requests = [ts for ts in self.requests if ts > cutoff]

        # 检查是否超限
        if len(self.requests) >= self.rule.max_requests:
            return False

        # 记录新请求
        self.requests.append(now)
        return True

    def get_remaining(self, now: float) -> int:
        """获取剩余配额"""
        cutoff = now - self.rule.window_seconds
        valid_requests = [ts for ts in self.requests if ts > cutoff]
        return max(0, self.rule.max_requests - len(valid_requests))

    def get_reset_time(self, now: float) -> float:
        """获取重置时间（最早请求过期时间）"""
        cutoff = now - self.rule.window_seconds
        valid_requests = [ts for ts in self.requests if ts > cutoff]

        if not valid_requests:
            return now

        # 返回最早请求的过期时间
        earliest = min(valid_requests)
        return earliest + self.rule.window_seconds


# 预定义限流规则
DEFAULT_RULES = {
    # 按租户限流
    "tenant:default": RateLimitRule(max_requests=100, window_seconds=60),  # 100 req/min
    "tenant:premium": RateLimitRule(max_requests=500, window_seconds=60),  # 500 req/min

    # 按接口限流
    "endpoint:agent_run": RateLimitRule(max_requests=10, window_seconds=60),   # 10 req/min
    "endpoint:rag_search": RateLimitRule(max_requests=50, window_seconds=60),  # 50 req/min
    "endpoint:sql_query": RateLimitRule(max_requests=30, window_seconds=60),   # 30 req/min
}


class RateLimiter:
    """限流器"""

    def __init__(self, rules: dict[str, RateLimitRule] | None = None):
        """
        Args:
            rules: 限流规则字典 {key: RateLimitRule}
        """
        self.rules = rules or DEFAULT_RULES.copy()
        self._buckets: dict[str, RateLimitBucket] = {}
        self._lock = Lock()

    @traced('app.rate_limiter.ratelimiter.check', '滑动窗口限流检查')
    def check(self, key: str, rule_name: str | None = None) -> tuple[bool, dict[str, Any]]:
        """
        检查是否允许请求

        Args:
            key: 限流键（如 tenant_id 或 endpoint）
            rule_name: 规则名称（如 "tenant:default"）

        Returns:
            (allowed, info) - allowed 为 True 表示允许，info 包含限流信息
        """
        if rule_name is None:
            rule_name = f"tenant:{key}"

        rule = self.rules.get(rule_name)
        if rule is None:
            # 没有规则，允许通过
            return True, {"allowed": True, "rule": None}

        now = time.time()

        with self._lock:
            # 获取或创建桶
            bucket_key = f"{rule_name}:{key}"
            if bucket_key not in self._buckets:
                self._buckets[bucket_key] = RateLimitBucket(rule)

            bucket = self._buckets[bucket_key]

            # 检查是否允许
            allowed = bucket.is_allowed(now)

            # 返回限流信息
            info = {
                "allowed": allowed,
                "rule": str(rule),
                "remaining": bucket.get_remaining(now),
                "reset_at": bucket.get_reset_time(now),
                "reset_in": int(bucket.get_reset_time(now) - now),
            }

            return allowed, info

    def get_status(self, key: str, rule_name: str | None = None) -> dict[str, Any]:
        """获取限流状态（不消耗配额）"""
        if rule_name is None:
            rule_name = f"tenant:{key}"

        rule = self.rules.get(rule_name)
        if rule is None:
            return {"rule": None, "status": "no_limit"}

        now = time.time()

        with self._lock:
            bucket_key = f"{rule_name}:{key}"
            if bucket_key not in self._buckets:
                return {
                    "rule": str(rule),
                    "remaining": rule.max_requests,
                    "reset_at": now + rule.window_seconds,
                }

            bucket = self._buckets[bucket_key]

            return {
                "rule": str(rule),
                "remaining": bucket.get_remaining(now),
                "reset_at": bucket.get_reset_time(now),
                "reset_in": int(bucket.get_reset_time(now) - now),
            }

    def add_rule(self, rule_name: str, max_requests: int, window_seconds: int) -> None:
        """添加限流规则"""
        self.rules[rule_name] = RateLimitRule(max_requests, window_seconds)

    def remove_rule(self, rule_name: str) -> bool:
        """移除限流规则"""
        if rule_name in self.rules:
            del self.rules[rule_name]
            # 清理相关的桶
            with self._lock:
                keys_to_remove = [k for k in self._buckets if k.startswith(f"{rule_name}:")]
                for key in keys_to_remove:
                    del self._buckets[key]
            return True
        return False

    def reset(self, key: str, rule_name: str | None = None) -> bool:
        """重置限流计数"""
        if rule_name is None:
            rule_name = f"tenant:{key}"

        bucket_key = f"{rule_name}:{key}"

        with self._lock:
            if bucket_key in self._buckets:
                del self._buckets[bucket_key]
                return True
            return False

    def get_all_status(self) -> dict[str, Any]:
        """获取所有限流状态"""
        with self._lock:
            now = time.time()
            status = {}

            for bucket_key, bucket in self._buckets.items():
                # 清理过期请求
                cutoff = now - bucket.rule.window_seconds
                valid_requests = [ts for ts in bucket.requests if ts > cutoff]

                if valid_requests:  # 只返回有活跃请求的桶
                    status[bucket_key] = {
                        "rule": str(bucket.rule),
                        "remaining": bucket.get_remaining(now),
                        "reset_at": bucket.get_reset_time(now),
                        "current_requests": len(valid_requests),
                    }

            return {
                "total_buckets": len(self._buckets),
                "active_buckets": len(status),
                "buckets": status,
            }

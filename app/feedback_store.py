"""User feedback on an Agent run.

试用运行期间只能靠人读日志判断答得好不好，所以给每个 run 加一个“有用 / 没用”的
反馈入口：`POST /v1/agent/{run_id}/feedback`。

存储与 Trace 一样落在运维库 `yingji_ops.feedback`（业务库账号仍然只读）：

* 一个 run 只有一条反馈，重复提交按最后一次为准（`uniq_feedback_run` 唯一键 +
  `ON DUPLICATE KEY UPDATE`）。
* `tenant_id` / `key_id` 只由服务端从认证上下文传入，请求体无法指定；已存在的反馈
  属于别的租户时拒绝写入（返回 `False`），接口层据此返回 404，避免探测别人的 run。
* 运维库不可用时 `save()` 返回 `False`、读操作返回空值，绝不抛异常打断回答
  （与 `app.trace_repository` 相同的降级约定）。
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any

from .ops_store import OpsStore, OpsStoreError

LOGGER = logging.getLogger(__name__)

RATINGS = ("useful", "not_useful")
_COMMENT_LIMIT = 1000
_COLUMNS = ("feedback_id", "run_id", "tenant_id", "key_id", "rating", "comment", "ts")

_INSERT = """
    INSERT INTO feedback (run_id, tenant_id, key_id, rating, comment, ts)
    VALUES (%s, %s, %s, %s, %s, %s)
    ON DUPLICATE KEY UPDATE
        tenant_id = VALUES(tenant_id), key_id = VALUES(key_id), rating = VALUES(rating),
        comment = VALUES(comment), ts = VALUES(ts)
"""


from app.observability.runtime import traced

@dataclass
class Feedback:
    """一条反馈记录（`feedback_id` 由数据库自增，读出来才有值）。"""
    run_id: str
    tenant_id: str
    key_id: str | None
    rating: str
    comment: str | None
    ts: float
    feedback_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items()}


def _clip(value: Any, limit: int) -> str | None:
    if value in (None, ""):
        return None
    return str(value)[:limit]


class FeedbackStore:
    """`yingji_ops.feedback` 的读写；构造不会因为运维库不可用而失败。"""

    def __init__(self, store: OpsStore | None = None):
        self.store = store if store is not None else OpsStore()
        self._lock = threading.Lock()
        self._writes_ok = 0
        self._writes_failed = 0

    # ------------------------------------------------------------------ state
    @property
    def available(self) -> bool:
        return bool(getattr(self.store, "available", False))

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"available": self.available, "database": getattr(self.store, "database", ""),
                    "writes_ok": self._writes_ok, "writes_failed": self._writes_failed}

    # ---------------------------------------------------------------- writing
    @traced('app.feedback_store.feedbackstore.owner', '查询反馈归属')
    def owner(self, run_id: str) -> str | None:
        """已存在反馈所属的租户；没有反馈或读不到时返回 `None`。"""
        rows = self._fetch("SELECT tenant_id FROM feedback WHERE run_id = %s LIMIT 1", (_clip(run_id, 64),))
        return None if not rows else str(rows[0].get("tenant_id") or "")

    @traced('app.feedback_store.feedbackstore.save', '保存用户反馈')
    def save(self, run_id: str, tenant_id: str, key_id: str | None, rating: str,
             comment: str | None = None, ts: float | None = None) -> bool:
        """写一条反馈（同一 run 覆盖上一条）。失败返回 `False`，不抛异常。"""
        if rating not in RATINGS:
            raise ValueError(f"rating must be one of {RATINGS}, got {rating!r}")
        run_id = str(run_id or "").strip()
        if not run_id:
            raise ValueError("run_id is required")
        existing = self.owner(run_id)
        if existing is not None and existing != str(tenant_id or ""):
            self._note_failure(f"反馈写入被拒绝：run {run_id} 的反馈属于其他租户")
            return False
        params = (run_id[:64], _clip(tenant_id, 64) or "", _clip(key_id, 64), rating,
                  _clip(comment, _COMMENT_LIMIT), float(ts if ts is not None else time.time()))
        try:
            self.store.execute(_INSERT, params)
        except OpsStoreError as exc:
            self._note_failure(f"反馈写入失败（降级，不影响回答）: {exc}")
            return False
        except Exception as exc:  # noqa: BLE001 - 反馈失败绝不影响主流程
            self._note_failure(f"反馈写入异常（降级）: {type(exc).__name__}: {exc}")
            return False
        with self._lock:
            self._writes_ok += 1
        return True

    # ---------------------------------------------------------------- reading
    @traced('app.feedback_store.feedbackstore.get', '读取用户反馈')
    def get(self, run_id: str) -> Feedback | None:
        rows = self._fetch(f"SELECT {', '.join(_COLUMNS)} FROM feedback WHERE run_id = %s LIMIT 1",
                           (_clip(run_id, 64),))
        return _to_feedback(rows[0]) if rows else None

    @traced('app.feedback_store.feedbackstore.list', '分页查询用户反馈')
    def list(self, since: float | None = None, until: float | None = None, tenant_id: str | None = None,
             rating: str | None = None, limit: int = 1000, offset: int = 0) -> list[Feedback]:
        """按时间窗/租户/评分列反馈（周报用），`ts` 正序，读不到返回 `[]`。"""
        query = f"SELECT {', '.join(_COLUMNS)} FROM feedback WHERE 1=1"
        params: list[Any] = []
        if since is not None:
            query += " AND ts >= %s"
            params.append(float(since))
        if until is not None:
            query += " AND ts < %s"
            params.append(float(until))
        if tenant_id:
            query += " AND tenant_id = %s"
            params.append(_clip(tenant_id, 64))
        if rating:
            query += " AND rating = %s"
            params.append(rating)
        query += " ORDER BY ts, feedback_id LIMIT %s OFFSET %s"
        params += [max(1, int(limit)), max(0, int(offset))]
        rows = self._fetch(query, tuple(params))
        return [_to_feedback(row) for row in rows or ()]

    @traced('app.feedback_store.feedbackstore.list_all', '查询全部用户反馈')
    def list_all(self, **kwargs: Any) -> list[Feedback]:
        """分页取完整个时间窗（`list` 的循环封装），避免调用方自己写分页。"""
        page = max(1, int(kwargs.pop("page_size", 1000)))
        out: list[Feedback] = []
        offset = 0
        while True:
            batch = self.list(limit=page, offset=offset, **kwargs)
            out += batch
            if len(batch) < page:
                return out
            offset += page

    @traced('app.feedback_store.feedbackstore.summary', '汇总用户反馈')
    def summary(self, since: float | None = None, until: float | None = None,
                tenant_id: str | None = None) -> dict[str, Any]:
        """好评率口径：`useful` / 全部反馈。"""
        rows = self.list_all(since=since, until=until, tenant_id=tenant_id)
        counts = {rating: 0 for rating in RATINGS}
        for row in rows:
            counts[row.rating] = counts.get(row.rating, 0) + 1
        total = len(rows)
        useful = counts.get("useful", 0)
        return {"total": total, "useful": useful, "not_useful": counts.get("not_useful", 0),
                "useful_rate": round(useful / total, 4) if total else None}

    # --------------------------------------------------------------- retention
    @traced('app.feedback_store.feedbackstore.purge_before', '清理过期用户反馈')
    def purge_before(self, cutoff: float) -> int:
        """删除 `ts < cutoff` 的反馈（保留期），返回删除行数。"""
        try:
            return int(self.store.execute("DELETE FROM feedback WHERE ts < %s", (float(cutoff),)) or 0)
        except Exception as exc:  # noqa: BLE001 - 清理脚本自己决定怎么报错
            self._note_failure(f"反馈清理失败: {type(exc).__name__}: {exc}")
            return 0

    # ---------------------------------------------------------------- internal
    def _fetch(self, sql: str, params: tuple = ()) -> list[dict[str, Any]] | None:
        if not self.available:
            return None
        try:
            return [dict(row) for row in (self.store.execute(sql, params, fetch=True) or ())]
        except OpsStoreError as exc:
            LOGGER.warning("反馈读取失败（降级为空结果）: %s", exc)
            return None
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("反馈读取异常（降级为空结果）: %s: %s", type(exc).__name__, exc)
            return None

    def _note_failure(self, message: str) -> None:
        LOGGER.warning("%s", message)
        with self._lock:
            self._writes_failed += 1


def _to_feedback(row: dict[str, Any]) -> Feedback:
    return Feedback(run_id=str(row.get("run_id") or ""), tenant_id=str(row.get("tenant_id") or ""),
                    key_id=row.get("key_id"), rating=str(row.get("rating") or ""),
                    comment=row.get("comment"), ts=float(row.get("ts") or 0.0),
                    feedback_id=int(row["feedback_id"]) if row.get("feedback_id") is not None else None)


def build_feedback_store() -> FeedbackStore:
    return FeedbackStore()

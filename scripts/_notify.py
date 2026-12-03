#!/usr/bin/env python3
"""告警通知，两个脚本共用一份。

为什么单独抽一个文件：`scripts/check_health.py`（每分钟探活）和
`scripts/check_alerts.py`（5 分钟窗口告警）都要"通知负责人"，而通知渠道本身
（飞书群机器人），以后换成邮件/短信只应该改这一处。
`notify()` 的行为：

* 配了 webhook（参数或 `ALERT_WEBHOOK_URL`）→ POST 飞书自定义机器人文本消息
  `{"msg_type": "text", "content": {"text": ...}}`（官方格式）；
* 没配 webhook，或者 webhook 打不通 → **降级成一行日志**（stderr + logging），
  返回值里写明原因。通知失败绝不影响检查脚本自己的判定与退出码。

飞书机器人返回 HTTP 200 也可能是业务错误（例如 19021 sign match fail、9499 频率限制），
所以 200 之后还要看 body 里的 `code` / `StatusCode`：0（或缺省）才算送达。
只依赖标准库（`urllib.request`），部署机上不需要 `requests`。

Usage（手工验证 webhook 是否可用）:
  ALERT_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/xxx \
      .venv/bin/python scripts/_notify.py --text "试运行告警通道自检"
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
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

LOGGER = logging.getLogger("yingji.notify")

#: 通知渠道配置（飞书群机器人）
WEBHOOK_ENV = "ALERT_WEBHOOK_URL"
DEFAULT_TIMEOUT = 5.0
#: 网络类错误重试次数（飞书偶发 5xx / 连接抖动）；业务错误码不重试
ATTEMPTS = 2
RETRY_DELAY = 1.0

ALERT_PREFIX = "ALERT"


from app.observability.runtime import traced

@dataclass
class NotifyResult:
    """一次通知的结果。`sent=False` 表示只落了日志，`detail` 说明原因。"""
    sent: bool
    channel: str                     # feishu | log
    detail: str = ""
    attempts: int = 0
    raw: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"sent": self.sent, "channel": self.channel, "detail": self.detail,
                "attempts": self.attempts, "raw": self.raw}


def resolve_webhook(webhook: str | None = None) -> str:
    """取 webhook：显式参数优先，其次环境变量 `ALERT_WEBHOOK_URL`（空串视为未配置）。"""
    value = webhook if webhook is not None else os.getenv(WEBHOOK_ENV, "")
    return str(value or "").strip()


def log_line(text: str, *, title: str = "", stream=None) -> str:
    """降级/留痕用的日志行：带本地时间戳，一眼能看出什么时候告的警。"""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    line = f"[{stamp}] [{ALERT_PREFIX}] {f'[{title}] ' if title else ''}{text}"
    print(line, file=stream if stream is not None else sys.stderr, flush=True)
    LOGGER.warning("%s", line)
    return line


@traced('scripts._notify.post_feishu', '调用飞书告警接口')
def post_feishu(webhook: str, text: str, timeout: float = DEFAULT_TIMEOUT) -> tuple[bool, str, dict]:
    """POST 一条飞书文本消息。返回 `(ok, detail, body)`，从不抛异常。"""
    payload = json.dumps({"msg_type": "text", "content": {"text": text}}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        webhook, data=payload, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"})
    body: dict = {}
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            status = int(getattr(response, "status", 0) or 0)
    except urllib.error.HTTPError as exc:           # 4xx/5xx：webhook 地址或权限问题
        detail = f"HTTP {exc.code}: {exc.read()[:200].decode('utf-8', errors='replace')}"
        return False, detail, body
    except Exception as exc:                         # noqa: BLE001 - 网络错误一律降级
        return False, f"{type(exc).__name__}: {exc}", body
    try:
        parsed = json.loads(raw or "{}")
        body = parsed if isinstance(parsed, dict) else {"body": parsed}
    except json.JSONDecodeError:
        body = {"body": raw[:200]}
    # 飞书自定义机器人：{"code":0,"msg":"success"}；部分网关用 StatusCode
    code = body.get("code", body.get("StatusCode"))
    if status >= 400:
        return False, f"HTTP {status}: {raw[:200]}", body
    if code not in (0, None):
        return False, f"HTTP {status} 业务错误 code={code} msg={body.get('msg') or body.get('StatusMessage')}", body
    return True, f"HTTP {status} code={code if code is not None else 0}", body


@traced('scripts._notify.notify', '发送告警通知')
def notify(text: str, *, title: str = "", webhook: str | None = None,
           timeout: float = DEFAULT_TIMEOUT, stream=None) -> NotifyResult:
    """把 `text` 发给负责人；没配 webhook 或发送失败时降级为日志行。

    Args:
        text: 告警正文（脚本已经写好中文，包含指标、阈值和实测值）。
        title: 可选前缀，例如“探活失败”“5 分钟窗口告警”。
        webhook: 覆盖 `ALERT_WEBHOOK_URL`（测试用）。
        stream: 日志降级写到哪个流（缺省 stderr）。

    Returns:
        `NotifyResult`；调用方只看 `sent` / `channel`，不改自己的退出码语义。
    """
    message = f"[{title}] {text}" if title else text
    url = resolve_webhook(webhook)
    if not url:
        line = log_line(message, stream=stream)
        return NotifyResult(False, "log", f"未配置 {WEBHOOK_ENV}，只写了日志行", 0, {"line": line})

    last = ""
    for attempt in range(1, ATTEMPTS + 1):
        ok, detail, body = post_feishu(url, message, timeout)
        if ok:
            LOGGER.info("告警已发飞书: %s", message[:120])
            return NotifyResult(True, "feishu", detail, attempt, body)
        last = detail
        if attempt < ATTEMPTS:
            time.sleep(RETRY_DELAY)
    # 渠道坏了但检查结果仍然有效：留日志行，返回值说明原因
    line = log_line(f"{message}（飞书发送失败，降级为日志：{last}）", stream=stream)
    return NotifyResult(False, "log", last, ATTEMPTS, {"line": line})


@traced('scripts._notify.main', '告警通知入口')
def main() -> int:
    parser = argparse.ArgumentParser(description="告警通知自检（飞书群机器人 / 日志降级）")
    parser.add_argument("--text", default="AI 应急问答 Agent 告警通道自检", help="要发送的正文")
    parser.add_argument("--title", default="通知自检")
    parser.add_argument("--webhook", default=None, help=f"覆盖 {WEBHOOK_ENV}")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--json", action="store_true", help="以 JSON 打印结果")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    result = notify(args.text, title=args.title, webhook=args.webhook, timeout=args.timeout)
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False))
    else:
        print(f"channel={result.channel} sent={result.sent} attempts={result.attempts} detail={result.detail}")
    return 0 if result.sent else 1


if __name__ == "__main__":
    sys.exit(main())

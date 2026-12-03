#!/usr/bin/env python3
"""探活脚本（`/health` 每分钟探活，失败通知负责人）。

探两个接口，理由不同：

* `GET /health`：公开接口，只证明 HTTP 进程还在。手动杀进程后 1 分钟内恢复，看的就是它——
  托管进程（launchd `KeepAlive` / systemd `Restart`）拉起后这个接口先恢复。
* `GET /v1/status`：会真的构建 Agent、读 `config/`、报模型与检索库状态，能发现"进程活着但
  能力坏了"（模型配置写错、Milvus 文件缺失）。它需要鉴权，所以：

  - 给了 key（`--key` 或 `HEALTH_API_KEY`）并且返回 200 → 记下模型/检索摘要；
  - 没给 key，或返回 401/403 → **算"进程活着，只是不接受这次凭证"**，如实标注，
    不当成宕机（否则部署机没配探活 key 时会一直误报）。
  - `--require-models` 才会因为模型不可用而判失败（试运行期间模型走备用链路是正常的）。

判定：同一轮里连续 `--retries` 次（默认 3 次，间隔 `--interval` 秒）都拉不起来才告警，
避开托管进程重启的那几秒抖动。告警走 `scripts/_notify.py`：配了 `ALERT_WEBHOOK_URL`
就发飞书，没配就落一行日志。

Usage:
  .venv/bin/python scripts/check_health.py                                  # 本机 8000 端口
  .venv/bin/python scripts/check_health.py --url http://127.0.0.1:8099 --once
  HEALTH_API_KEY=ak_xxx:secret .venv/bin/python scripts/check_health.py --require-models
  ALERT_WEBHOOK_URL=https://open.feishu.cn/... .venv/bin/python scripts/check_health.py

退出码：0 正常；1 探活失败（已尝试通知）；2 参数/用法错误。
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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts._notify import notify  # noqa: E402

LOGGER = logging.getLogger("yingji.health")
DEFAULT_URL = "http://127.0.0.1:8000"
KEY_ENV = "HEALTH_API_KEY"


from app.observability.runtime import traced

def _get(url: str, timeout: float, key: str = "") -> dict:
    """GET 一个 URL。返回 `{"status": int|None, "body": ..., "error": str|None, "ms": int}`。

    连接失败不抛异常：探活脚本要把"连不上"当成一种结果写进报告。
    """
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    started = time.monotonic()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            status = int(getattr(response, "status", 0) or 0)
    except urllib.error.HTTPError as exc:      # 401/403 等：服务在，但要如实记状态码
        body = exc.read().decode("utf-8", errors="replace")
        return {"status": int(exc.code), "body": _json_or_text(body), "error": None,
                "ms": int((time.monotonic() - started) * 1000)}
    except Exception as exc:                    # noqa: BLE001 - 连不上/超时/畸形响应
        return {"status": None, "body": None, "error": f"{type(exc).__name__}: {exc}",
                "ms": int((time.monotonic() - started) * 1000)}
    return {"status": status, "body": _json_or_text(raw), "error": None,
            "ms": int((time.monotonic() - started) * 1000)}


def _json_or_text(raw: str):
    try:
        return json.loads(raw or "{}")
    except json.JSONDecodeError:
        return raw[:500]


@traced('scripts.check_health.probe_once', '执行服务探活')
def probe_once(base_url: str, *, timeout: float, key: str = "") -> dict:
    """探一轮：先 `/health`，再 `/v1/status`。返回结构化结果（不改退出码）。"""
    base = base_url.rstrip("/")
    health = _get(f"{base}/health", timeout, key)
    alive = health.get("status") == 200 and (
        not isinstance(health.get("body"), dict) or health["body"].get("status") == "ok")
    report: dict = {"base_url": base, "alive": alive, "health": health}

    status = _get(f"{base}/v1/status", timeout, key)
    report["status"] = status
    code = status.get("status")
    body = status.get("body") if isinstance(status.get("body"), dict) else {}
    if code == 200:
        report["status_note"] = "ok"
        models = (body.get("models") or {}).get("routes") or {}
        unavailable = sorted(name for name, info in models.items() if not (info or {}).get("available"))
        report["models"] = {"routes": sorted(models), "unavailable": unavailable}
        rag = body.get("rag") or {}
        report["rag"] = {"chunks": rag.get("chunks"), "collection": rag.get("collection"),
                         "milvus_error": rag.get("milvus_error")}
        if unavailable:
            report["status_note"] = f"模型路由不可用：{'、'.join(unavailable)}"
    elif code in (401, 403):
        # 进程活着但没带/带错凭证：这是"配置问题"而不是"宕机"，如实标注
        report["status_note"] = f"{code} 未通过鉴权（进程存活；检查 --key / {KEY_ENV}）"
    elif code is None:
        report["status_note"] = f"连不上：{status.get('error')}"
    else:
        report["status_note"] = f"HTTP {code}"
    return report


def healthy(report: dict, *, require_models: bool = False) -> tuple[bool, str]:
    """判定一轮探活是否算正常，同时给出一句话原因（写进日志/告警）。"""
    if not report.get("alive"):
        health = report.get("health") or {}
        detail = health.get("error") or f"HTTP {health.get('status')}"
        return False, f"/health 不可用：{detail}"
    code = (report.get("status") or {}).get("status")
    if code is None:
        return False, f"/v1/status 连不上：{(report.get('status') or {}).get('error')}"
    if code not in (200, 401, 403):
        return False, f"/v1/status 返回 HTTP {code}"
    if require_models and code == 200 and (report.get("models") or {}).get("unavailable"):
        return False, f"模型路由不可用：{'、'.join(report['models']['unavailable'])}"
    return True, f"正常（{report.get('status_note')}）"


@traced('scripts.check_health.main', '检查服务健康入口')
def main() -> int:
    parser = argparse.ArgumentParser(description="AI 应急问答 Agent 探活")
    parser.add_argument("--url", default=os.getenv("HEALTH_URL", DEFAULT_URL), help=f"服务根地址，默认 {DEFAULT_URL}")
    parser.add_argument("--key", default=os.getenv(KEY_ENV, ""), help=f"探活用 API Key（key_id:secret），也读 {KEY_ENV}")
    parser.add_argument("--timeout", type=float, default=5.0, help="单次请求超时（秒）")
    parser.add_argument("--retries", type=int, default=3, help="连续失败几次才告警（默认 3）")
    parser.add_argument("--interval", type=float, default=2.0, help="重试间隔（秒）")
    parser.add_argument("--once", action="store_true", help="只探一次（等同 --retries 1，用于手工排查）")
    parser.add_argument("--require-models", action="store_true", help="模型路由不可用也算失败")
    parser.add_argument("--no-notify", action="store_true", help="只探测不通知（演习/排查用）")
    parser.add_argument("--json", default="", help="把探测结果写到这个路径")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    retries = 1 if args.once else max(1, args.retries)
    attempts: list[dict] = []
    ok, reason = False, "未探测"
    for index in range(1, retries + 1):
        report = probe_once(args.url, timeout=args.timeout, key=args.key)
        ok, reason = healthy(report, require_models=args.require_models)
        report["attempt"] = index
        report["ok"] = ok
        report["reason"] = reason
        attempts.append(report)
        print(f"探活 #{index}/{retries} {args.url} → {'OK' if ok else 'FAIL'}：{reason}"
              f"（/health {report['health'].get('status') or report['health'].get('error')}，"
              f"/v1/status {(report.get('status') or {}).get('status') or (report.get('status') or {}).get('error')}）",
              flush=True)
        if ok:
            break
        if index < retries:
            time.sleep(max(0.0, args.interval))

    result = {"ok": ok, "reason": reason, "attempts": attempts, "checked_at": time.time(),
              "url": args.url, "retries": retries}
    if not ok and not args.no_notify:
        result["notify"] = notify(
            f"AI 应急问答 Agent 探活失败（{retries} 次重试均未通过）：{reason}；"
            f"地址 {args.url}；时间 {time.strftime('%Y-%m-%d %H:%M:%S')}。"
            f"处理建议：launchctl kickstart -k gui/$(id -u)/com.yingji.agent",
            title="探活失败").to_dict()

    if args.json:
        Path(args.json).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"探测结果已写入 {args.json}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

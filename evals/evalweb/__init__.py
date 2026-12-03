"""应急问答系统评测平台 Web 服务（本版无账号、只监听 127.0.0.1）。

模块边界：
  server.py   平台入口：serve 子命令、HTTP 服务启动、日志与信号退出
  store.py    SQLite 平台存储与幂等迁移（environments / batches / jobs / schema_version）
  api.py      平台 API 与页面路由、HTTP 处理器、响应头
  ui.py       页面外壳与导航（与 evals/evalkit/dashboard.py 共用一套设计规范）

平台只调用 evalkit 的公开函数，不复制评测逻辑；不导入被测系统代码；不引入第三方 Web 框架。
"""
from __future__ import annotations

from pathlib import Path

EVAL_WEB_DIR = Path(__file__).resolve().parent
EVAL_ROOT = EVAL_WEB_DIR.parent
PROJECT_ROOT = EVAL_ROOT.parent

PLATFORM_NAME = '应急问答系统评测平台'
PLATFORM_TAGLINE = '仅监听 127.0.0.1 · 本机使用'


def platform_version() -> str:
    """平台版本：取项目根目录 VERSION；读不到时返回 'unknown'。"""
    try:
        text = (PROJECT_ROOT / 'VERSION').read_text(encoding='utf-8').strip()
    except OSError:
        return 'unknown'
    return text or 'unknown'

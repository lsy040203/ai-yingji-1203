#!/usr/bin/env python3
"""评测平台服务入口（本版无账号，只监听 127.0.0.1）。

用法（在项目根目录）：
  python3.12 evals/server.py serve                    # 默认 http://127.0.0.1:8100
  python3.12 evals/server.py serve --port 8101
  EVAL_WEB_HOST / EVAL_WEB_PORT / EVAL_WEB_DB         # 在 evals/.env 或环境变量中覆盖默认值

启动时初始化 SQLite 平台存储（幂等迁移），并启动持久化任务队列的后台 worker：
先 recover_on_start()（残留的运行中任务标记为 interrupted，排队任务继续执行），再 start()。
运行日志写到 evals/var/logs/platform.log（含启动地址、请求行、worker 启停、错误）；
收到 SIGINT / SIGTERM 时停止接收新请求、关闭监听端口，并 stop() 任务 worker
（运行中任务标记 interrupted，最多等待 5s 线程退出）后退出。

边界：本版不实现账号与权限；服务强制只监听本机回环地址 127.0.0.1，
不能通过参数监听其他地址（多人使用需在后续版本通过反向代理提供 HTTPS）。
"""
from __future__ import annotations

import argparse
import errno
import logging
import os
import platform
import signal
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from evalkit import common  # noqa: E402
from evalweb import api, jobs, platform_version, store  # noqa: E402

LOG = logging.getLogger('evalweb.server')
LOG_DIR = common.EVAL_ROOT / 'var' / 'logs'
LOG_FILE = LOG_DIR / 'platform.log'
LOOPBACK_HOST = '127.0.0.1'
DEFAULT_PORT = 8100
_LOG_FORMAT = '%(asctime)s %(levelname)s %(name)s: %(message)s'
_LOG_DATE_FORMAT = '%Y-%m-%d %H:%M:%S'
_MAX_LOG_BYTES = 5 * 1024 * 1024
_LOG_BACKUPS = 5


def setup_logging() -> None:
    """运行日志：evals/var/logs/platform.log（滚动）+ stderr。"""
    root = logging.getLogger()
    if getattr(root, '_evalweb_configured', False):
        return
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        LOG_DIR.chmod(0o700)
    except OSError:
        pass
    formatter = logging.Formatter(_LOG_FORMAT, _LOG_DATE_FORMAT)
    file_handler = RotatingFileHandler(
        LOG_FILE, maxBytes=_MAX_LOG_BYTES, backupCount=_LOG_BACKUPS, encoding='utf-8')
    file_handler.setFormatter(formatter)
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(formatter)
    root.setLevel(logging.INFO)
    root.addHandler(file_handler)
    root.addHandler(stream_handler)
    root._evalweb_configured = True  # noqa: SLF001 - 防止同进程重复添加处理器


def resolve_host(value) -> str:
    """监听地址：本版只允许本机回环地址（默认 127.0.0.1）。"""
    raw = (value or common.setting('EVAL_WEB_HOST', '') or LOOPBACK_HOST).strip()
    if raw in ('', 'localhost', '::1', '[::1]'):
        return LOOPBACK_HOST
    if raw != LOOPBACK_HOST:
        raise SystemExit(
            f'本版平台只监听本机回环地址 127.0.0.1（收到 --host/EVAL_WEB_HOST={raw}）。\n'
            '如需多人访问，请在后续版本通过反向代理提供 HTTPS。')
    return LOOPBACK_HOST


def resolve_port(value) -> int:
    """监听端口：命令行优先，其次 EVAL_WEB_PORT，默认 8100。"""
    raw = value if value is not None else common.setting('EVAL_WEB_PORT', DEFAULT_PORT)
    try:
        port = int(raw)
    except (TypeError, ValueError):
        raise SystemExit(f'端口不是整数：{raw!r}（--port 或 EVAL_WEB_PORT）')
    if not 1 <= port <= 65535:
        raise SystemExit(f'端口超出范围：{port}（应在 1–65535）')
    return port


def serve(args) -> int:
    """启动平台 HTTP 服务，阻塞直到收到 SIGINT / SIGTERM。"""
    setup_logging()
    host = resolve_host(args.host)
    port = resolve_port(args.port)
    version = platform_version()

    LOG.info('平台服务启动：版本 %s，Python %s，进程 %d',
             version, platform.python_version(), os.getpid())
    LOG.info('启动参数：host=%s port=%s', host, port)
    try:
        db_info = store.init_db()
    except Exception:  # noqa: BLE001 - 启动失败要完整记录并给出可读提示
        LOG.exception('平台数据库初始化失败，服务未启动')
        print(f'平台数据库初始化失败，详见日志：{LOG_FILE}', file=sys.stderr)
        return 1

    # 持久化任务队列：先恢复上次残留的运行中任务（排队任务保留），worker 在监听成功后启动。
    try:
        recovery = jobs.recover_on_start()
    except Exception:  # noqa: BLE001 - 恢复失败不阻止平台服务启动，任务会在下次重启时再恢复
        LOG.exception('任务队列重启恢复失败，平台服务继续启动')
        recovery = {'interrupted': 0, 'interrupted_ids': [], 'queued': 0}

    server_info = {
        'host': host,
        'port': port,
        'address': f'{host}:{port}',
        'version': version,
        'db_path': str(db_info['path']),
        'db_label': store.db_path_label(),
        'schema_version': db_info['schema_version'],
        'started_at': common.now_iso(),
    }
    try:
        httpd = api.EvalWebServer((host, port), server_info)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            LOG.error('端口被占用，无法启动：http://%s:%d（用 --port 或 EVAL_WEB_PORT 换端口）', host, port)
        else:
            LOG.exception('无法绑定监听地址：http://%s:%d', host, port)
        return 1

    try:
        worker_started = jobs.start()
    except Exception:  # noqa: BLE001 - worker 启动失败时平台仍提供只读页面与健康检查
        LOG.exception('任务 worker 启动失败，排队任务暂不执行')
        worker_started = False

    LOG.info('开始监听：http://%s:%d（仅本机访问，无账号体系）', host, port)
    LOG.info('平台数据库：%s（schema v%d）', db_info['path'], db_info['schema_version'])
    LOG.info('运行日志：%s', LOG_FILE)
    print(f'评测平台服务已启动：http://{host}:{port}', flush=True)
    print(f'  平台数据库：{db_info["path"]}（schema v{db_info["schema_version"]}）', flush=True)
    print(f'  任务队列：worker {"已启动" if worker_started else "未启动"}，'
          f'排队 {recovery.get("queued", 0)} 个任务，恢复中断任务 {recovery.get("interrupted", 0)} 个', flush=True)
    print(f'  运行日志：{LOG_FILE}', flush=True)
    print('  仅监听 127.0.0.1；按 Ctrl+C 或发送 SIGTERM 停止', flush=True)

    stopping = threading.Event()

    def request_shutdown(signum, _frame):
        if stopping.is_set():
            return
        stopping.set()
        LOG.info('收到信号 %s，正在停止服务（等待当前请求结束）...', signal.Signals(signum).name)
        # shutdown() 需在 serve_forever() 之外的线程调用，否则会死锁。
        threading.Thread(target=httpd.shutdown, name='evalweb-shutdown', daemon=True).start()

    previous_handlers = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            previous_handlers[sig] = signal.signal(sig, request_shutdown)
        except (ValueError, OSError):
            LOG.warning('无法注册信号处理：%s', sig)

    try:
        httpd.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        LOG.info('收到键盘中断，正在停止服务...')
    finally:
        # 优雅退出：运行中任务标记 interrupted，最多等 5s worker 线程退出。
        try:
            stop_info = jobs.stop(timeout=5.0)
            LOG.info('任务 worker 已停止：中断运行中任务 %d 个%s', stop_info['interrupted'],
                     '（worker 线程仍在退出，进程退出后不再保留运行中状态）' if stop_info['thread_alive'] else '')
        except Exception:  # noqa: BLE001 - 停止失败也要继续关闭监听端口
            LOG.exception('停止任务 worker 时出错')
        httpd.server_close()
        for sig, handler in previous_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError, TypeError):
                pass
        LOG.info('服务已停止：http://%s:%d 已释放', host, port)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='evals/server.py',
        description='应急问答系统评测平台服务（本版无账号，只监听 127.0.0.1）')
    subparsers = parser.add_subparsers(dest='command', required=True, metavar='命令')
    serve_parser = subparsers.add_parser('serve', help='启动平台 HTTP 服务')
    serve_parser.add_argument(
        '--host', default=None, metavar='HOST',
        help=f'监听地址（默认 {LOOPBACK_HOST}；本版只允许本机回环地址，可用 EVAL_WEB_HOST 覆盖）')
    serve_parser.add_argument(
        '--port', type=int, default=None, metavar='PORT',
        help=f'监听端口（默认 {DEFAULT_PORT}，可用 EVAL_WEB_PORT 覆盖）')
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == 'serve':
        return serve(args)
    return 2


if __name__ == '__main__':
    raise SystemExit(main())

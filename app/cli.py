from __future__ import annotations

import argparse
import json
import os
import threading

from .api import serve, StorageOwnerExit


from app.observability.runtime import traced

# Process-exit upper bound after fatal fencing, not a business request timeout.
FATAL_EXIT_GRACE_SECONDS = 5.0


def _arm_fatal_exit_guard(timeout: float = FATAL_EXIT_GRACE_SECONDS) -> None:
    # Only the CLI-owned serve process reaches this path. Cooperative cancellation
    # has already fenced writes; a blocked external call must not stall restart in
    # ThreadPoolExecutor's interpreter-exit join indefinitely.
    guard = threading.Timer(timeout, os._exit, args=(1,))
    guard.daemon = True
    guard.start()


@traced('app.cli.main', '命令行入口')
def main() -> None:
    p = argparse.ArgumentParser(description="AI 应急问答 Agent")
    sub = p.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run"); run.add_argument("question"); run.add_argument("--session-id", default=None)
    api = sub.add_parser("serve"); api.add_argument("--host", default="127.0.0.1"); api.add_argument("--port", type=int, default=8000)
    args = p.parse_args()
    if args.command == "run":
        from .agent.factory import get_service
        print(json.dumps(get_service().run_local(args.question, transport="cli", session_id=args.session_id), ensure_ascii=False, indent=2, default=str))
    else:
        try:
            serve(args.host, args.port)
        except StorageOwnerExit:
            _arm_fatal_exit_guard()
            raise


if __name__ == "__main__":
    main()

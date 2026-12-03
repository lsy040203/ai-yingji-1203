"""Fail-open startup and explicit bounded-drain lifecycle.

No domain modules are imported here. This exact module, package bootstrap and
script installation prefix form the recursive collector boundary. Installation
failure is observable independently of business success. No payload is captured.
"""
from __future__ import annotations
import atexit
import os
from pathlib import Path
import sys


class Installer:
    def __init__(self):
        self.monitor = None
        self.state = {'status': 'not_started', 'ready_for_acceptance': False}
        self.attempted = False

    def install(self, *, root=None):
        if self.attempted: return self.monitor
        self.attempted = True
        atexit.register(self._shutdown)
        if os.environ.get('YINGJI_PATH_MONITOR', '1') == '0':
            self.state.update(status='disabled', reason='explicit_opt_out')
            return None
        if sys.version_info[:2] != (3, 12) or not hasattr(sys, 'monitoring'):
            self.state.update(status='unavailable', reason='unsupported_runtime')
            return None
        root = Path(root).resolve() if root else Path(__file__).resolve().parents[2]
        diagnostic = os.environ.get('YINGJI_PATH_DIAGNOSTIC_MANIFEST')
        path = Path(diagnostic).resolve() if diagnostic else root / 'docs/observability/python-manifest.json.gz'
        phase = 'manifest_missing'
        try:
            if not path.is_file(): raise FileNotFoundError
            phase = 'manifest_invalid'
            from app.observability.manifest import load_bundle
            bundle = load_bundle(path, root=root)
            if not diagnostic and bundle['registry']['conflicts']:
                phase = 'manifest_identity_unresolved'
                raise ValueError('unresolved identity baseline')
            phase = 'monitor_install_failed'
            from app.observability.integration import ApplicationMonitor
            monitor = ApplicationMonitor(bundle, diagnostic=bool(diagnostic))
            monitor.__enter__()
            self.monitor = monitor
            monitor.attach_active_entries()
            self.state.update(status='running', reason=None)
            return monitor
        except BaseException as exc:
            self.state.update(status='unavailable', reason=phase, error_type=type(exc).__name__)
            # Never include exception text: source/runtime errors may contain data.
            if self.monitor is not None:
                try: self.monitor.close()
                except BaseException: pass
                self.monitor = None
            if not isinstance(exc, Exception):
                self.state.update(status='interrupted', reason='process_control')
                raise
            return None

    def health(self):
        result = dict(self.state)
        if self.monitor is not None: result.update(self.monitor.health())
        return result

    def drain(self, max_events=None):
        if self.monitor is None:
            return {'schema': 1, 'source_id': None, 'events': [], 'positions': [], 'health': self.health()}
        return self.monitor.drain(max_events)

    def close(self):
        if self.monitor is not None:
            self.monitor.close()
            self.state['status'] = 'closed'

    def _shutdown(self):
        # The diagnostic pipeline attaches a durable consumer. Without it the bounded final
        # batch remains drainable in-process; an explicit diagnostic sink is optional.
        try:
            self.close()
            output = os.environ.get('YINGJI_PATH_DIAGNOSTIC_DIR')
            if output:
                import gzip
                import json
                import tempfile
                folder = Path(output); folder.mkdir(parents=True, exist_ok=True)
                batch = self.drain()
                fd, name = tempfile.mkstemp(prefix='native-' + str(os.getpid()) + '-', suffix='.json.gz', dir=folder)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(gzip.compress(json.dumps(batch, ensure_ascii=False).encode(), mtime=0))
        except BaseException:
            self.state.update(status='flush_failed', reason='shutdown_sink_failure', ready_for_acceptance=False)


_installer = Installer()


def ensure_installed():
    return _installer.install()


def health():
    return _installer.health()


def drain(max_events=None):
    return _installer.drain(max_events)


def close():
    _installer.close()

"""Minimal shared bootstrap for direct scripts and namespace-module entrypoints."""
import sys
from pathlib import Path


def install():
    root = str(Path(__file__).resolve().parents[1])
    added = root not in sys.path
    if added: sys.path.insert(0, root)
    try:
        from app.observability.bootstrap import ensure_installed
        ensure_installed()
    finally:
        if added: sys.path.remove(root)

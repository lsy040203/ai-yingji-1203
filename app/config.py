from __future__ import annotations

from app.observability.runtime import traced

import os
from pathlib import Path


@traced('config.load_dotenv', '加载环境变量文件')
def load_dotenv(path: str | Path | None = None) -> Path | None:
    """Load a minimal dotenv file without overriding process environment.

    This avoids a runtime dependency on python-dotenv while supporting the
    KEY=value syntax used by `.env.example`.
    """
    target = Path(path) if path else Path(__file__).resolve().parents[1] / ".env"
    if not target.is_file():
        return None
    for raw in target.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if not key or key in os.environ:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ[key] = value
    return target

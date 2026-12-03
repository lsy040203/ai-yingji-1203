"""AI 应急问答：单 Agent（Agent Loop + 三个 Skill + 内部法规领域）。"""

# Collector bootstrap only; business modules remain lazily imported.
from app.observability.bootstrap import ensure_installed as _ensure_path_monitor
_ensure_path_monitor()
del _ensure_path_monitor

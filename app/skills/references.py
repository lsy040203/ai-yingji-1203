"""Load skill references from skills/<skill>/ and pin them per Agent Run.

Each skill directory holds SKILL.md plus references/*.md|*.yaml. A snapshot
parses every YAML file once and records a content hash per skill; the Loop takes
one snapshot at run start, so edits to references only affect new runs.
A YAML parse error keeps the previous snapshot in use.

The intent and routing stage directories are one directory
(`understanding-routing/`) with one snapshot key, but the two stages stay
individually attributable:

  * `components` records a content hash per file, so an `intent-rules.yaml` edit
    and a `routing-rules.yaml` edit are still distinguishable;
  * `stage("intent" | "routing")` returns a stage view whose `version` / `hash`
    come from that stage's own rules file — exactly what `IntentResult` and
    `RoutePlan` report.

`reference_path()` + `BUSINESS_TERM_REFERENCES` are the single source for every
reference path used outside this module (the RAG business word list used to
hard-code four relative paths and fail silently).
"""
from __future__ import annotations

from app.observability.runtime import traced

import hashlib
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..infra.settings import get_settings

# skill key -> (directory, YAML 主文件；一个 skill 可以有多个阶段)
SKILLS: dict[str, tuple[str, tuple[str, ...]]] = {
    "understanding-routing": ("understanding-routing", ("intent-rules", "routing-rules")),
    "metrics": ("business-metrics", ("metrics",)),
}

# 阶段名 -> (skill 键, 该阶段的规则文件相对路径)。IntentResult / RoutePlan 按阶段归因用。
STAGES: dict[str, tuple[str, str]] = {
    "intent": ("understanding-routing", "references/intent-rules.yaml"),
    "routing": ("understanding-routing", "references/routing-rules.yaml"),
}

# 业务口径词表的来源（RAG 的法规拒答判定用）：(skill 键, 相对路径)。
# 路径只在这里出现一次，app/rag/service.py 不再写死字符串。
BUSINESS_TERM_REFERENCES: tuple[tuple[str, str], ...] = (
    ("metrics", "references/metrics.yaml"),
    ("metrics", "references/codes.yaml"),
    ("understanding-routing", "references/intent-rules.yaml"),
    ("understanding-routing", "references/routing-rules.yaml"),
)


def reference_path(skill: str, relative: str, root: Path | None = None) -> Path:
    """把 (skill 键, 相对路径) 解析成磁盘路径：references 路径的唯一来源。"""
    return (root or get_settings().skills_dir) / SKILLS[skill][0] / relative


@dataclass(frozen=True)
class SkillReference:
    skill: str
    directory: str
    version: str                  # 主规则文件版本；多阶段时用 "+" 连接（阶段版本见 versions）
    hash: str                     # 整个目录内容的 hash
    docs: dict[str, str]          # relative path -> markdown text
    data: dict[str, Any]          # yaml stem -> parsed content
    components: dict[str, str]    # relative path -> 单文件 hash（per-file 归因）
    versions: dict[str, str]      # yaml stem -> 该文件的 version

    def yaml(self, stem: str) -> Any:
        return self.data[stem]

    def meta(self) -> dict[str, Any]:
        return {"skill": self.directory, "version": self.version, "reference_hash": self.hash,
                "components": dict(self.components)}


@dataclass(frozen=True)
class StageReference:
    """合并 Skill 目录里的一个阶段：version / hash 取该阶段自己的规则文件。"""

    skill: str                    # 所属 skill 键
    directory: str
    stem: str                     # 该阶段的规则文件 stem
    version: str
    hash: str
    docs: dict[str, str]
    data: dict[str, Any]

    def yaml(self, stem: str) -> Any:
        return self.data[stem]

    def meta(self) -> dict[str, str]:
        return {"skill": self.directory, "stage": self.stem, "version": self.version, "reference_hash": self.hash}


@dataclass(frozen=True)
class ReferenceSnapshot:
    skills: dict[str, SkillReference]

    def __getitem__(self, key: str) -> SkillReference:
        return self.skills[key]

    def stage(self, name: str) -> StageReference:
        """按阶段取视图（`intent` / `routing`）：版本与 hash 归因到该阶段的规则文件。"""
        try:
            key, relative = STAGES[name]
        except KeyError:
            raise KeyError(f"unknown stage {name!r}; known stages: {sorted(STAGES)}") from None
        ref = self.skills[key]
        stem = Path(relative).stem
        return StageReference(skill=key, directory=ref.directory, stem=stem, version=ref.versions[stem],
                              hash=ref.components[relative], docs=ref.docs, data=ref.data)

    def meta(self) -> dict[str, dict[str, Any]]:
        return {k: v.meta() for k, v in self.skills.items()}


@traced('skills.references._load_skill', '加载技能参考资料')
def _load_skill(key: str, directory: Path, primaries: tuple[str, ...]) -> SkillReference:
    files = sorted(p for p in directory.rglob("*") if p.is_file() and p.suffix in (".md", ".yaml", ".yml"))
    digest = hashlib.sha256()
    docs, data, components = {}, {}, {}
    for path in files:
        rel = str(path.relative_to(directory))
        text = path.read_text(encoding="utf-8")
        digest.update(rel.encode() + b"\0" + text.encode() + b"\0")
        components[rel] = hashlib.sha256(text.encode()).hexdigest()[:16]
        if path.suffix == ".md":
            docs[rel] = text
        else:
            data[path.stem] = yaml.safe_load(text) or {}
    versions = {stem: str(data.get(stem, {}).get("version", "unversioned")) for stem in primaries}
    return SkillReference(key, directory.name, "+".join(versions[stem] for stem in primaries),
                          digest.hexdigest()[:16], docs, data, components, versions)


class ReferenceManager:
    def __init__(self, root: Path | None = None):
        self.root = root or get_settings().skills_dir
        self._lock = threading.Lock()
        self._snapshot: ReferenceSnapshot | None = None
        self._stamp: tuple | None = None
        self.last_error: str | None = None

    def _current_stamp(self) -> tuple:
        return tuple(sorted((str(p), p.stat().st_mtime_ns) for p in self.root.rglob("*") if p.is_file()))

    @traced('skills.references.ReferenceManager.snapshot', '固定技能参考快照')
    def snapshot(self) -> ReferenceSnapshot:
        """Return the current snapshot, reloading only when files changed."""
        with self._lock:
            stamp = self._current_stamp()
            if self._snapshot is not None and stamp == self._stamp:
                return self._snapshot
            try:
                skills = {key: _load_skill(key, self.root / directory, primaries)
                          for key, (directory, primaries) in SKILLS.items()}
            except (yaml.YAMLError, OSError) as exc:
                self.last_error = f"reference reload failed, keeping previous snapshot: {exc}"
                if self._snapshot is None:
                    raise
                return self._snapshot
            self._snapshot, self._stamp, self.last_error = ReferenceSnapshot(skills), stamp, None
            return self._snapshot

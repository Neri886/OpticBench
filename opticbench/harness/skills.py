"""Open Markdown SKILL.md manager with progressive disclosure, trigger matching, and hot reload."""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


_FRONTMATTER_RE = re.compile(r"^---\s*\r?\n(.*?)\r?\n---\s*\r?\n(.*)$", re.DOTALL)
_SAFE_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,48}$")


@dataclass
class SkillSpec:
    name: str
    description: str
    body: str
    triggers: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    enabled: bool = True
    source: str = "file"  # "file" | "plugin"
    path: str | None = None
    plugin_id: str | None = None

    def to_summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "triggers": list(self.triggers),
            "tools": list(self.tools),
            "enabled": self.enabled,
            "source": self.source,
            "path": self.path,
            "plugin_id": self.plugin_id,
            "body_chars": len(self.body),
        }

    def to_detail(self) -> dict[str, Any]:
        d = self.to_summary()
        d["body"] = self.body
        return d


def _parse_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    """Minimal dependency-free YAML-subset frontmatter parser for SKILL.md."""
    m = _FRONTMATTER_RE.match(raw.lstrip("\ufeff"))
    if not m:
        return {}, raw.strip()
    fm_text, body = m.group(1), m.group(2).strip()
    meta: dict[str, Any] = {}
    cur_list_key: str | None = None
    for line in fm_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and cur_list_key:
            meta.setdefault(cur_list_key, []).append(stripped[2:].strip().strip("'\""))
            continue
        cur_list_key = None
        if ":" not in stripped:
            continue
        k, v = stripped.split(":", 1)
        k = k.strip()
        v = v.strip()
        if not v:
            cur_list_key = k
            meta[k] = []
        elif v.startswith("[") and v.endswith("]"):
            inner = v[1:-1].strip()
            meta[k] = [x.strip().strip("'\"") for x in inner.split(",") if x.strip()] if inner else []
        elif v.lower() in ("true", "false"):
            meta[k] = v.lower() == "true"
        else:
            meta[k] = v.strip("'\"")
    return meta, body


def _render_skill_md(
    name: str,
    description: str,
    body: str,
    triggers: list[str] | None = None,
    tools: list[str] | None = None,
) -> str:
    trig_str = ", ".join(f'"{t}"' for t in (triggers or []))
    tool_str = ", ".join(f'"{t}"' for t in (tools or []))
    lines = [
        "---",
        f"name: {name}",
        f"description: {description}",
        f"triggers: [{trig_str}]",
        f"tools: [{tool_str}]",
        "---",
        "",
        body.strip(),
        "",
    ]
    return "\n".join(lines)


class SkillManager:
    """Discovers `skills/*/SKILL.md` and runtime plugin skills with progressive disclosure."""

    def __init__(self, skills_dir: Path, state_file: Path):
        self.skills_dir = skills_dir.resolve()
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = state_file.resolve()
        self._lock = threading.RLock()
        self._file_skills: dict[str, SkillSpec] = {}
        self._runtime_skills: dict[str, SkillSpec] = {}
        self._disabled_names: set[str] = set()
        self._load_state()
        self.reload()

    def _load_state(self) -> None:
        if not self.state_file.exists():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            self._disabled_names = set(data.get("disabled_skills") or [])
        except Exception:
            self._disabled_names = set()

    def _save_state(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, Any] = {}
        if self.state_file.exists():
            try:
                data = json.loads(self.state_file.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        data["disabled_skills"] = sorted(self._disabled_names)
        self.state_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def reload(self) -> list[dict[str, Any]]:
        with self._lock:
            loaded: dict[str, SkillSpec] = {}
            for skill_md in sorted(self.skills_dir.glob("*/SKILL.md")):
                try:
                    raw = skill_md.read_text(encoding="utf-8")
                    meta, body = _parse_frontmatter(raw)
                    name = str(meta.get("name") or skill_md.parent.name).strip().lower()
                    desc = str(meta.get("description") or f"Optical Skill: {name}").strip()
                    triggers = meta.get("triggers") or []
                    if isinstance(triggers, str):
                        triggers = [x.strip() for x in triggers.split(",") if x.strip()]
                    tools = meta.get("tools") or []
                    if isinstance(tools, str):
                        tools = [x.strip() for x in tools.split(",") if x.strip()]
                    enabled_default = bool(meta.get("enabled", True))
                    enabled = enabled_default and (name not in self._disabled_names)
                    loaded[name] = SkillSpec(
                        name=name,
                        description=desc,
                        body=body,
                        triggers=[str(t) for t in triggers],
                        tools=[str(t) for t in tools],
                        enabled=enabled,
                        source="file",
                        path=str(skill_md),
                    )
                except Exception:
                    continue
            self._file_skills = loaded
            return self.list_skills()

    def register_runtime_skill(
        self,
        *,
        name: str,
        description: str,
        body: str,
        triggers: list[str],
        tools: list[str],
        plugin_id: str,
    ) -> None:
        with self._lock:
            key = name.strip().lower()
            self._runtime_skills[key] = SkillSpec(
                name=key,
                description=description,
                body=body,
                triggers=triggers,
                tools=tools,
                enabled=key not in self._disabled_names,
                source="plugin",
                plugin_id=plugin_id,
            )

    def unregister_runtime_skill(self, name: str) -> None:
        with self._lock:
            self._runtime_skills.pop(name.strip().lower(), None)

    def _all_map(self) -> dict[str, SkillSpec]:
        merged = dict(self._runtime_skills)
        merged.update(self._file_skills)
        return merged

    def list_skills(self) -> list[dict[str, Any]]:
        with self._lock:
            return [s.to_summary() for s in sorted(self._all_map().values(), key=lambda x: x.name)]

    def get_skill(self, name: str) -> SkillSpec | None:
        with self._lock:
            return self._all_map().get(name.strip().lower())

    def toggle_skill(self, name: str, enabled: bool) -> dict[str, Any]:
        with self._lock:
            key = name.strip().lower()
            spec = self._all_map().get(key)
            if spec is None:
                raise KeyError(f"未找到 Skill: {name}")
            spec.enabled = enabled
            if enabled:
                self._disabled_names.discard(key)
            else:
                self._disabled_names.add(key)
            self._save_state()
            return spec.to_summary()

    def create_or_update_skill(
        self,
        *,
        name: str,
        description: str,
        body: str,
        triggers: list[str] | None = None,
        tools: list[str] | None = None,
    ) -> dict[str, Any]:
        clean_name = re.sub(r"[^a-z0-9_-]+", "-", name.strip().lower()).strip("-")
        if not _SAFE_SKILL_NAME_RE.match(clean_name):
            raise ValueError("Skill 名称仅支持小写字母、数字、连字符和下划线（长度 2-49）")
        if not description.strip():
            raise ValueError("Skill 描述不能为空")
        if not body.strip():
            raise ValueError("Skill 正文内容不能为空")

        folder = self.skills_dir / clean_name
        folder.mkdir(parents=True, exist_ok=True)
        md_path = folder / "SKILL.md"
        md_path.write_text(
            _render_skill_md(clean_name, description.strip(), body.strip(), triggers, tools),
            encoding="utf-8",
        )
        with self._lock:
            self._disabled_names.discard(clean_name)
            self._save_state()
        self.reload()
        spec = self.get_skill(clean_name)
        assert spec is not None
        return spec.to_detail()

    def delete_skill(self, name: str) -> bool:
        key = name.strip().lower()
        folder = self.skills_dir / key
        md_path = folder / "SKILL.md"
        if md_path.exists():
            md_path.unlink()
            try:
                folder.rmdir()
            except OSError:
                pass
            with self._lock:
                self._disabled_names.discard(key)
                self._save_state()
            self.reload()
            return True
        return False

    def match_skills(self, user_message: str, max_active: int = 2) -> list[SkillSpec]:
        """Match explicit `/skill-name` mentions first, then trigger keywords."""
        msg_l = (user_message or "").lower()
        with self._lock:
            enabled = [s for s in self._all_map().values() if s.enabled]

        matched: list[SkillSpec] = []
        # 1. Explicit `/name` invocation
        for s in enabled:
            if f"/{s.name}" in msg_l:
                matched.append(s)

        # 2. Keyword triggers
        for s in enabled:
            if s in matched:
                continue
            for trig in s.triggers:
                t = trig.strip().lower()
                if t and t in msg_l:
                    matched.append(s)
                    break
            if len(matched) >= max_active:
                break
        return matched[:max_active]

    def build_prompt_catalog(self) -> str:
        """Compact progressive-disclosure Skill index injected into the system prompt."""
        with self._lock:
            enabled = [s for s in sorted(self._all_map().values(), key=lambda x: x.name) if s.enabled]
        if not enabled:
            return ""
        lines = [
            "## 可用技能（Skills，按需通过 `read_skill` 读取完整流程或自动激活）",
        ]
        for s in enabled:
            trig = f"（触发词: {', '.join(s.triggers[:4])}）" if s.triggers else ""
            lines.append(f"- `{s.name}`: {s.description}{trig}")
        return "\n".join(lines)

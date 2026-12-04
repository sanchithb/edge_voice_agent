"""Versioned response templates with source IDs."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from edgecall.config import PROJECT_ROOT

DEFAULT_TEMPLATES = PROJECT_ROOT / "data" / "templates.json"


@dataclass(frozen=True)
class Template:
    template_id: str
    version: str
    kind: str
    text: str
    sources: tuple[str, ...]

    @property
    def ref(self) -> str:
        return f"{self.template_id}@{self.version}"


class TemplateStore:
    def __init__(self, path: str | Path = DEFAULT_TEMPLATES):
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        self.template_set = raw["template_set"]
        self.sources = raw["sources"]
        self._templates = {
            template_id: Template(template_id, spec["version"], spec["kind"], spec["text"], tuple(spec["sources"]))
            for template_id, spec in raw["templates"].items()
        }
        for template in self._templates.values():
            missing = [s for s in template.sources if s not in self.sources]
            if missing:
                raise ValueError(f"{template.template_id} cites unknown sources {missing}")

    def get(self, template_id: str) -> Template:
        return self._templates[template_id]

    def all(self) -> list[Template]:
        return list(self._templates.values())

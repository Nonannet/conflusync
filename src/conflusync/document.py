"""Local Markdown documents with a YAML front matter header.

Example::

    ---
    title: Deployment Guide
    confluence:
      page_id: "123456"
      space: DEV
      parent_id: "123000"
      version: 14
    ---
    # Deployment Guide
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_FRONT_MATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_CONFLICT_RE = re.compile(r"^(<{7}|>{7})( |$)", re.MULTILINE)


class DocumentError(Exception):
    pass


@dataclass
class Document:
    meta: dict[str, Any] = field(default_factory=dict)
    body: str = ""

    # -- convenience accessors ---------------------------------------------
    @property
    def confluence(self) -> dict[str, Any]:
        section = self.meta.get("confluence")
        if section is None:
            section = self.meta["confluence"] = {}
        if not isinstance(section, dict):
            raise DocumentError("front matter key 'confluence' must be a mapping")
        return section

    @property
    def is_managed(self) -> bool:
        return isinstance(self.meta.get("confluence"), dict)

    @property
    def page_id(self) -> str | None:
        section = self.meta.get("confluence")
        value = section.get("page_id") if isinstance(section, dict) else None
        return str(value) if value not in (None, "") else None

    @property
    def title(self) -> str | None:
        value = self.meta.get("title")
        return str(value) if value is not None else None

    @title.setter
    def title(self, value: str) -> None:
        self.meta["title"] = value

    def has_conflict_markers(self) -> bool:
        return bool(_CONFLICT_RE.search(self.body))


def parse(text: str) -> Document:
    text = text.lstrip("\ufeff")
    match = _FRONT_MATTER_RE.match(text)
    if not match:
        return Document({}, text)
    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        raise DocumentError(f"invalid YAML front matter: {exc}") from exc
    if not isinstance(meta, dict):
        raise DocumentError("YAML front matter must be a mapping")
    body = text[match.end() :]
    return Document(meta, body.lstrip("\r\n"))


def dump(doc: Document) -> str:
    if not doc.meta:
        return doc.body
    header = yaml.safe_dump(doc.meta, sort_keys=False, allow_unicode=True, width=1000)
    body = doc.body if doc.body.endswith("\n") or not doc.body else doc.body + "\n"
    return f"---\n{header}---\n\n{body}"


def read(path: Path) -> Document:
    try:
        return parse(path.read_text(encoding="utf-8"))
    except DocumentError as exc:
        raise DocumentError(f"{path}: {exc}") from exc


def write(path: Path, doc: Document) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(dump(doc))

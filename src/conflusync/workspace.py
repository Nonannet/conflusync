"""Workspace configuration and sync state.

Layout::

    <root>/
      .conflusync/
        config.yaml          # connection settings (safe to commit, holds no secret)
        state.json           # last synced version/title per page   (local only)
        base/<page_id>.md    # normalized Markdown of the last sync (local only)
        conflicts/           # both sides of unresolved conflicts   (local only)
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

DIR_NAME = ".conflusync"
TOKEN_ENV = "CONFLUSYNC_TOKEN"
USERNAME_ENV = "CONFLUSYNC_USERNAME"
URL_ENV = "CONFLUSYNC_URL"

API_VERSIONS = ("auto", "v1", "v2")
AUTH_METHODS = ("auto", "basic", "bearer")


class ConfigError(Exception):
    pass


@dataclass
class Config:
    url: str
    space: str | None = None
    api: str = "auto"
    auth: str = "auto"
    username: str | None = None

    @property
    def resolved_api(self) -> str:
        """``v2`` for Confluence Cloud, ``v1`` for Server/Data Center."""
        if self.api != "auto":
            return self.api
        host = urlparse(self.url).hostname or ""
        return "v2" if host.endswith(".atlassian.net") else "v1"

    @property
    def resolved_username(self) -> str | None:
        return os.environ.get(USERNAME_ENV) or self.username

    @property
    def resolved_auth(self) -> str:
        if self.auth != "auto":
            return self.auth
        return "basic" if self.resolved_username else "bearer"

    def validate(self) -> None:
        if not self.url:
            raise ConfigError("'url' is required")
        if self.api not in API_VERSIONS:
            raise ConfigError(f"'api' must be one of {', '.join(API_VERSIONS)}")
        if self.auth not in AUTH_METHODS:
            raise ConfigError(f"'auth' must be one of {', '.join(AUTH_METHODS)}")


@dataclass
class PageState:
    path: str
    version: int
    title: str
    conflict: dict[str, Any] | None = None  # {"version": int, "title": str}
    # attachment file name -> sha256 of the content last uploaded or downloaded
    attachments: dict[str, str] = field(default_factory=dict)
    # attachment file name -> Confluence attachment version of that content
    attachment_versions: dict[str, int] = field(default_factory=dict)


@dataclass
class State:
    pages: dict[str, PageState] = field(default_factory=dict)


class Workspace:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.dir = self.root / DIR_NAME
        self.config = self._load_config()
        self.state = self._load_state()

    # -- discovery ------------------------------------------------------------
    @classmethod
    def find(cls, start: Path | None = None) -> Workspace:
        current = (start or Path.cwd()).resolve()
        for candidate in (current, *current.parents):
            if (candidate / DIR_NAME / "config.yaml").is_file():
                return cls(candidate)
        raise ConfigError("not inside a conflusync workspace (run 'conflusync init' first)")

    @classmethod
    def init(cls, root: Path, config: Config) -> Workspace:
        config.validate()
        directory = root / DIR_NAME
        directory.mkdir(parents=True, exist_ok=True)
        data = {k: v for k, v in asdict(config).items() if v is not None}
        (directory / "config.yaml").write_text(
            yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
        )
        (directory / ".gitignore").write_text(
            "# local sync state, do not commit\nstate.json\nbase/\nconflicts/\n",
            encoding="utf-8",
        )
        return cls(root)

    # -- config ---------------------------------------------------------------
    def _load_config(self) -> Config:
        path = self.dir / "config.yaml"
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except FileNotFoundError as exc:
            raise ConfigError(f"missing {path}") from exc
        if not isinstance(data, dict):
            raise ConfigError(f"{path} must contain a mapping")
        if os.environ.get(URL_ENV):
            data["url"] = os.environ[URL_ENV]
        known = {"url", "space", "api", "auth", "username"}
        unknown = set(data) - known
        if unknown:
            raise ConfigError(f"{path}: unknown keys: {', '.join(sorted(unknown))}")
        config = Config(**{"url": "", **data})
        config.validate()
        return config

    # -- state ----------------------------------------------------------------
    def _load_state(self) -> State:
        path = self.dir / "state.json"
        if not path.is_file():
            return State()
        raw = json.loads(path.read_text(encoding="utf-8"))
        return State({pid: PageState(**entry) for pid, entry in raw.get("pages", {}).items()})

    def save_state(self) -> None:
        data = {"pages": {pid: asdict(entry) for pid, entry in sorted(self.state.pages.items())}}
        path = self.dir / "state.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)

    def rel(self, path: Path) -> str:
        return path.resolve().relative_to(self.root).as_posix()

    def abs(self, rel_path: str) -> Path:
        return self.root / rel_path

    # -- base snapshots -------------------------------------------------------
    def _base_path(self, page_id: str) -> Path:
        return self.dir / "base" / f"{page_id}.md"

    def read_base(self, page_id: str) -> str | None:
        path = self._base_path(page_id)
        return path.read_text(encoding="utf-8") if path.is_file() else None

    def write_base(self, page_id: str, markdown: str) -> None:
        path = self._base_path(page_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(markdown, encoding="utf-8", newline="\n")

    def record(self, page_id: str, path: Path, version: int, title: str, base_md: str) -> None:
        previous = self.state.pages.get(page_id)
        self.state.pages[page_id] = PageState(
            self.rel(path),
            version,
            title,
            attachments=previous.attachments if previous else {},
            attachment_versions=previous.attachment_versions if previous else {},
        )
        self.write_base(page_id, base_md)

    # -- conflict copies ------------------------------------------------------
    def conflict_path(self, page_id: str, side: str) -> Path:
        return self.dir / "conflicts" / f"{page_id}.{side}.md"

    def write_conflict(self, page_id: str, side: str, markdown: str) -> None:
        path = self.conflict_path(page_id, side)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(markdown, encoding="utf-8", newline="\n")

    def read_conflict(self, page_id: str, side: str) -> str:
        return self.conflict_path(page_id, side).read_text(encoding="utf-8")

    def clear_conflict(self, page_id: str) -> None:
        for side in ("local", "remote"):
            self.conflict_path(page_id, side).unlink(missing_ok=True)
        entry = self.state.pages.get(page_id)
        if entry:
            entry.conflict = None

    def token(self) -> str:
        token = os.environ.get(TOKEN_ENV)
        if not token:
            raise ConfigError(f"set the {TOKEN_ENV} environment variable (API token / PAT)")
        return token

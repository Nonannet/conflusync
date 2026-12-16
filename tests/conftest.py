from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from conflusync.client import (
    Attachment,
    ConfluenceClient,
    NotFoundError,
    PageRef,
    RemotePage,
    VersionConflictError,
)
from conflusync.convert import markdown_to_storage
from conflusync.sync import SyncEngine
from conflusync.workspace import Config, Workspace


class FakeConfluence(ConfluenceClient):
    """In-memory Confluence with optimistic locking like the real thing."""

    def __init__(self) -> None:
        self.pages: dict[str, RemotePage] = {}
        self._ids = itertools.count(1000)
        self.attachments: dict[str, dict[str, bytes]] = {}
        self.uploads: list[tuple[str, str, str | None]] = []
        self.attachment_versions: dict[tuple[str, str], int] = {}
        self.downloads: list[tuple[str, str]] = []

    def close(self) -> None:
        pass

    def add(self, title: str, markdown: str, space: str = "DEV", parent: str | None = None) -> str:
        page_id = str(next(self._ids))
        self.pages[page_id] = RemotePage(
            page_id, title, 1, markdown_to_storage(markdown), space, parent
        )
        return page_id

    def edit(self, page_id: str, markdown: str | None = None, title: str | None = None) -> None:
        page = self.pages[page_id]
        if markdown is not None:
            page.body = markdown_to_storage(markdown)
        if title is not None:
            page.title = title
        page.version += 1

    def get_page(self, page_id: str) -> RemotePage:
        if page_id not in self.pages:
            raise NotFoundError(page_id)
        p = self.pages[page_id]
        return RemotePage(p.id, p.title, p.version, p.body, p.space_key, p.parent_id)

    def create_page(self, space_key, title, body, parent_id=None) -> RemotePage:
        page_id = str(next(self._ids))
        self.pages[page_id] = RemotePage(page_id, title, 1, body, space_key, parent_id)
        return self.get_page(page_id)

    def update_page(self, page_id, title, body, version, message=None) -> RemotePage:
        page = self.pages[page_id]
        if version != page.version + 1:
            raise VersionConflictError("stale version")
        page.title, page.body, page.version = title, body, version
        return self.get_page(page_id)

    def put_attachment(self, page_id: str, filename: str, data: bytes) -> int:
        """Attach a file as a Confluence user would (no upload recorded)."""
        if page_id not in self.pages:
            raise NotFoundError(page_id)
        self.attachments.setdefault(page_id, {})[filename] = data
        key = (page_id, filename)
        self.attachment_versions[key] = self.attachment_versions.get(key, 0) + 1
        return self.attachment_versions[key]

    def upload_attachment(self, page_id, filename, data, content_type=None) -> int:
        version = self.put_attachment(page_id, filename, data)
        self.uploads.append((page_id, filename, content_type))
        return version

    def list_attachments(self, page_id: str) -> list[Attachment]:
        return [
            Attachment(
                f"att-{name}",
                name,
                self.attachment_versions[(page_id, name)],
                f"/download/attachments/{page_id}/{name}",
            )
            for name in self.attachments.get(page_id, {})
        ]

    def download_attachment(self, attachment: Attachment) -> bytes:
        _, _, _, page_id, name = attachment.download.split("/", 4)
        self.downloads.append((page_id, name))
        return self.attachments[page_id][name]

    def get_children(self, page_id: str) -> list[PageRef]:
        return [PageRef(p.id, p.title) for p in self.pages.values() if p.parent_id == page_id]

    def get_space_root_pages(self, space_key: str) -> list[PageRef]:
        return [
            PageRef(p.id, p.title)
            for p in self.pages.values()
            if p.space_key == space_key and p.parent_id is None
        ]


@pytest.fixture
def fake() -> FakeConfluence:
    return FakeConfluence()


@pytest.fixture
def workspace(tmp_path: Path) -> Workspace:
    return Workspace.init(tmp_path, Config(url="https://example.atlassian.net/wiki", space="DEV"))


@pytest.fixture
def engine(workspace: Workspace, fake: FakeConfluence) -> SyncEngine:
    return SyncEngine(workspace, fake)

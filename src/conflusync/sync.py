"""Sync engine: change detection, pull/push, three-way merge and conflict handling.

Every page has a *base*: the normalized Markdown and the Confluence version of
the last successful sync. Comparing the local file and the remote page with
that base tells which side changed:

=============  ==============  =======================================
local vs base  remote vs base  action
=============  ==============  =======================================
same           same            nothing
changed        same            push
same           changed         pull
changed        changed         three-way merge -> push, or conflict
=============  ==============  =======================================
"""

from __future__ import annotations

import hashlib
import mimetypes
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from urllib.parse import quote, unquote

from conflusync import document
from conflusync.client import (
    ConfluenceClient,
    ConfluenceError,
    NotFoundError,
    RemotePage,
    VersionConflictError,
)
from conflusync.convert import (
    attachment_name,
    local_image_refs,
    localize_images,
    markdown_to_storage,
    normalize,
    storage_to_markdown,
)
from conflusync.document import Document
from conflusync.merge import merge_text, merge_title
from conflusync.workspace import PageState, Workspace


class SyncError(Exception):
    pass


class Mode(str, Enum):
    SYNC = "sync"
    PULL = "pull"
    PUSH = "push"


class Status(str, Enum):
    UP_TO_DATE = "up to date"
    LOCAL_CHANGED = "local changes"
    REMOTE_CHANGED = "remote changes"
    BOTH_CHANGED = "changed on both sides"
    NEW = "new"
    CONFLICT = "conflict"
    REMOTE_DELETED = "deleted remotely"
    NO_BASE = "no sync base"
    ERROR = "error"


class Action(str, Enum):
    UNCHANGED = "unchanged"
    PULLED = "pulled"
    PUSHED = "pushed"
    CREATED = "created"
    MERGED = "merged"
    CONFLICT = "conflict"
    SKIPPED = "skipped"
    ERROR = "error"


@dataclass
class Result:
    path: str
    page_id: str | None
    action: Action
    detail: str = ""


@dataclass
class Analysis:
    path: Path
    doc: Document
    status: Status
    page_id: str | None = None
    entry: PageState | None = None
    remote: RemotePage | None = None
    remote_md: str = ""
    local_md: str = ""
    base_md: str | None = None
    content_changed: bool = False  # text or title, as opposed to only images
    pending_images: dict[str, tuple[Path, str]] = field(default_factory=dict)

    @property
    def local_title(self) -> str:
        return self.doc.title or (self.entry.title if self.entry else None) or self.path.stem


def _image_detail(downloaded: int, notes: list[str], prefix: str = "") -> str:
    parts = [f"{downloaded} image(s) downloaded"] if downloaded else []
    parts += notes
    return prefix + "; ".join(parts) if parts else ""


def slugify(title: str) -> str:
    slug = re.sub(r"[^\w\-]+", "-", title, flags=re.UNICODE).strip("-_").lower()
    return slug[:80] or "page"


class SyncEngine:
    def __init__(self, workspace: Workspace, client: ConfluenceClient):
        self.ws = workspace
        self.client = client

    # ------------------------------------------------------------------ discovery
    def discover(self, paths: Iterable[Path] | None = None) -> list[Path]:
        """Managed Markdown files (front matter with a ``confluence`` mapping)."""
        found: dict[Path, None] = {}
        for raw in list(paths or []) or [self.ws.root]:
            path = raw.resolve()
            if path.is_dir():
                for candidate in path.rglob("*.md"):
                    rel = candidate.relative_to(self.ws.root).parts
                    if any(part.startswith(".") for part in rel):
                        continue
                    if document.read(candidate).is_managed:
                        found[candidate] = None
            elif path.is_file():
                if not document.read(path).is_managed:
                    raise SyncError(
                        f"{self.ws.rel(path)}: no 'confluence' section in front matter "
                        "(use 'conflusync new' to create a page file)"
                    )
                found[path] = None
            else:
                raise SyncError(f"{raw}: no such file or directory")
        # parents (shallower paths) first, so that new child pages can find their parent
        files = sorted(found, key=lambda p: (len(p.parts), str(p).lower()))
        self._check_duplicates(files)
        return files

    def _check_duplicates(self, files: list[Path]) -> None:
        seen: dict[str, Path] = {}
        for path in files:
            page_id = document.read(path).page_id
            if page_id and page_id in seen:
                raise SyncError(
                    f"page {page_id} is referenced by both {self.ws.rel(seen[page_id])} "
                    f"and {self.ws.rel(path)}"
                )
            if page_id:
                seen[page_id] = path

    # ------------------------------------------------------------------ analysis
    def analyze(self, path: Path) -> Analysis:
        doc = document.read(path)
        page_id = doc.page_id
        if page_id is None:
            return Analysis(path, doc, Status.NEW)
        entry = self.ws.state.pages.get(page_id)
        analysis = Analysis(path, doc, Status.UP_TO_DATE, page_id, entry)
        if (entry and entry.conflict) or doc.has_conflict_markers():
            analysis.status = Status.CONFLICT
            return analysis
        try:
            remote = self.client.get_page(page_id)
        except NotFoundError:
            analysis.status = Status.REMOTE_DELETED
            return analysis
        analysis.remote = remote
        analysis.remote_md = normalize(storage_to_markdown(remote.body))
        analysis.local_md = normalize(doc.body)
        analysis.base_md = self.ws.read_base(page_id) if entry else None

        if entry is None or analysis.base_md is None:
            same = analysis.local_md == analysis.remote_md and analysis.local_title == remote.title
            analysis.status = Status.UP_TO_DATE if same else Status.NO_BASE
            return analysis

        analysis.content_changed = (
            analysis.local_md != analysis.base_md or analysis.local_title != entry.title
        )
        analysis.pending_images = self._pending_images(path, doc.body, entry)
        local_changed = analysis.content_changed or bool(analysis.pending_images)
        remote_changed = remote.version != entry.version and (
            analysis.remote_md != analysis.base_md or remote.title != entry.title
        )
        if local_changed and remote_changed:
            analysis.status = Status.BOTH_CHANGED
        elif local_changed:
            analysis.status = Status.LOCAL_CHANGED
        elif remote_changed:
            analysis.status = Status.REMOTE_CHANGED
        return analysis

    def status(self, paths: Iterable[Path] | None = None) -> Iterator[tuple[Path, Status, str]]:
        for path in self.discover(paths):
            try:
                analysis = self.analyze(path)
            except (ConfluenceError, SyncError, document.DocumentError) as exc:
                yield path, Status.ERROR, str(exc)
                continue
            detail = ""
            if analysis.remote and analysis.entry:
                if analysis.remote.version != analysis.entry.version:
                    detail = f"v{analysis.entry.version} -> v{analysis.remote.version}"
                else:
                    detail = f"v{analysis.entry.version}"
            yield path, analysis.status, detail

    # ------------------------------------------------------------------ sync
    def run(
        self,
        mode: Mode,
        paths: Iterable[Path] | None = None,
        *,
        force: bool = False,
        message: str | None = None,
    ) -> Iterator[Result]:
        for path in self.discover(paths):
            try:
                yield self.sync_file(path, mode, force=force, message=message)
            except (ConfluenceError, SyncError, document.DocumentError) as exc:
                yield Result(self.ws.rel(path), None, Action.ERROR, str(exc))
            finally:
                self.ws.save_state()

    def sync_file(
        self, path: Path, mode: Mode, *, force: bool = False, message: str | None = None
    ) -> Result:
        a = self.analyze(path)
        rel = self.ws.rel(path)
        status = a.status

        if status is Status.NEW:
            if mode is Mode.PULL:
                return Result(rel, None, Action.SKIPPED, "not on Confluence yet (push creates it)")
            return self._create(a)
        if status is Status.CONFLICT:
            return Result(rel, a.page_id, Action.CONFLICT, "unresolved: fix the file, then run "
                          "'conflusync resolve'")  # fmt: skip
        if status is Status.REMOTE_DELETED:
            return Result(rel, a.page_id, Action.ERROR, "page no longer exists on Confluence")
        if status is Status.UP_TO_DATE:
            self._refresh_unchanged(a)
            if mode is not Mode.PUSH:
                # attachments can change without a new page version
                assert a.page_id is not None
                body, downloaded, notes = self._download_images(
                    a.path, a.page_id, a.doc.body, a.doc.body
                )
                if body != a.doc.body:
                    a.doc.body = body
                    document.write(a.path, a.doc)
                if downloaded or notes:
                    return Result(rel, a.page_id, Action.PULLED, _image_detail(downloaded, notes))
            return Result(rel, a.page_id, Action.UNCHANGED)
        if status is Status.NO_BASE:
            if force and mode is Mode.PULL:
                return self._pull(a)
            if force and mode is Mode.PUSH:
                return self._push(a, message)
            return Result(rel, a.page_id, Action.SKIPPED,
                          "local and remote differ and there is no sync base: "
                          "use 'pull --force' or 'push --force'")  # fmt: skip
        if status is Status.LOCAL_CHANGED:
            if mode is Mode.PULL:
                return Result(rel, a.page_id, Action.SKIPPED, "local changes (run push or sync)")
            if not a.content_changed:
                return self._upload_only(a)
            return self._push(a, message)
        if status is Status.REMOTE_CHANGED:
            if mode is Mode.PUSH and not force:
                return Result(rel, a.page_id, Action.SKIPPED, "remote changes (run pull or sync)")
            if mode is Mode.PUSH:
                return self._push(a, message)
            return self._pull(a)
        # both sides changed
        if force and mode is Mode.PULL:
            return self._pull(a)
        if force and mode is Mode.PUSH:
            return self._push(a, message)
        if mode is Mode.PUSH:
            return Result(rel, a.page_id, Action.SKIPPED, "changed on both sides (run sync)")
        return self._merge(a, push=mode is Mode.SYNC, message=message)

    # ------------------------------------------------------------------ actions
    def _write(self, a: Analysis, body: str, title: str, version: int) -> None:
        a.doc.body = body
        a.doc.title = title
        a.doc.confluence["version"] = version
        document.write(a.path, a.doc)

    def _refresh_unchanged(self, a: Analysis) -> None:
        assert a.remote is not None and a.page_id is not None
        entry = a.entry
        if entry and entry.version == a.remote.version and entry.path == self.ws.rel(a.path):
            return
        if a.doc.confluence.get("version") != a.remote.version:
            a.doc.confluence["version"] = a.remote.version
            document.write(a.path, a.doc)
        self.ws.record(a.page_id, a.path, a.remote.version, a.remote.title, a.remote_md)

    def _pull(self, a: Analysis) -> Result:
        assert a.remote is not None and a.page_id is not None
        self.ws.record(a.page_id, a.path, a.remote.version, a.remote.title, a.remote_md)
        body, downloaded, notes = self._download_images(a.path, a.page_id, a.remote_md, a.doc.body)
        self._write(a, body, a.remote.title, a.remote.version)
        detail = f"v{a.remote.version}" + _image_detail(downloaded, notes, prefix=", ")
        return Result(self.ws.rel(a.path), a.page_id, Action.PULLED, detail)

    def _push(
        self, a: Analysis, message: str | None, body: str | None = None, title: str | None = None
    ) -> Result:
        assert a.remote is not None and a.page_id is not None
        body = a.doc.body if body is None else body
        title = title or a.local_title
        try:
            page = self.client.update_page(
                a.page_id, title, markdown_to_storage(body), a.remote.version + 1, message
            )
        except VersionConflictError:
            return Result(self.ws.rel(a.path), a.page_id, Action.ERROR,
                          "page changed on Confluence during the push; run sync again")  # fmt: skip
        self._write(a, body, page.title, page.version)
        # The base is what we sent (normalized), not what Confluence echoes back:
        # server-side rewrites must not show up as local changes on the next run.
        self.ws.record(a.page_id, a.path, page.version, page.title, normalize(body))
        uploaded = self._upload_images(a.path, body, a.page_id)
        detail = f"v{page.version}" + (f", {uploaded} image(s) uploaded" if uploaded else "")
        return Result(self.ws.rel(a.path), a.page_id, Action.PUSHED, detail)

    def _create(self, a: Analysis) -> Result:
        doc = a.doc
        space = doc.confluence.get("space") or self.ws.config.space
        if not space:
            return Result(self.ws.rel(a.path), None, Action.ERROR,
                          "no space: set 'confluence.space' or 'space' in the config")  # fmt: skip
        parent_id = doc.confluence.get("parent_id") or self._infer_parent(a.path)
        title = a.local_title
        page = self.client.create_page(
            str(space), title, markdown_to_storage(doc.body), str(parent_id) if parent_id else None
        )
        rest = {
            k: v
            for k, v in doc.confluence.items()
            if k not in ("page_id", "space", "parent_id", "version")
        }
        section = {"page_id": page.id, "space": str(space)}
        if parent_id:
            section["parent_id"] = str(parent_id)
        doc.meta["confluence"] = {**section, "version": page.version, **rest}
        doc.title = page.title
        document.write(a.path, doc)
        self.ws.record(page.id, a.path, page.version, page.title, normalize(doc.body))
        uploaded = self._upload_images(a.path, doc.body, page.id)
        detail = f"v{page.version}" + (f", {uploaded} image(s) uploaded" if uploaded else "")
        return Result(self.ws.rel(a.path), page.id, Action.CREATED, detail)

    def _infer_parent(self, path: Path) -> str | None:
        """``docs/guide/install.md`` -> page id of ``docs/guide.md`` (clone layout)."""
        candidate = path.parent.with_suffix(".md")
        if candidate.is_file() and path.parent != self.ws.root:
            return document.read(candidate).page_id
        return None

    # ------------------------------------------------------------------ images
    def _local_images(self, path: Path, body: str) -> dict[str, Path]:
        """Attachment name -> local file, for images with a relative path that exist."""
        images: dict[str, Path] = {}
        for ref in local_image_refs(body):
            file = (path.parent / unquote(ref)).resolve()
            if not file.is_file():
                continue  # e.g. an attachment that only exists on Confluence
            if not file.is_relative_to(self.ws.root):
                raise SyncError(f"{self.ws.rel(path)}: image {ref!r} is outside the workspace")
            name = attachment_name(ref)
            if images.get(name, file) != file:
                raise SyncError(f"{self.ws.rel(path)}: two different images are named {name!r}")
            images[name] = file
        return images

    def _pending_images(
        self, path: Path, body: str, entry: PageState | None
    ) -> dict[str, tuple[Path, str]]:
        """Images that are new or changed since they were last uploaded."""
        uploaded = entry.attachments if entry else {}
        pending = {}
        for name, file in self._local_images(path, body).items():
            digest = hashlib.sha256(file.read_bytes()).hexdigest()
            if uploaded.get(name) != digest:
                pending[name] = (file, digest)
        return pending

    def _upload_images(self, path: Path, body: str, page_id: str) -> int:
        entry = self.ws.state.pages[page_id]
        pending = self._pending_images(path, body, entry)
        for name, (file, digest) in pending.items():
            content_type = mimetypes.guess_type(name)[0]
            version = self.client.upload_attachment(page_id, name, file.read_bytes(), content_type)
            entry.attachments[name] = digest
            if version is not None:
                entry.attachment_versions[name] = version
            self.ws.save_state()
        return len(pending)

    def _download_images(
        self, path: Path, page_id: str, markdown: str, local_body: str
    ) -> tuple[str, int, list[str]]:
        """Download the attachment images ``markdown`` shows that are missing or outdated.

        Images go where the local file already had them (``local_body``), new ones to
        ``<page>.assets/``. Returns ``markdown`` with image links pointing to the local
        files, the number of downloads, and notes about images that were not downloaded.
        """
        refs = local_image_refs(markdown)
        if not refs:
            return markdown, 0, []
        local_paths: dict[str, str] = {}  # attachment name -> local image path
        for ref in [*refs, *local_image_refs(local_body)]:  # the local file's paths win
            if "/" in ref.replace("\\", "/"):
                local_paths[attachment_name(ref)] = ref
        entry = self.ws.state.pages[page_id]
        remote = {att.filename: att for att in self.client.list_attachments(page_id)}
        downloaded, notes = 0, []
        for ref in refs:
            name = attachment_name(ref)
            attachment = remote.get(name)
            if attachment is None:
                continue  # a local image that is not uploaded yet, or a broken link
            local_ref = local_paths.setdefault(name, quote(f"{path.stem}.assets/{name}"))
            file = (path.parent / unquote(local_ref)).resolve()
            if not file.is_relative_to(self.ws.root):
                notes.append(f"{name}: {local_ref} is outside the workspace, not downloaded")
                continue
            if file.is_file() and entry.attachment_versions.get(name) == attachment.version:
                continue
            data = self.client.download_attachment(attachment)
            digest = hashlib.sha256(data).hexdigest()
            local_digest = hashlib.sha256(file.read_bytes()).hexdigest() if file.is_file() else None
            if local_digest not in (None, digest, entry.attachments.get(name)):
                notes.append(f"{name} changed locally and on Confluence: kept the local file")
                continue
            if local_digest != digest:
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(data)
                downloaded += 1
            entry.attachments[name] = digest
            entry.attachment_versions[name] = attachment.version
        self.ws.save_state()
        return localize_images(markdown, list(local_paths.values())), downloaded, notes

    def _upload_only(self, a: Analysis) -> Result:
        assert a.page_id is not None
        uploaded = self._upload_images(a.path, a.doc.body, a.page_id)
        return Result(self.ws.rel(a.path), a.page_id, Action.PUSHED,
                      f"{uploaded} image(s) uploaded")  # fmt: skip

    def _merge(self, a: Analysis, *, push: bool, message: str | None) -> Result:
        assert a.remote is not None and a.page_id is not None and a.entry is not None
        assert a.base_md is not None
        rel = self.ws.rel(a.path)
        merged = merge_text(a.base_md, a.local_md, a.remote_md)
        merged.text, _, _ = self._download_images(a.path, a.page_id, merged.text, a.doc.body)
        title, title_conflict = merge_title(a.entry.title, a.local_title, a.remote.title)

        if merged.clean and not title_conflict:
            if not push:
                # pull: bring remote changes in, keep local ones pending for the next push
                self._write(a, merged.text, title, a.remote.version)
                self.ws.record(a.page_id, a.path, a.remote.version, a.remote.title, a.remote_md)
                return Result(rel, a.page_id, Action.MERGED,
                              "remote changes merged; local changes not pushed yet")  # fmt: skip
            result = self._push(a, message, body=merged.text, title=title)
            if result.action is Action.PUSHED:
                result.action = Action.MERGED
                result.detail = f"merged and pushed as {result.detail}"
            return result

        # unresolved: keep both sides, mark the file
        self.ws.write_conflict(a.page_id, "local", a.doc.body)
        self.ws.write_conflict(a.page_id, "remote", a.remote_md)
        a.entry.conflict = {"version": a.remote.version, "title": a.remote.title}
        a.doc.body = merged.text
        a.doc.title = title
        document.write(a.path, a.doc)
        parts = []
        if merged.conflicts:
            parts.append(f"{merged.conflicts} conflicting hunk(s)")
        if title_conflict:
            parts.append(f"title: local {title!r} vs remote {a.remote.title!r}")
        return Result(rel, a.page_id, Action.CONFLICT, "; ".join(parts))

    # ------------------------------------------------------------------ resolve
    def resolve(self, path: Path, strategy: str) -> Result:
        doc = document.read(path)
        page_id = doc.page_id
        entry = self.ws.state.pages.get(page_id) if page_id else None
        if not page_id or not entry or not entry.conflict:
            raise SyncError(f"{self.ws.rel(path)}: no unresolved conflict")
        remote_md = self.ws.read_conflict(page_id, "remote")
        conflict = entry.conflict
        if strategy == "ours":
            body = self.ws.read_conflict(page_id, "local")
            title = doc.title or conflict["title"]
        elif strategy == "theirs":
            body = remote_md
            title = conflict["title"]
        else:
            if doc.has_conflict_markers():
                raise SyncError(f"{self.ws.rel(path)}: still contains conflict markers")
            body = doc.body
            title = doc.title or conflict["title"]
        doc.body = body
        doc.title = title
        doc.confluence["version"] = conflict["version"]
        document.write(path, doc)
        # the remote side of the conflict becomes the new base; local differences get pushed
        self.ws.record(page_id, path, conflict["version"], conflict["title"], remote_md)
        self.ws.clear_conflict(page_id)
        self.ws.save_state()
        return Result(self.ws.rel(path), page_id, Action.MERGED,
                      "resolved; run 'conflusync sync' to upload")  # fmt: skip

    # ------------------------------------------------------------------ diff
    def diff_sides(self, path: Path, against: str) -> list[tuple[str, str, str, str]]:
        """Pairs ``(old, new, old_label, new_label)`` to show for ``conflusync diff``."""
        doc = document.read(path)
        page_id = doc.page_id
        if not page_id:
            raise SyncError(f"{self.ws.rel(path)}: not on Confluence yet")
        refs = local_image_refs(doc.body)

        def show(markdown: str) -> str:  # image links as the local file has them
            return localize_images(markdown, refs)

        local_md = doc.body if doc.has_conflict_markers() else show(normalize(doc.body))
        if against == "base":
            base = self.ws.read_base(page_id)
            if base is None:
                raise SyncError(f"{self.ws.rel(path)}: no sync base")
            remote = self.client.get_page(page_id)
            remote_md = show(normalize(storage_to_markdown(remote.body)))
            base = show(base)
            return [
                (base, local_md, "base", "local"),
                (base, remote_md, "base", f"remote v{remote.version}"),
            ]
        remote = self.client.get_page(page_id)
        remote_md = show(normalize(storage_to_markdown(remote.body)))
        return [(remote_md, local_md, f"remote v{remote.version}", "local")]

    # ------------------------------------------------------------------ clone
    def clone(
        self,
        dest: Path,
        *,
        space: str | None = None,
        page_id: str | None = None,
        recursive: bool = True,
    ) -> Iterator[Result]:
        if page_id:
            roots = [page_id]
        elif space:
            roots = [ref.id for ref in self.client.get_space_root_pages(space)]
        else:
            raise SyncError("give a space key or a page id")
        for root in roots:
            yield from self._clone_page(root, dest.resolve(), recursive)
        self.ws.save_state()

    def _clone_page(self, page_id: str, directory: Path, recursive: bool) -> Iterator[Result]:
        page = self.client.get_page(page_id)
        entry = self.ws.state.pages.get(page.id)
        if entry and self.ws.abs(entry.path).is_file():
            path = self.ws.abs(entry.path)
            yield Result(entry.path, page.id, Action.SKIPPED, "already tracked")
        else:
            path = directory / f"{slugify(page.title)}.md"
            if path.exists():
                path = directory / f"{slugify(page.title)}-{page.id}.md"
            markdown = normalize(storage_to_markdown(page.body))
            section: dict[str, object] = {"page_id": page.id, "space": page.space_key}
            if page.parent_id:
                section["parent_id"] = page.parent_id
            section["version"] = page.version
            doc = Document({"title": page.title, "confluence": section}, markdown)
            document.write(path, doc)
            self.ws.record(page.id, path, page.version, page.title, markdown)
            body, downloaded, notes = self._download_images(path, page.id, markdown, "")
            if body != markdown:
                doc.body = body
                document.write(path, doc)
            detail = f"v{page.version}" + _image_detail(downloaded, notes, prefix=", ")
            yield Result(self.ws.rel(path), page.id, Action.PULLED, detail)
        if recursive:
            for child in self.client.get_children(page.id):
                yield from self._clone_page(child.id, path.parent / path.stem, recursive)

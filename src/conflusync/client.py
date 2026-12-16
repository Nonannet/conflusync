"""Confluence REST clients.

* :class:`V2Client` - Confluence Cloud REST API v2 (``/wiki/api/v2``).
* :class:`V1Client` - REST API v1 (``/rest/api``), Server/Data Center and Cloud.

Both expose the same small interface used by the sync engine.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

import httpx

from conflusync import __version__
from conflusync.workspace import Config


class ConfluenceError(Exception):
    pass


class NotFoundError(ConfluenceError):
    pass


class VersionConflictError(ConfluenceError):
    """The page was modified on the server since the version we based the update on."""


@dataclass
class RemotePage:
    id: str
    title: str
    version: int
    body: str  # storage format
    space_key: str | None = None
    parent_id: str | None = None


@dataclass
class PageRef:
    id: str
    title: str


@dataclass
class Attachment:
    id: str
    filename: str
    version: int
    download: str  # download path, relative to the base URL


def _attachment_version(data: dict[str, Any]) -> int | None:
    """Version from an upload response (a list for new attachments, an object for updates)."""
    item = (data.get("results") or [data])[0]
    number = (item.get("version") or {}).get("number")
    return int(number) if number is not None else None


class ConfluenceClient(ABC):
    def __init__(
        self,
        base_url: str,
        *,
        auth: httpx.Auth | None = None,
        headers: dict[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 30.0,
    ):
        self._http = httpx.Client(
            base_url=base_url.rstrip("/") + "/",
            auth=auth,
            headers={
                "Accept": "application/json",
                "User-Agent": f"conflusync/{__version__}",
                **(headers or {}),
            },
            transport=transport,
            timeout=timeout,
            follow_redirects=True,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> ConfluenceClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _request(self, method: str, url: str, **kwargs: Any) -> Any:
        response = self._send(method, url, **kwargs)
        return response.json() if response.content else {}

    def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        url = url.lstrip("/") if "://" not in url else url
        try:
            response = self._http.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise ConfluenceError(f"{method} {url}: {exc}") from exc
        if response.status_code == 404:
            raise NotFoundError(f"{method} {url}: not found")
        if response.status_code == 409:
            raise VersionConflictError(f"{method} {url}: {_error_text(response)}")
        if response.status_code in (401, 403):
            raise ConfluenceError(
                f"{method} {url}: {response.status_code} - check url, username and token"
            )
        if response.status_code >= 400:
            raise ConfluenceError(
                f"{method} {url}: {response.status_code} - {_error_text(response)}"
            )
        return response

    @abstractmethod
    def get_page(self, page_id: str) -> RemotePage: ...

    @abstractmethod
    def create_page(
        self, space_key: str, title: str, body: str, parent_id: str | None = None
    ) -> RemotePage: ...

    @abstractmethod
    def update_page(
        self, page_id: str, title: str, body: str, version: int, message: str | None = None
    ) -> RemotePage:
        """Update a page. ``version`` is the *new* version number (current + 1)."""

    @abstractmethod
    def get_children(self, page_id: str) -> list[PageRef]: ...

    @abstractmethod
    def get_space_root_pages(self, space_key: str) -> list[PageRef]: ...

    # Attachments use the v1 endpoints, which Server/DC and Cloud both provide
    # (REST API v2 cannot upload).

    def list_attachments(self, page_id: str) -> list[Attachment]:
        url = f"rest/api/content/{page_id}/child/attachment"
        attachments: list[Attachment] = []
        start, limit = 0, 100
        while True:
            data = self._request(
                "GET", url, params={"start": start, "limit": limit, "expand": "version"}
            )
            results = data.get("results", [])
            for item in results:
                attachments.append(
                    Attachment(
                        id=str(item["id"]),
                        filename=item["title"],
                        version=int((item.get("version") or {}).get("number", 1)),
                        download=item.get("_links", {}).get("download", ""),
                    )
                )
            if not results or not data.get("_links", {}).get("next"):
                return attachments
            start += len(results)

    def download_attachment(self, attachment: Attachment) -> bytes:
        if not attachment.download:
            raise ConfluenceError(f"attachment {attachment.filename!r} has no download link")
        # Cloud redirects to its media service; httpx drops our credentials on that hop.
        return self._send("GET", attachment.download, headers={"Accept": "*/*"}).content

    def upload_attachment(
        self, page_id: str, filename: str, data: bytes, content_type: str | None = None
    ) -> int | None:
        """Create the attachment, or add a new version if one with that name exists.

        Returns the attachment's new version number, if the server reports it.
        """
        base = f"rest/api/content/{page_id}/child/attachment"
        existing = self._request("GET", base, params={"filename": filename}).get("results", [])
        url = f"{base}/{existing[0]['id']}/data" if existing else base
        response = self._request(
            "POST",
            url,
            files={"file": (filename, data, content_type or "application/octet-stream")},
            data={"minorEdit": "true"},
            headers={"X-Atlassian-Token": "no-check"},
        )
        return _attachment_version(response)


def _error_text(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return response.text[:500]
    if isinstance(data, dict):
        if "message" in data:
            return str(data["message"])
        errors = data.get("errors")
        if isinstance(errors, list) and errors:
            return "; ".join(str(e.get("title") or e) for e in errors)
    return response.text[:500]


class V1Client(ConfluenceClient):
    """REST API v1: Confluence Server / Data Center (and Cloud's legacy API)."""

    PAGE_EXPAND = "body.storage,version,space,ancestors"

    def _page(self, data: dict[str, Any]) -> RemotePage:
        ancestors = data.get("ancestors") or []
        return RemotePage(
            id=str(data["id"]),
            title=data["title"],
            version=int(data["version"]["number"]),
            body=data.get("body", {}).get("storage", {}).get("value", ""),
            space_key=(data.get("space") or {}).get("key"),
            parent_id=str(ancestors[-1]["id"]) if ancestors else None,
        )

    def get_page(self, page_id: str) -> RemotePage:
        data = self._request(
            "GET", f"rest/api/content/{page_id}", params={"expand": self.PAGE_EXPAND}
        )
        return self._page(data)

    def create_page(
        self, space_key: str, title: str, body: str, parent_id: str | None = None
    ) -> RemotePage:
        payload: dict[str, Any] = {
            "type": "page",
            "title": title,
            "space": {"key": space_key},
            "body": {"storage": {"value": body, "representation": "storage"}},
        }
        if parent_id:
            payload["ancestors"] = [{"id": parent_id}]
        data = self._request(
            "POST", "rest/api/content", json=payload, params={"expand": self.PAGE_EXPAND}
        )
        return self._page(data)

    def update_page(
        self, page_id: str, title: str, body: str, version: int, message: str | None = None
    ) -> RemotePage:
        version_info: dict[str, Any] = {"number": version}
        if message:
            version_info["message"] = message
        payload = {
            "id": page_id,
            "type": "page",
            "title": title,
            "body": {"storage": {"value": body, "representation": "storage"}},
            "version": version_info,
        }
        data = self._request(
            "PUT",
            f"rest/api/content/{page_id}",
            json=payload,
            params={"expand": self.PAGE_EXPAND},
        )
        return self._page(data)

    def _paginate(self, url: str, params: dict[str, Any]) -> Iterator[dict[str, Any]]:
        start, limit = 0, 100
        while True:
            data = self._request("GET", url, params={**params, "start": start, "limit": limit})
            results = data.get("results", [])
            yield from results
            if not data.get("_links", {}).get("next") or not results:
                return
            start += len(results)

    def get_children(self, page_id: str) -> list[PageRef]:
        return [
            PageRef(str(r["id"]), r["title"])
            for r in self._paginate(f"rest/api/content/{page_id}/child/page", {})
        ]

    def get_space_root_pages(self, space_key: str) -> list[PageRef]:
        return [
            PageRef(str(r["id"]), r["title"])
            for r in self._paginate(f"rest/api/space/{space_key}/content/page", {"depth": "root"})
        ]


class V2Client(ConfluenceClient):
    """REST API v2: Confluence Cloud. ``base_url`` is ``https://<site>.atlassian.net/wiki``."""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._space_keys: dict[str, str] = {}  # id -> key
        self._space_ids: dict[str, str] = {}  # key -> id

    def _space_key(self, space_id: str | None) -> str | None:
        if not space_id:
            return None
        if space_id not in self._space_keys:
            data = self._request("GET", f"api/v2/spaces/{space_id}")
            self._remember_space(str(data["id"]), data["key"])
        return self._space_keys[space_id]

    def _space_id(self, space_key: str) -> str:
        if space_key not in self._space_ids:
            data = self._request("GET", "api/v2/spaces", params={"keys": space_key})
            results = data.get("results", [])
            if not results:
                raise NotFoundError(f"space {space_key!r} not found")
            self._remember_space(str(results[0]["id"]), results[0]["key"])
        return self._space_ids[space_key]

    def _remember_space(self, space_id: str, key: str) -> None:
        self._space_keys[space_id] = key
        self._space_ids[key] = space_id

    def _page(self, data: dict[str, Any]) -> RemotePage:
        parent = data.get("parentId")
        return RemotePage(
            id=str(data["id"]),
            title=data["title"],
            version=int(data["version"]["number"]),
            body=data.get("body", {}).get("storage", {}).get("value", ""),
            space_key=self._space_key(str(data["spaceId"]) if data.get("spaceId") else None),
            parent_id=str(parent) if parent else None,
        )

    def get_page(self, page_id: str) -> RemotePage:
        data = self._request("GET", f"api/v2/pages/{page_id}", params={"body-format": "storage"})
        return self._page(data)

    def create_page(
        self, space_key: str, title: str, body: str, parent_id: str | None = None
    ) -> RemotePage:
        payload: dict[str, Any] = {
            "spaceId": self._space_id(space_key),
            "status": "current",
            "title": title,
            "body": {"representation": "storage", "value": body},
        }
        if parent_id:
            payload["parentId"] = parent_id
        data = self._request("POST", "api/v2/pages", json=payload)
        # re-read so the body is guaranteed to be in storage format
        return self.get_page(str(data["id"]))

    def update_page(
        self, page_id: str, title: str, body: str, version: int, message: str | None = None
    ) -> RemotePage:
        version_info: dict[str, Any] = {"number": version}
        if message:
            version_info["message"] = message
        payload = {
            "id": page_id,
            "status": "current",
            "title": title,
            "body": {"representation": "storage", "value": body},
            "version": version_info,
        }
        self._request("PUT", f"api/v2/pages/{page_id}", json=payload)
        return self.get_page(page_id)

    def _paginate(self, url: str, params: dict[str, Any]) -> Iterator[dict[str, Any]]:
        next_url: str | None = url
        next_params: dict[str, Any] | None = {**params, "limit": 250}
        while next_url:
            data = self._request("GET", next_url, params=next_params)
            yield from data.get("results", [])
            link = data.get("_links", {}).get("next")
            # "next" is a server-relative path such as /wiki/api/v2/...?cursor=...
            next_url = urljoin(str(self._http.base_url), link) if link else None
            next_params = None

    def get_children(self, page_id: str) -> list[PageRef]:
        return [
            PageRef(str(r["id"]), r["title"])
            for r in self._paginate(f"api/v2/pages/{page_id}/children", {})
        ]

    def get_space_root_pages(self, space_key: str) -> list[PageRef]:
        space_id = self._space_id(space_key)
        return [
            PageRef(str(r["id"]), r["title"])
            for r in self._paginate(
                f"api/v2/spaces/{space_id}/pages", {"depth": "root", "status": "current"}
            )
        ]


def create_client(
    config: Config, token: str, transport: httpx.BaseTransport | None = None
) -> ConfluenceClient:
    auth: httpx.Auth | None = None
    headers: dict[str, str] = {}
    if config.resolved_auth == "basic":
        username = config.resolved_username
        if not username:
            raise ConfluenceError("basic auth needs a username (config 'username' or env)")
        auth = httpx.BasicAuth(username, token)
    else:
        headers["Authorization"] = f"Bearer {token}"
    cls = V2Client if config.resolved_api == "v2" else V1Client
    return cls(config.url, auth=auth, headers=headers, transport=transport)

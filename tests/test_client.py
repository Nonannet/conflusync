import json

import httpx
import pytest

from conflusync.client import (
    NotFoundError,
    V1Client,
    V2Client,
    VersionConflictError,
    create_client,
)
from conflusync.workspace import Config


class Recorder:
    def __init__(self, routes):
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = (request.method, request.url.path)
        if key not in self.routes:
            return httpx.Response(404, json={"message": "nope"})
        handler = self.routes[key]
        return handler(request) if callable(handler) else httpx.Response(200, json=handler)


V1_PAGE = {
    "id": "42",
    "title": "Hello",
    "version": {"number": 7},
    "space": {"key": "DEV"},
    "ancestors": [{"id": "1"}, {"id": "10"}],
    "body": {"storage": {"value": "<p>hi</p>"}},
}

V2_PAGE = {
    "id": "42",
    "title": "Hello",
    "spaceId": "99",
    "parentId": "10",
    "version": {"number": 7},
    "body": {"storage": {"value": "<p>hi</p>"}},
}


def v1(routes):
    rec = Recorder(routes)
    return V1Client("https://wiki.corp/confluence", transport=httpx.MockTransport(rec)), rec


def v2(routes):
    rec = Recorder(routes)
    return V2Client("https://x.atlassian.net/wiki", transport=httpx.MockTransport(rec)), rec


def test_v1_get_page():
    client, rec = v1({("GET", "/confluence/rest/api/content/42"): V1_PAGE})
    page = client.get_page("42")
    assert (page.id, page.title, page.version, page.space_key, page.parent_id) == (
        "42", "Hello", 7, "DEV", "10",
    )  # fmt: skip
    assert page.body == "<p>hi</p>"
    assert rec.requests[0].url.params["expand"] == V1Client.PAGE_EXPAND


def test_v1_update_page_payload():
    client, rec = v1({("PUT", "/confluence/rest/api/content/42"): V1_PAGE})
    client.update_page("42", "Hello", "<p>x</p>", 8, "msg")
    payload = json.loads(rec.requests[0].content)
    assert payload == {
        "id": "42",
        "type": "page",
        "title": "Hello",
        "body": {"storage": {"value": "<p>x</p>", "representation": "storage"}},
        "version": {"number": 8, "message": "msg"},
    }


def test_v1_create_with_parent():
    client, rec = v1({("POST", "/confluence/rest/api/content"): V1_PAGE})
    client.create_page("DEV", "Hello", "<p>x</p>", "10")
    payload = json.loads(rec.requests[0].content)
    assert payload["space"] == {"key": "DEV"}
    assert payload["ancestors"] == [{"id": "10"}]


def test_v1_children_pagination():
    def children(request):
        start = int(request.url.params["start"])
        if start == 0:
            return httpx.Response(
                200, json={"results": [{"id": 1, "title": "a"}], "_links": {"next": "/x"}}
            )
        return httpx.Response(200, json={"results": [{"id": 2, "title": "b"}], "_links": {}})

    client, _ = v1({("GET", "/confluence/rest/api/content/42/child/page"): children})
    assert [c.id for c in client.get_children("42")] == ["1", "2"]


def test_v2_get_page_resolves_space_key():
    client, rec = v2(
        {
            ("GET", "/wiki/api/v2/pages/42"): V2_PAGE,
            ("GET", "/wiki/api/v2/spaces/99"): {"id": "99", "key": "DEV"},
        }
    )
    page = client.get_page("42")
    assert (page.space_key, page.parent_id, page.version) == ("DEV", "10", 7)
    assert rec.requests[0].url.params["body-format"] == "storage"
    client.get_page("42")
    assert sum(r.url.path.endswith("/spaces/99") for r in rec.requests) == 1  # cached


def test_v2_update_and_create_payloads():
    client, rec = v2(
        {
            ("GET", "/wiki/api/v2/pages/42"): V2_PAGE,
            ("PUT", "/wiki/api/v2/pages/42"): V2_PAGE,
            ("POST", "/wiki/api/v2/pages"): {"id": "42"},
            ("GET", "/wiki/api/v2/spaces"): {"results": [{"id": "99", "key": "DEV"}]},
            ("GET", "/wiki/api/v2/spaces/99"): {"id": "99", "key": "DEV"},
        }
    )
    client.update_page("42", "Hello", "<p>x</p>", 8)
    put = next(r for r in rec.requests if r.method == "PUT")
    assert json.loads(put.content) == {
        "id": "42",
        "status": "current",
        "title": "Hello",
        "body": {"representation": "storage", "value": "<p>x</p>"},
        "version": {"number": 8},
    }
    client.create_page("DEV", "New", "<p>n</p>", "10")
    post = next(r for r in rec.requests if r.method == "POST")
    assert json.loads(post.content) == {
        "spaceId": "99",
        "status": "current",
        "title": "New",
        "parentId": "10",
        "body": {"representation": "storage", "value": "<p>n</p>"},
    }


def test_v2_cursor_pagination():
    def children(request):
        if "cursor" not in request.url.params:
            return httpx.Response(
                200,
                json={
                    "results": [{"id": "1", "title": "a"}],
                    "_links": {"next": "/wiki/api/v2/pages/42/children?cursor=abc"},
                },
            )
        return httpx.Response(200, json={"results": [{"id": "2", "title": "b"}], "_links": {}})

    client, rec = v2({("GET", "/wiki/api/v2/pages/42/children"): children})
    assert [c.id for c in client.get_children("42")] == ["1", "2"]
    assert (
        str(rec.requests[1].url)
        == "https://x.atlassian.net/wiki/api/v2/pages/42/children?cursor=abc"
    )


def test_errors():
    client, _ = v2({("PUT", "/wiki/api/v2/pages/42"): lambda r: httpx.Response(409, json={})})
    with pytest.raises(VersionConflictError):
        client.update_page("42", "t", "b", 2)
    with pytest.raises(NotFoundError):
        client.get_page("nope")


@pytest.mark.parametrize(
    ("config", "cls", "header"),
    [
        (Config(url="https://x.atlassian.net/wiki", username="me@x.y"), V2Client, "Basic "),
        (Config(url="https://wiki.corp"), V1Client, "Bearer tok"),
        (Config(url="https://x.atlassian.net/wiki", api="v1", username="u"), V1Client, "Basic "),
    ],
)
def test_create_client(config, cls, header):
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("Authorization", "")
        return httpx.Response(200, json={"results": []})

    client = create_client(config, "tok", transport=httpx.MockTransport(handler))
    assert type(client) is cls
    client.get_children("1")
    assert seen["auth"].startswith(header)

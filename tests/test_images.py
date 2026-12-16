import json

import httpx
import pytest

from conflusync import document
from conflusync.client import V1Client, V2Client
from conflusync.convert import (
    attachment_name,
    local_image_refs,
    localize_images,
    markdown_to_storage,
    normalize,
)
from conflusync.sync import Action, Mode, Status, SyncError

PNG = b"\x89PNG\r\n\x1a\nfake"


# --------------------------------------------------------------------------- conversion
def test_local_image_refs_skip_urls_and_code():
    md = (
        "![a](img/a.png) ![b](https://x.y/b.png) ![c](<my pic.png>)\n\n"
        "```\n![d](d.png)\n```\n\n![a again](img/a.png)\n"
    )
    assert local_image_refs(md) == ["img/a.png", "my%20pic.png"]


def test_attachment_name():
    assert attachment_name("img/sub/my%20pic.png") == "my pic.png"
    assert attachment_name("img\\a.png") == "a.png"


def test_relative_image_becomes_attachment():
    assert markdown_to_storage("![Alt](img/my%20pic.png)\n") == (
        '<p><ac:image ac:alt="Alt"><ri:attachment ri:filename="my pic.png" /></ac:image></p>\n'
    )
    assert normalize("![Alt](img/my%20pic.png)\n") == "![Alt](my%20pic.png)\n"


def test_localize_images():
    remote = "![x](a.png) and ![y](other.png) ![z](https://e.com/a.png)\n"
    assert localize_images(remote, ["img/a.png"]) == (
        "![x](img/a.png) and ![y](other.png) ![z](https://e.com/a.png)\n"
    )


# --------------------------------------------------------------------------- sync
def make_page(tmp_path, body, title="Pics"):
    path = tmp_path / "pics.md"
    document.write(path, document.Document({"title": title, "confluence": {}}, body))
    return path


def write_image(tmp_path, rel="img/a.png", data=PNG):
    image = tmp_path / rel
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(data)
    return image


def run(engine, mode, path):
    (result,) = engine.run(mode, [path])
    return result


def test_create_uploads_images(engine, fake, tmp_path):
    write_image(tmp_path)
    path = make_page(tmp_path, "![A](img/a.png)\n")
    result = run(engine, Mode.SYNC, path)
    assert result.action is Action.CREATED
    assert "1 image(s) uploaded" in result.detail
    page_id = document.read(path).page_id
    assert fake.attachments[page_id] == {"a.png": PNG}
    assert fake.uploads == [(page_id, "a.png", "image/png")]
    assert 'ri:filename="a.png"' in fake.pages[page_id].body
    # nothing changed -> nothing uploaded again
    assert run(engine, Mode.SYNC, path).action is Action.UNCHANGED
    assert len(fake.uploads) == 1


def test_changed_image_is_uploaded_without_new_page_version(engine, fake, tmp_path):
    image = write_image(tmp_path)
    path = make_page(tmp_path, "![A](img/a.png)\n")
    run(engine, Mode.SYNC, path)
    page_id = document.read(path).page_id
    image.write_bytes(PNG + b"v2")
    assert next(engine.status([path]))[1] is Status.LOCAL_CHANGED
    result = run(engine, Mode.PUSH, path)
    assert (result.action, result.detail) == (Action.PUSHED, "1 image(s) uploaded")
    assert fake.attachments[page_id]["a.png"] == PNG + b"v2"
    assert fake.pages[page_id].version == 1
    assert run(engine, Mode.SYNC, path).action is Action.UNCHANGED


def test_new_image_with_text_change(engine, fake, tmp_path):
    write_image(tmp_path)
    path = make_page(tmp_path, "![A](img/a.png)\n")
    run(engine, Mode.SYNC, path)
    write_image(tmp_path, "img/b.png", b"b")
    doc = document.read(path)
    doc.body += "\n![B](img/b.png)\n"
    document.write(path, doc)
    result = run(engine, Mode.SYNC, path)
    assert (result.action, result.detail) == (Action.PUSHED, "v2, 1 image(s) uploaded")
    assert [u[1] for u in fake.uploads] == ["a.png", "b.png"]


def test_pull_keeps_local_image_paths(engine, fake, tmp_path):
    write_image(tmp_path)
    path = make_page(tmp_path, "Intro.\n\n![A](img/a.png)\n")
    run(engine, Mode.SYNC, path)
    page_id = document.read(path).page_id
    fake.edit(page_id, "New intro.\n\n![A](a.png)\n")
    assert run(engine, Mode.PULL, path).action is Action.PULLED
    assert document.read(path).body == "New intro.\n\n![A](img/a.png)\n"
    assert run(engine, Mode.SYNC, path).action is Action.UNCHANGED


def test_merge_keeps_local_image_paths(engine, fake, tmp_path):
    write_image(tmp_path)
    path = make_page(tmp_path, "Intro.\n\n![A](img/a.png)\n\nEnd.\n")
    run(engine, Mode.SYNC, path)
    page_id = document.read(path).page_id
    doc = document.read(path)
    doc.body = doc.body.replace("End.", "Local end.")
    document.write(path, doc)
    fake.edit(page_id, "Remote intro.\n\n![A](a.png)\n\nEnd.\n")
    assert run(engine, Mode.SYNC, path).action is Action.MERGED
    assert document.read(path).body == "Remote intro.\n\n![A](img/a.png)\n\nLocal end.\n"


def test_missing_image_file_is_assumed_to_be_an_attachment(engine, fake, tmp_path):
    path = make_page(tmp_path, "![A](existing.png)\n")
    assert run(engine, Mode.SYNC, path).action is Action.CREATED
    assert fake.uploads == []


def test_image_outside_workspace_is_refused(engine, fake, tmp_path):
    write_image(tmp_path.parent, "outside.png")
    path = make_page(tmp_path, "![A](../outside.png)\n")
    run(engine, Mode.SYNC, path)  # creates the page, then refuses the upload
    result = run(engine, Mode.SYNC, path)
    assert result.action is Action.ERROR
    assert "outside the workspace" in result.detail
    assert fake.uploads == []


def test_duplicate_image_names_are_refused(engine, tmp_path):
    write_image(tmp_path, "a/x.png", b"1")
    write_image(tmp_path, "b/x.png", b"2")
    path = make_page(tmp_path, "![](a/x.png) ![](b/x.png)\n")
    with pytest.raises(SyncError, match="two different images"):
        engine._local_images(path, document.read(path).body)


# --------------------------------------------------------------------------- client
@pytest.mark.parametrize(
    ("cls", "base"),
    [(V1Client, "https://wiki.corp"), (V2Client, "https://x.atlassian.net/wiki")],
)
@pytest.mark.parametrize("exists", [False, True])
def test_upload_attachment(cls, base, exists):
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "GET":
            results = [{"id": "att9"}] if exists else []
            return httpx.Response(200, json={"results": results})
        return httpx.Response(200, json={"results": [{"id": "att9"}]})

    client = cls(base, transport=httpx.MockTransport(handler))
    client.upload_attachment("42", "a b.png", PNG, "image/png")
    get, post = requests
    prefix = httpx.URL(base).path.rstrip("/")
    assert get.url.path == f"{prefix}/rest/api/content/42/child/attachment"
    assert get.url.params["filename"] == "a b.png"
    expected = "/rest/api/content/42/child/attachment" + ("/att9/data" if exists else "")
    assert post.url.path == prefix + expected
    assert post.headers["X-Atlassian-Token"] == "no-check"
    body = post.read()
    assert b'filename="a b.png"' in body and PNG in body and b"minorEdit" in body
    assert json.loads(json.dumps(post.headers["content-type"])).startswith("multipart/form-data")


# --------------------------------------------------------------------------- download
def test_clone_downloads_attachment_images(engine, fake, tmp_path):
    page_id = fake.add("Pics", "Look:\n\n![A](my%20pic.png)\n")
    fake.put_attachment(page_id, "my pic.png", PNG)
    (result,) = engine.clone(tmp_path, page_id=page_id)
    assert result.detail == "v1, 1 image(s) downloaded"
    path = tmp_path / "pics.md"
    assert document.read(path).body == "Look:\n\n![A](pics.assets/my%20pic.png)\n"
    assert (tmp_path / "pics.assets" / "my pic.png").read_bytes() == PNG
    # downloaded images are neither changes nor uploads, and are not fetched again
    assert next(engine.status([path]))[1] is Status.UP_TO_DATE
    assert run(engine, Mode.SYNC, path).action is Action.UNCHANGED
    assert fake.uploads == [] and len(fake.downloads) == 1


def test_attachment_replaced_on_confluence_is_downloaded(engine, fake, tmp_path):
    page_id = fake.add("Pics", "![A](a.png)\n")
    fake.put_attachment(page_id, "a.png", PNG)
    list(engine.clone(tmp_path, page_id=page_id))
    path = tmp_path / "pics.md"
    fake.put_attachment(page_id, "a.png", b"new")  # page version unchanged
    assert run(engine, Mode.PUSH, path).action is Action.UNCHANGED  # push never downloads
    result = run(engine, Mode.PULL, path)
    assert (result.action, result.detail) == (Action.PULLED, "1 image(s) downloaded")
    assert (tmp_path / "pics.assets" / "a.png").read_bytes() == b"new"
    assert run(engine, Mode.SYNC, path).action is Action.UNCHANGED


def test_pull_downloads_into_existing_local_path(engine, fake, tmp_path):
    write_image(tmp_path)
    path = make_page(tmp_path, "Intro.\n\n![A](img/a.png)\n")
    run(engine, Mode.SYNC, path)
    page_id = document.read(path).page_id
    fake.edit(page_id, "New intro.\n\n![A](a.png)\n")
    fake.put_attachment(page_id, "a.png", b"remote")
    result = run(engine, Mode.PULL, path)
    assert (result.action, result.detail) == (Action.PULLED, "v2, 1 image(s) downloaded")
    assert (tmp_path / "img" / "a.png").read_bytes() == b"remote"
    assert document.read(path).body == "New intro.\n\n![A](img/a.png)\n"
    assert not (tmp_path / "pics.assets").exists()
    assert run(engine, Mode.SYNC, path).action is Action.UNCHANGED


def test_new_image_added_on_confluence(engine, fake, tmp_path):
    path = make_page(tmp_path, "Text.\n")
    run(engine, Mode.SYNC, path)
    page_id = document.read(path).page_id
    fake.edit(page_id, "Text.\n\n![B](b.png)\n")
    fake.put_attachment(page_id, "b.png", b"b")
    run(engine, Mode.SYNC, path)
    assert document.read(path).body == "Text.\n\n![B](pics.assets/b.png)\n"
    assert (tmp_path / "pics.assets" / "b.png").read_bytes() == b"b"


def test_image_changed_on_both_sides_keeps_local(engine, fake, tmp_path):
    image = write_image(tmp_path)
    path = make_page(tmp_path, "Intro.\n\n![A](img/a.png)\n\nEnd.\n")
    run(engine, Mode.SYNC, path)
    page_id = document.read(path).page_id
    image.write_bytes(b"local")
    fake.edit(page_id, "Remote intro.\n\n![A](a.png)\n\nEnd.\n")
    fake.put_attachment(page_id, "a.png", b"remote")
    result = run(engine, Mode.SYNC, path)
    assert result.action is Action.MERGED
    assert image.read_bytes() == b"local"
    assert fake.attachments[page_id]["a.png"] == b"local"  # pushed with the merge


def test_upload_returns_version_and_skips_redownload(engine, fake, tmp_path):
    write_image(tmp_path)
    path = make_page(tmp_path, "![A](img/a.png)\n")
    run(engine, Mode.SYNC, path)
    assert run(engine, Mode.PULL, path).action is Action.UNCHANGED
    assert fake.downloads == []


def test_client_list_and_download_attachments():
    def handler(request):
        if request.url.path == "/wiki/rest/api/content/42/child/attachment":
            assert request.url.params["expand"] == "version"
            return httpx.Response(200, json={"results": [{
                "id": "att1", "title": "a b.png", "version": {"number": 3},
                "_links": {"download": "/download/attachments/42/a%20b.png?version=3"},
            }], "_links": {}})  # fmt: skip
        if request.url.path == "/wiki/download/attachments/42/a b.png":
            return httpx.Response(302, headers={"Location": "https://media.example/blob"})
        if request.url.host == "media.example":
            assert "authorization" not in request.headers  # credentials not forwarded
            return httpx.Response(200, content=PNG)
        return httpx.Response(404)

    client = V2Client(
        "https://x.atlassian.net/wiki",
        auth=httpx.BasicAuth("u", "t"),
        transport=httpx.MockTransport(handler),
    )
    (attachment,) = client.list_attachments("42")
    assert (attachment.filename, attachment.version) == ("a b.png", 3)
    assert client.download_attachment(attachment) == PNG


def test_client_upload_returns_version():
    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"results": [{"id": "att9"}]})
        return httpx.Response(200, json={"id": "att9", "version": {"number": 5}})

    client = V1Client("https://wiki.corp", transport=httpx.MockTransport(handler))
    assert client.upload_attachment("42", "a.png", PNG) == 5

from pathlib import Path

import pytest

from conflusync import document
from conflusync.sync import Action, Mode, Status, SyncEngine, SyncError

BODY = "# Guide\n\nIntro paragraph.\n\nMiddle paragraph.\n\nLast paragraph.\n"


def clone_one(engine: SyncEngine, fake, tmp_path: Path) -> tuple[str, Path]:
    page_id = fake.add("Guide", BODY)
    results = list(engine.clone(tmp_path, page_id=page_id))
    assert [r.action for r in results] == [Action.PULLED]
    return page_id, tmp_path / "guide.md"


def edit_local(path: Path, old: str, new: str) -> None:
    doc = document.read(path)
    doc.body = doc.body.replace(old, new)
    document.write(path, doc)


def run(engine, mode, path, **kw):
    (result,) = engine.run(mode, [path], **kw)
    return result


def test_clone_writes_front_matter(engine, fake, tmp_path):
    page_id, path = clone_one(engine, fake, tmp_path)
    doc = document.read(path)
    assert doc.title == "Guide"
    assert doc.meta["confluence"] == {"page_id": page_id, "space": "DEV", "version": 1}
    assert doc.body == BODY
    assert run(engine, Mode.SYNC, path).action is Action.UNCHANGED


def test_clone_tree(engine, fake, tmp_path):
    root = fake.add("Root", "root\n")
    fake.add("Child", "child\n", parent=root)
    list(engine.clone(tmp_path, space="DEV"))
    child = tmp_path / "root" / "child.md"
    assert document.read(child).confluence["parent_id"] == root


def test_push_local_change(engine, fake, tmp_path):
    page_id, path = clone_one(engine, fake, tmp_path)
    edit_local(path, "Intro", "New intro")
    assert next(engine.status([path]))[1] is Status.LOCAL_CHANGED
    result = run(engine, Mode.PUSH, path, message="msg")
    assert result.action is Action.PUSHED
    assert fake.pages[page_id].version == 2
    assert "New intro" in fake.pages[page_id].body
    assert document.read(path).confluence["version"] == 2
    assert run(engine, Mode.SYNC, path).action is Action.UNCHANGED


def test_formatting_only_change_is_not_a_change(engine, fake, tmp_path):
    _, path = clone_one(engine, fake, tmp_path)
    edit_local(path, "Intro paragraph.", "Intro\nparagraph.")  # soft wrap only
    assert next(engine.status([path]))[1] is Status.UP_TO_DATE


def test_pull_remote_change(engine, fake, tmp_path):
    page_id, path = clone_one(engine, fake, tmp_path)
    fake.edit(page_id, BODY.replace("Last", "Final"), title="Guide v2")
    assert next(engine.status([path]))[1] is Status.REMOTE_CHANGED
    assert run(engine, Mode.PUSH, path).action is Action.SKIPPED
    assert run(engine, Mode.PULL, path).action is Action.PULLED
    doc = document.read(path)
    assert "Final paragraph." in doc.body
    assert doc.title == "Guide v2"
    assert doc.confluence["version"] == 2


def test_sync_merges_non_overlapping_changes(engine, fake, tmp_path):
    page_id, path = clone_one(engine, fake, tmp_path)
    edit_local(path, "Intro", "Local intro")
    fake.edit(page_id, BODY.replace("Last", "Remote last"))
    assert next(engine.status([path]))[1] is Status.BOTH_CHANGED
    result = run(engine, Mode.SYNC, path)
    assert result.action is Action.MERGED, result.detail
    body = document.read(path).body
    assert "Local intro" in body and "Remote last" in body
    assert fake.pages[page_id].version == 3
    assert "Local intro" in fake.pages[page_id].body
    assert run(engine, Mode.SYNC, path).action is Action.UNCHANGED


def test_pull_merges_without_pushing(engine, fake, tmp_path):
    page_id, path = clone_one(engine, fake, tmp_path)
    edit_local(path, "Intro", "Local intro")
    fake.edit(page_id, BODY.replace("Last", "Remote last"))
    assert run(engine, Mode.PULL, path).action is Action.MERGED
    assert fake.pages[page_id].version == 2  # nothing pushed
    assert next(engine.status([path]))[1] is Status.LOCAL_CHANGED
    assert run(engine, Mode.PUSH, path).action is Action.PUSHED


def test_conflict_then_resolve_manually(engine, fake, tmp_path):
    page_id, path = clone_one(engine, fake, tmp_path)
    edit_local(path, "Middle", "Local middle")
    fake.edit(page_id, BODY.replace("Middle", "Remote middle"))
    result = run(engine, Mode.SYNC, path)
    assert result.action is Action.CONFLICT
    body = document.read(path).body
    assert "<<<<<<< local\nLocal middle paragraph.\n=======\nRemote middle paragraph.\n" in body
    # still conflicted on the next run, nothing pushed
    assert run(engine, Mode.SYNC, path).action is Action.CONFLICT
    assert fake.pages[page_id].version == 2
    with pytest.raises(SyncError, match="markers"):
        engine.resolve(path, "manual")

    doc = document.read(path)
    start, end = doc.body.index("<<<<<<<"), doc.body.index(">>>>>>> remote\n")
    doc.body = doc.body[:start] + "Both middles.\n" + doc.body[end + len(">>>>>>> remote\n") :]
    document.write(path, doc)
    engine.resolve(path, "manual")
    assert run(engine, Mode.SYNC, path).action is Action.PUSHED
    assert "Both middles." in fake.pages[page_id].body
    assert fake.pages[page_id].version == 3


@pytest.mark.parametrize(("strategy", "expected"), [("ours", "Local"), ("theirs", "Remote")])
def test_resolve_ours_theirs(engine, fake, tmp_path, strategy, expected):
    page_id, path = clone_one(engine, fake, tmp_path)
    edit_local(path, "Middle", "Local middle")
    fake.edit(page_id, BODY.replace("Middle", "Remote middle"))
    run(engine, Mode.SYNC, path)
    engine.resolve(path, strategy)
    assert f"{expected} middle" in document.read(path).body
    action = run(engine, Mode.SYNC, path).action
    assert action is (Action.PUSHED if strategy == "ours" else Action.UNCHANGED)
    assert f"{expected} middle" in fake.pages[page_id].body


def test_title_conflict(engine, fake, tmp_path):
    page_id, path = clone_one(engine, fake, tmp_path)
    doc = document.read(path)
    doc.title = "Local title"
    document.write(path, doc)
    fake.edit(page_id, title="Remote title")
    result = run(engine, Mode.SYNC, path)
    assert result.action is Action.CONFLICT
    assert "title" in result.detail


def test_create_new_page_with_inferred_parent(engine, fake, tmp_path):
    root_id, root_path = clone_one(engine, fake, tmp_path)
    child = root_path.parent / "guide" / "install.md"
    document.write(child, document.Document({"title": "Install", "confluence": {}}, "Steps\n"))
    result = run(engine, Mode.SYNC, child)
    assert result.action is Action.CREATED
    doc = document.read(child)
    new_id = doc.page_id
    assert fake.pages[new_id].parent_id == root_id
    assert fake.pages[new_id].space_key == "DEV"
    assert doc.confluence["version"] == 1
    assert run(engine, Mode.SYNC, child).action is Action.UNCHANGED


def test_force_push_overwrites_remote(engine, fake, tmp_path):
    page_id, path = clone_one(engine, fake, tmp_path)
    edit_local(path, "Middle", "Local middle")
    fake.edit(page_id, BODY.replace("Middle", "Remote middle"))
    assert run(engine, Mode.PUSH, path).action is Action.SKIPPED
    assert run(engine, Mode.PUSH, path, force=True).action is Action.PUSHED
    assert "Local middle" in fake.pages[page_id].body


def test_remote_deleted(engine, fake, tmp_path):
    page_id, path = clone_one(engine, fake, tmp_path)
    del fake.pages[page_id]
    assert next(engine.status([path]))[1] is Status.REMOTE_DELETED
    assert run(engine, Mode.SYNC, path).action is Action.ERROR


def test_diff_sides(engine, fake, tmp_path):
    page_id, path = clone_one(engine, fake, tmp_path)
    edit_local(path, "Intro", "Local intro")
    fake.edit(page_id, BODY.replace("Last", "Remote last"))
    [(remote, local, label_r, label_l)] = engine.diff_sides(path, "remote")
    assert label_r == "remote v2" and label_l == "local"
    assert "Remote last" in remote and "Local intro" in local
    base_local, base_remote = engine.diff_sides(path, "base")
    assert "Local intro" in base_local[1] and "Remote last" in base_remote[1]


def test_discover_ignores_unmanaged_and_hidden(engine, workspace, tmp_path):
    (tmp_path / "README.md").write_text("# readme\n", encoding="utf-8")
    hidden = tmp_path / ".hidden" / "x.md"
    hidden.parent.mkdir()
    hidden.write_text("---\nconfluence: {}\n---\nx\n", encoding="utf-8")
    managed = tmp_path / "page.md"
    managed.write_text("---\ntitle: P\nconfluence: {}\n---\nx\n", encoding="utf-8")
    assert engine.discover() == [managed.resolve()]


def test_state_persists(engine, fake, tmp_path, workspace):
    page_id, _ = clone_one(engine, fake, tmp_path)
    from conflusync.workspace import Workspace

    reloaded = Workspace(tmp_path)
    assert reloaded.state.pages[page_id].version == 1
    assert reloaded.read_base(page_id) == BODY

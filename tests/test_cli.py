import pytest
from typer.testing import CliRunner

from conflusync import cli, document

runner = CliRunner()


@pytest.fixture
def cli_env(tmp_path, monkeypatch, fake):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CONFLUSYNC_TOKEN", "secret")
    monkeypatch.setattr(cli, "create_client", lambda config, token: fake)
    result = runner.invoke(
        cli.app, ["init", "--url", "https://x.atlassian.net/wiki", "--space", "DEV",
                  "--username", "me@x.y"],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    return tmp_path


def invoke(*args):
    return runner.invoke(cli.app, list(args))


def test_full_workflow(cli_env, fake):
    page_id = fake.add("Guide", "# Guide\n\nOne.\n\nTwo.\n")
    result = invoke("clone", "--page", page_id)
    assert result.exit_code == 0, result.output
    path = cli_env / "guide.md"
    assert path.is_file()

    assert "up to date" in invoke("status").output

    doc = document.read(path)
    doc.body = doc.body.replace("One.", "Local one.")
    document.write(path, doc)
    fake.edit(page_id, "# Guide\n\nOne.\n\nRemote two.\n")

    diff = invoke("diff")
    assert diff.exit_code == 0, diff.output
    assert "+Local one." in diff.output and "-Remote two." in diff.output
    assert "changed on both sides" in invoke("status").output

    result = invoke("sync", "-m", "test")
    assert result.exit_code == 0, result.output
    assert "merged" in result.output
    assert "Remote two." in path.read_text(encoding="utf-8")


def test_conflict_exit_code_and_resolve(cli_env, fake):
    page_id = fake.add("Guide", "Text.\n")
    invoke("clone", "--page", page_id)
    path = cli_env / "guide.md"
    doc = document.read(path)
    doc.body = "Local.\n"
    document.write(path, doc)
    fake.edit(page_id, "Remote.\n")

    result = invoke("sync")
    assert result.exit_code == 1
    assert "conflict" in result.output

    result = invoke("resolve", "guide.md", "--theirs")
    assert result.exit_code == 0, result.output
    assert document.read(path).body == "Remote.\n"


def test_new_then_push_creates_page(cli_env, fake):
    result = invoke("new", ".", "--title", "Fresh Page")
    assert result.exit_code == 0, result.output
    result = invoke("push")
    assert result.exit_code == 0, result.output
    assert "created" in result.output
    (page,) = fake.pages.values()
    assert page.title == "Fresh Page"
    assert document.read(cli_env / "fresh-page.md").page_id == page.id


def test_missing_token(cli_env, monkeypatch):
    monkeypatch.delenv("CONFLUSYNC_TOKEN")
    result = invoke("status")
    assert result.exit_code == 2
    assert "CONFLUSYNC_TOKEN" in result.output


def test_version():
    result = invoke("--version")
    assert result.exit_code == 0
    assert result.output.startswith("conflusync ")

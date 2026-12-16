"""Command line interface."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from conflusync import __version__, document
from conflusync.client import ConfluenceClient, ConfluenceError, create_client
from conflusync.diff import print_diff
from conflusync.document import Document, DocumentError
from conflusync.sync import Action, Mode, Result, Status, SyncEngine, SyncError, slugify
from conflusync.workspace import TOKEN_ENV, Config, ConfigError, Workspace

app = typer.Typer(
    name="conflusync",
    help="Sync Confluence pages with local Markdown files (YAML front matter).",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()
err = Console(stderr=True)

_ACTION_STYLE = {
    Action.UNCHANGED: "dim",
    Action.PULLED: "cyan",
    Action.PUSHED: "green",
    Action.CREATED: "green",
    Action.MERGED: "magenta",
    Action.CONFLICT: "bold red",
    Action.SKIPPED: "yellow",
    Action.ERROR: "bold red",
}
_STATUS_STYLE = {
    Status.UP_TO_DATE: "dim",
    Status.LOCAL_CHANGED: "green",
    Status.REMOTE_CHANGED: "cyan",
    Status.BOTH_CHANGED: "magenta",
    Status.NEW: "green",
    Status.CONFLICT: "bold red",
    Status.REMOTE_DELETED: "bold red",
    Status.NO_BASE: "yellow",
    Status.ERROR: "bold red",
}

PathsArg = typer.Argument(None, help="Files or directories (default: whole workspace).")


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"conflusync {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False, "--version", callback=_version_callback, is_eager=True, help="Show the version."
    ),
) -> None:
    """Sync Confluence pages with local Markdown files."""


def _fail(message: str) -> None:
    err.print(f"[bold red]error:[/bold red] {message}")
    raise typer.Exit(2)


class _Session:
    def __init__(self) -> None:
        try:
            self.ws = Workspace.find()
            self.client: ConfluenceClient = create_client(self.ws.config, self.ws.token())
        except (ConfigError, ConfluenceError) as exc:
            _fail(str(exc))
        self.engine = SyncEngine(self.ws, self.client)

    def __enter__(self) -> _Session:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.client.close()
        if isinstance(exc, (SyncError, ConfluenceError, DocumentError, ConfigError)):
            _fail(str(exc))


def _report(results: Iterable[Result]) -> None:
    counts: dict[Action, int] = {}
    for result in results:
        counts[result.action] = counts.get(result.action, 0) + 1
        style = _ACTION_STYLE[result.action]
        detail = f"  [dim]{result.detail}[/dim]" if result.detail else ""
        console.print(f"[{style}]{result.action.value:>9}[/{style}]  {result.path}{detail}")
    if not counts:
        console.print("[dim]no managed files found[/dim]")
        return
    summary = ", ".join(f"{n} {a.value}" for a, n in counts.items())
    console.print(f"\n{summary}")
    if counts.get(Action.CONFLICT) or counts.get(Action.ERROR):
        if counts.get(Action.CONFLICT):
            console.print(
                "[red]Conflicts were written into the files with <<<<<<< / >>>>>>> markers.[/red]\n"
                "Edit them and run [bold]conflusync resolve FILE[/bold], or use "
                "[bold]--ours[/bold] / [bold]--theirs[/bold]."
            )
        raise typer.Exit(1)


# --------------------------------------------------------------------------- init
@app.command()
def init(
    url: str = typer.Option(
        ...,
        prompt="Confluence URL (Cloud: https://SITE.atlassian.net/wiki)",
        help="Base URL. Cloud: https://SITE.atlassian.net/wiki",
    ),
    space: str = typer.Option(None, help="Default space key for new pages."),
    api: str = typer.Option("auto", help="REST API: auto, v1 (Server/DC) or v2 (Cloud)."),
    auth: str = typer.Option("auto", help="auto, basic (user + token) or bearer (PAT)."),
    username: str = typer.Option(
        None, help="User for basic auth (Cloud: your e-mail). Not needed for PATs."
    ),
    directory: Path = typer.Option(Path("."), "--dir", help="Workspace root."),
) -> None:
    """Create a workspace (.conflusync/config.yaml) in the current directory."""
    config = Config(url=url.rstrip("/"), space=space, api=api, auth=auth, username=username)
    try:
        ws = Workspace.init(directory, config)
    except ConfigError as exc:
        _fail(str(exc))
    console.print(f"[green]initialized[/green] {ws.dir}")
    console.print(
        f"API: [bold]{config.resolved_api}[/bold], auth: [bold]{config.resolved_auth}[/bold]. "
        f"Set [bold]{TOKEN_ENV}[/bold] to your API token / personal access token."
    )


# --------------------------------------------------------------------------- clone
@app.command()
def clone(
    space: str = typer.Option(None, "--space", "-s", help="Clone all pages of a space."),
    page: str = typer.Option(None, "--page", "-p", help="Clone a page (and its children)."),
    dest: Path = typer.Option(Path("."), "--dest", "-d", help="Target directory."),
    recursive: bool = typer.Option(True, "--recursive/--no-recursive", help="Include children."),
) -> None:
    """Download pages from Confluence into Markdown files."""
    if not space and not page:
        _fail("give --space or --page")
    with _Session() as s:
        dest = dest.resolve()
        if not dest.is_relative_to(s.ws.root):
            _fail(f"{dest} is outside the workspace {s.ws.root}")
        _report(s.engine.clone(dest, space=space, page_id=page, recursive=recursive))


# --------------------------------------------------------------------------- new
@app.command()
def new(
    path: Path = typer.Argument(..., help="File to create, or a directory."),
    title: str = typer.Option(..., "--title", "-t", help="Page title."),
    parent: str = typer.Option(None, "--parent", help="Parent page id."),
    space: str = typer.Option(None, "--space", "-s", help="Space key (default from config)."),
) -> None:
    """Create a local Markdown file for a new page (created on the next push/sync)."""
    if path.is_dir():
        path = path / f"{slugify(title)}.md"
    if path.exists():
        _fail(f"{path} already exists")
    section: dict[str, str] = {}
    if space:
        section["space"] = space
    if parent:
        section["parent_id"] = parent
    document.write(path, Document({"title": title, "confluence": section}, f"# {title}\n"))
    console.print(f"[green]created[/green] {path}")


# --------------------------------------------------------------------------- status
@app.command()
def status(paths: list[Path] = PathsArg) -> None:
    """Show which files changed locally, remotely or on both sides."""
    with _Session() as s:
        table = Table(box=None, pad_edge=False)
        table.add_column("status")
        table.add_column("file")
        table.add_column("page")
        table.add_column("version", style="dim")
        rows = 0
        for path, st, detail in s.engine.status(paths):
            rows += 1
            page_id = document.read(path).page_id or ""
            style = _STATUS_STYLE[st]
            table.add_row(f"[{style}]{st.value}[/{style}]", s.ws.rel(path), page_id, detail)
        if rows:
            console.print(table)
        else:
            console.print("[dim]no managed files found[/dim]")


# --------------------------------------------------------------------------- pull / push / sync
ForceOpt = typer.Option(False, "--force", "-f", help="Overwrite the other side.")
MessageOpt = typer.Option(None, "--message", "-m", help="Confluence version comment.")


@app.command()
def pull(paths: list[Path] = PathsArg, force: bool = ForceOpt) -> None:
    """Apply remote changes to local files (merging with local edits)."""
    with _Session() as s:
        _report(s.engine.run(Mode.PULL, paths, force=force))


@app.command()
def push(paths: list[Path] = PathsArg, force: bool = ForceOpt, message: str = MessageOpt) -> None:
    """Upload local changes; refuses if the page also changed remotely (unless --force)."""
    with _Session() as s:
        _report(s.engine.run(Mode.PUSH, paths, force=force, message=message))


@app.command()
def sync(paths: list[Path] = PathsArg, message: str = MessageOpt) -> None:
    """Pull and push in one go; merges changes made on both sides."""
    with _Session() as s:
        _report(s.engine.run(Mode.SYNC, paths, message=message))


# --------------------------------------------------------------------------- diff
@app.command()
def diff(
    paths: list[Path] = PathsArg,
    base: bool = typer.Option(
        False, "--base", "-b", help="Show local and remote changes since the last sync."
    ),
    side_by_side: bool = typer.Option(False, "--side-by-side", "-y", help="Two-column view."),
    context: int = typer.Option(3, "--context", "-U", help="Lines of context."),
) -> None:
    """Show differences between local files and Confluence (as Markdown)."""
    with _Session() as s:
        changed = False
        for path in s.engine.discover(paths):
            if not document.read(path).page_id:
                console.print(f"[green]new[/green] {s.ws.rel(path)} (not on Confluence yet)")
                continue
            for old, new_, label_old, label_new in s.engine.diff_sides(
                path, "base" if base else "remote"
            ):
                if old == new_:
                    continue
                rel = s.ws.rel(path)
                console.rule(f"{rel}: {label_old} -> {label_new}", align="left")
                print_diff(
                    console,
                    old,
                    new_,
                    f"{rel} ({label_old})",
                    f"{rel} ({label_new})",
                    side_by_side=side_by_side,
                    context=context,
                )
                changed = True
        if not changed:
            console.print("[dim]no differences[/dim]")


# --------------------------------------------------------------------------- resolve
@app.command()
def resolve(
    paths: list[Path] = typer.Argument(..., help="Conflicted files."),
    ours: bool = typer.Option(False, "--ours", help="Discard remote changes, keep local file."),
    theirs: bool = typer.Option(False, "--theirs", help="Discard local changes, take remote."),
) -> None:
    """Mark conflicts as resolved (after editing, or with --ours / --theirs)."""
    if ours and theirs:
        _fail("use either --ours or --theirs")
    strategy = "ours" if ours else "theirs" if theirs else "manual"
    try:
        ws = Workspace.find()
    except ConfigError as exc:
        _fail(str(exc))
    engine = SyncEngine(ws, None)  # type: ignore[arg-type]  # resolve works offline
    results = []
    for path in paths:
        try:
            results.append(engine.resolve(path, strategy))
        except (SyncError, DocumentError) as exc:
            results.append(Result(str(path), None, Action.ERROR, str(exc)))
    _report(results)

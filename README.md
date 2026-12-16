# conflusync

Two-way sync between **Confluence pages** and **local Markdown files** with a YAML front matter
header. Write docs in your editor and keep them in Git, while colleagues keep editing in Confluence.

- Works with **Confluence Cloud** (REST API v2) and **Server / Data Center** (REST API v1)
- **Three-way merge**: changes made on both sides are merged automatically when they don't overlap
- **Conflicts** that cannot be merged are written into the file with Git-style markers
- **Diffs** of local vs. remote, or of both sides vs. the last sync (unified or side-by-side)
- **Images**: local images are uploaded as page attachments, attachment images are downloaded
- Confluence macros, page links and complex tables are **kept verbatim**, never silently dropped

## Installation

```bash
pipx install conflusync     # or: pip install conflusync
```

Requires Python 3.10+.

## Quick start

```bash
mkdir docs && cd docs

# Confluence Cloud: user = your e-mail, token = API token
#   (https://id.atlassian.com/manage-profile/security/api-tokens)
conflusync init --url https://your-site.atlassian.net/wiki --space DEV --username you@example.com

# Server / Data Center: personal access token, no username needed
conflusync init --url https://confluence.example.com --space DEV

export CONFLUSYNC_TOKEN=...            # PowerShell: $env:CONFLUSYNC_TOKEN = "..."

conflusync clone --space DEV           # or: conflusync clone --page 123456
conflusync status
# ... edit files ...
conflusync diff
conflusync sync -m "Update install steps"
```

## Files

```markdown
---
title: Deployment Guide
confluence:
  page_id: "123456"
  space: DEV
  parent_id: "123000"
  version: 14
---

# Deployment Guide

...
```

| Key                    | Meaning                                                                 |
|------------------------|-------------------------------------------------------------------------|
| `title`                | Page title (renaming here renames the page)                             |
| `confluence.page_id`   | Page id. Leave it out for a new page; `push`/`sync` creates the page and fills it in |
| `confluence.space`     | Space key for new pages (default: `space` from the config)              |
| `confluence.parent_id` | Parent page for new pages                                                |
| `confluence.version`   | Confluence version at the last sync (informational; written by conflusync) |

Only Markdown files that have a `confluence:` section in the front matter are synced. Other files
(a `README.md`, for example) are ignored, as are hidden directories.

`clone` lays out page trees as `parent.md` + `parent/child.md`. A new file in `parent/` without
a `parent_id` becomes a child page of `parent.md`'s page.

## Commands

| Command | Description |
|---|---|
| `conflusync init` | Create `.conflusync/config.yaml` in the current directory |
| `conflusync clone --space KEY` / `--page ID` | Download pages (with children) as Markdown |
| `conflusync new FILE --title T [--parent ID]` | Create a file for a new page |
| `conflusync status [PATHS]` | Show what changed locally, remotely or on both sides |
| `conflusync diff [PATHS] [--base] [-y]` | Diff local vs. remote; `--base` shows both sides' changes since the last sync; `-y` side-by-side |
| `conflusync pull [PATHS] [--force]` | Bring in remote changes (merged with local edits, nothing is uploaded) |
| `conflusync push [PATHS] [--force] [-m MSG]` | Upload local changes; refuses if the page also changed remotely |
| `conflusync sync [PATHS] [-m MSG]` | Pull + push; merges changes made on both sides |
| `conflusync resolve FILES [--ours\|--theirs]` | Mark conflicts resolved |

`PATHS` can be files or directories and default to the whole workspace.

## How syncing works

For every page conflusync remembers the **base**: the content and Confluence version of the last
successful sync (in `.conflusync/`, which you should not commit except `config.yaml`; a matching
`.gitignore` is created for you).

| Local vs. base | Remote vs. base | `sync` does |
|---|---|---|
| unchanged | unchanged | nothing |
| changed | unchanged | push |
| unchanged | changed | pull |
| changed | changed | three-way merge, then push, **or conflict** |

Comparisons run on *normalized* Markdown (a round trip through Confluence's storage format), so
pure formatting differences such as re-wrapped lines or `*` vs `_` are not reported as changes.

Pushes use Confluence's optimistic locking (`version = base + 1`): if someone saves the page between
conflusync reading and writing it, Confluence rejects the update and nothing is overwritten.

### Conflicts

When both sides changed the same lines (or both renamed the page), `sync` writes markers into the
file and pushes nothing for that page:

```
<<<<<<< local
Run the installer as administrator.
=======
Run the installer with sudo.
>>>>>>> remote
```

Then either

- edit the file, remove the markers, and run `conflusync resolve FILE`, or
- run `conflusync resolve FILE --ours` (keep your version) or `--theirs` (take Confluence's),

and finish with `conflusync sync`.

## Markdown ↔ Confluence

| Markdown | Confluence |
|---|---|
| headings, paragraphs, emphasis, strikethrough, inline code, links, lists, quotes, rules | native HTML |
| fenced code blocks | *Code* macro (language preserved) |
| GFM tables | tables (tables with merged or block-level cells stay raw) |
| `![alt](https://…)` / `![alt](img/file.png)` | image from URL / page attachment `file.png` (uploaded, see below) |
| `![alt](img/file.png){align=center width=300}` | image with Confluence display attributes (`ac:align`, `ac:width`, ...) |
| anything else (macros, page links, mentions, layouts, ...) | preserved as raw storage XML |

Raw blocks look like this. Leave them as they are, or edit the XML if you know what you're doing:

````markdown
```confluence
<ac:structured-macro ac:name="info"><ac:rich-text-body><p>Note!</p></ac:rich-text-body></ac:structured-macro>
```
````

### Images

Images are synced in both directions, as page attachments:

- **Upload:** images with a relative path (`![Diagram](img/diagram.png)`, relative to the Markdown
  file) are uploaded when the page is pushed. Only new or changed images are sent; changing only an
  image uploads it without creating a new page version.
- **Download:** on `clone`, `pull` and `sync`, attachment images shown on the page are downloaded.
  An image keeps the local path your file already used; new ones go to `<page>.assets/`
  (`guide.md` -> `guide.assets/diagram.png`). An attachment replaced on Confluence is downloaded
  again, even if the page text did not change. `push` never downloads.
- An image changed both locally and on Confluence keeps the local file (reported), which is then
  uploaded.
- Attachments are matched by file name, so two different images of one page can't share a name.
- Images must be inside the workspace.
- A referenced file that doesn't exist locally and isn't attached on Confluence is left alone.

Attachment images need authentication to load, so linking to their Confluence URLs would not
render in a local Markdown preview. That is why they are downloaded.

### Limitations

- Page deletions and moves are not synced (deleted pages are reported).
- Merging is line-based like Git: two edits to the same paragraph conflict.

## Configuration

`.conflusync/config.yaml`:

```yaml
url: https://your-site.atlassian.net/wiki   # Server/DC: https://confluence.example.com[/context]
space: DEV          # default space for new pages
api: auto           # auto | v1 | v2   (auto: v2 for *.atlassian.net, else v1)
auth: auto          # auto | basic | bearer   (auto: basic if a username is set)
username: you@example.com
```

Environment variables: `CONFLUSYNC_TOKEN` (required), `CONFLUSYNC_USERNAME`, `CONFLUSYNC_URL`.

## Development

```bash
python -m venv .venv && . .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest
ruff check . && ruff format --check .
```

### Releasing

Versions come from Git tags (`hatch-vcs`). Pushing a tag such as `v0.1.0` runs the
[release workflow](.github/workflows/release.yml): tests, build, upload to PyPI via
[trusted publishing](https://docs.pypi.org/trusted-publishers/), and a GitHub release.

One-time setup on PyPI: *Your projects → Publishing → Add a new pending publisher*, with
owner/repository of this repo, workflow `release.yml` and environment `pypi`
(and the same on TestPyPI with environment `testpypi` to use the manual TestPyPI run).

## License

MIT

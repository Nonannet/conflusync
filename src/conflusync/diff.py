"""Unified and side-by-side diffs rendered with rich."""

from __future__ import annotations

import difflib

from rich.console import Console, Group, RenderableType
from rich.table import Table
from rich.text import Text


def unified(a: str, b: str, label_a: str, label_b: str, context: int = 3) -> list[str]:
    return list(
        difflib.unified_diff(
            a.splitlines(keepends=True),
            b.splitlines(keepends=True),
            fromfile=label_a,
            tofile=label_b,
            n=context,
        )
    )


def render_unified(lines: list[str]) -> RenderableType:
    out = []
    for line in lines:
        line = line.rstrip("\n")
        if line.startswith(("+++", "---")):
            style = "bold"
        elif line.startswith("@@"):
            style = "cyan"
        elif line.startswith("+"):
            style = "green"
        elif line.startswith("-"):
            style = "red"
        else:
            style = ""
        out.append(Text(line, style=style))
    return Group(*out)


def render_side_by_side(
    a: str, b: str, label_a: str, label_b: str, context: int = 3
) -> RenderableType:
    a_lines, b_lines = a.splitlines(), b.splitlines()
    table = Table(show_lines=False, expand=True, pad_edge=False, box=None)
    table.add_column("", justify="right", style="dim", no_wrap=True)
    table.add_column(label_a, ratio=1, overflow="fold")
    table.add_column("", justify="right", style="dim", no_wrap=True)
    table.add_column(label_b, ratio=1, overflow="fold")
    matcher = difflib.SequenceMatcher(a=a_lines, b=b_lines, autojunk=False)
    for idx, group in enumerate(matcher.get_grouped_opcodes(context)):
        if idx:
            table.add_row("", Text("...", style="cyan"), "", Text("...", style="cyan"))
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                for i, j in zip(range(i1, i2), range(j1, j2), strict=True):
                    table.add_row(str(i + 1), a_lines[i], str(j + 1), b_lines[j])
                continue
            left = list(range(i1, i2))
            right = list(range(j1, j2))
            for k in range(max(len(left), len(right))):
                li = left[k] if k < len(left) else None
                rj = right[k] if k < len(right) else None
                table.add_row(
                    str(li + 1) if li is not None else "",
                    Text(a_lines[li], style="red") if li is not None else "",
                    str(rj + 1) if rj is not None else "",
                    Text(b_lines[rj], style="green") if rj is not None else "",
                )
    return table


def print_diff(
    console: Console,
    a: str,
    b: str,
    label_a: str,
    label_b: str,
    *,
    side_by_side: bool = False,
    context: int = 3,
) -> bool:
    """Print the diff; returns ``True`` if there are differences."""
    if a == b:
        console.print(f"[dim]no differences between {label_a} and {label_b}[/dim]")
        return False
    if side_by_side:
        console.print(render_side_by_side(a, b, label_a, label_b, context))
    else:
        console.print(render_unified(unified(a, b, label_a, label_b, context)))
    return True

"""Three-way merge of Markdown documents and page titles."""

from __future__ import annotations

from dataclasses import dataclass

from merge3 import Merge3

START = "<<<<<<< local"
MID = "======="
END = ">>>>>>> remote"


@dataclass
class MergeResult:
    text: str
    conflicts: int

    @property
    def clean(self) -> bool:
        return self.conflicts == 0


def _lines(text: str) -> list[str]:
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    return lines


def merge_text(base: str, local: str, remote: str) -> MergeResult:
    """diff3-style merge; unresolved hunks get git-style conflict markers."""
    merger = Merge3(_lines(base), _lines(local), _lines(remote))
    out: list[str] = []
    conflicts = 0
    for group in merger.merge_groups():
        kind = group[0]
        if kind == "conflict":
            _, _base_lines, local_lines, remote_lines = group
            conflicts += 1
            out.append(START + "\n")
            out.extend(local_lines)
            out.append(MID + "\n")
            out.extend(remote_lines)
            out.append(END + "\n")
        else:
            out.extend(group[1])
    return MergeResult("".join(out), conflicts)


def merge_title(base: str, local: str, remote: str) -> tuple[str, bool]:
    """Returns ``(title, conflict)``. On conflict the local title is kept."""
    if local == remote or remote == base:
        return local, False
    if local == base:
        return remote, False
    return local, True

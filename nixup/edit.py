"""Writing a revision back into packages.nix.

Deliberately textual surgery rather than anything clever: the file is hand
written and heavily commented, and a round trip through a Nix parser would come
back as valid-but-unrecognisable Nix with every comment gone. So each writer
matches one narrow shape, verifies it matched exactly once, and changes nothing
else on the line.

There are two very different kinds of pin, and conflating them would be a bug:

  * A program with `source = "flake"` or `"github"` owns its `rev`. Changing it
    affects that program and nothing else.

  * A program with `source = "stable"` does *not* own a revision — it cites a
    snapshot by name. Moving that snapshot moves every program citing it. The
    caller is expected to say so out loud before asking for this.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

REV = re.compile(r"^[0-9a-f]{40}$")


class EditError(RuntimeError):
    pass


@dataclass(frozen=True)
class Edit:
    """A pending single-line change, kept around so it can be shown first."""

    path: Path
    line_number: int  # 1-indexed
    before: str
    after: str

    def diff(self) -> str:
        return (
            f"{self.path}:{self.line_number}\n  - {self.before.strip()}\n  + {self.after.strip()}"
        )

    def apply(self) -> None:
        lines = self.path.read_text().splitlines(keepends=True)
        index = self.line_number - 1
        if index >= len(lines) or lines[index].rstrip("\n") != self.before.rstrip("\n"):
            raise EditError(
                f"{self.path}:{self.line_number} changed since it was read; nothing written"
            )
        lines[index] = self.after if self.after.endswith("\n") else self.after + "\n"
        self.path.write_text("".join(lines))


def _check_rev(rev: str) -> None:
    if not REV.match(rev):
        raise EditError(f"{rev!r} is not a full 40-character revision")


def _sources_bounds(lines: list[str]) -> tuple[int, int]:
    """Line range of the `sources` block, so a name cannot match outside it."""
    start = None
    for i, line in enumerate(lines):
        if re.match(r"^\s*sources\s*=", line):
            start = i
            break
    if start is None:
        raise EditError("no `sources = ` block found in packages.nix")

    depth = 0
    for i in range(start, len(lines)):
        depth += lines[i].count("{") - lines[i].count("}")
        if depth <= 0 and i > start:
            return start, i
    return start, len(lines) - 1


def plan_snapshot_rev(path: Path, name: str, new_rev: str) -> Edit:
    """Point the named snapshot in `sources` at `new_rev`."""
    _check_rev(new_rev)
    lines = path.read_text().splitlines()
    start, end = _sources_bounds(lines)

    pattern = re.compile(rf'^(\s*{re.escape(name)}\s*=\s*)"([0-9a-f]{{40}})"(\s*;.*)$')
    hits = [
        (i, m) for i, line in enumerate(lines[start : end + 1], start) if (m := pattern.match(line))
    ]

    if not hits:
        raise EditError(
            f"`{name}` is not a literal revision inside `sources`. If it is an alias "
            f"(like `base = stable;`), change the entry it points at instead."
        )
    if len(hits) > 1:
        raise EditError(f"`{name}` appears {len(hits)} times inside `sources`; refusing to guess")

    index, match = hits[0]
    if match.group(2) == new_rev:
        raise EditError(f"`{name}` is already at {new_rev[:7]}")
    return Edit(
        path=path,
        line_number=index + 1,
        before=lines[index],
        after=f'{match.group(1)}"{new_rev}"{match.group(3)}',
    )


def plan_program_rev(path: Path, program: str, new_rev: str) -> Edit:
    """Change the `rev` of the entry whose `name` is `program`."""
    _check_rev(new_rev)
    lines = path.read_text().splitlines()

    name_pattern = re.compile(rf'^\s*(?:\{{\s*)?name\s*=\s*"{re.escape(program)}"\s*;')
    anchors = [i for i, line in enumerate(lines) if name_pattern.match(line)]
    if not anchors:
        raise EditError(f'no entry with name = "{program}" found in packages.nix')
    if len(anchors) > 1:
        raise EditError(f'"{program}" appears {len(anchors)} times; refusing to guess')

    anchor = anchors[0]
    rev_pattern = re.compile(r'^(\s*rev\s*=\s*)"([0-9a-f]{40})"(\s*;.*)$')
    other_name = re.compile(r'\bname\s*=\s*"')
    indent = len(lines[anchor]) - len(lines[anchor].lstrip())

    # The entry ends at whichever comes first: the next entry's `name`, or a
    # closing brace outdented past this one. Counting braces from the anchor
    # would not work — entries are written both as one-liners and as blocks
    # whose opening brace sits on the previous line.
    for i in range(anchor + 1, len(lines)):
        line = lines[i]
        match = rev_pattern.match(line)
        if match:
            if match.group(2) == new_rev:
                raise EditError(f"`{program}` is already at {new_rev[:7]}")
            return Edit(
                path=path,
                line_number=i + 1,
                before=line,
                after=f'{match.group(1)}"{new_rev}"{match.group(3)}',
            )
        stripped = line.strip()
        outdented_close = stripped.startswith("}") and (len(line) - len(line.lstrip())) < indent
        if other_name.search(line) or outdented_close:
            break

    raise EditError(
        f'"{program}" has no full-length `rev = "..."` line to change. '
        "Packages that come from nixpkgs cite a snapshot by name instead of "
        "carrying their own revision — move the snapshot, or give this program "
        "its own entry in `sources`."
    )

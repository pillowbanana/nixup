"""Writing a revision back into packages.nix.

Deliberately textual surgery rather than anything clever: the file is hand
written and heavily commented, and a round trip through a Nix parser would come
back as valid-but-unrecognisable Nix with every comment gone. So each writer
matches one narrow shape, verifies it matched exactly once, and changes nothing
else on the line.

There are two very different kinds of pin, and conflating them would be a bug:

  * A program fetched from a repo of its own owns its `rev`. Changing it affects
    that program and nothing else.

  * A program that comes from nixpkgs does *not* own a revision — it cites an
    alias by name. Moving that alias moves every program citing it. The caller
    is expected to say so out loud before asking for this.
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


# Not anchored to the start of the line: entries are written as one-liners as
# often as blocks, so `rev` is just as likely to sit mid-line next to `name`.
_INLINE_REV = re.compile(r'(rev\s*=\s*")([0-9a-f]{40})(")')


def _edit_rev_on_line(path: Path, lines: list[str], index: int, new_rev: str) -> Edit | None:
    """Swap the revision on one line, or None if that line has no revision."""
    line = lines[index]
    found = _INLINE_REV.findall(line)
    if not found:
        return None
    if len(found) > 1:
        raise EditError(f"{path}:{index + 1} has {len(found)} revisions on one line")
    if found[0][1] == new_rev:
        raise EditError(f"already at {new_rev[:7]}")
    return Edit(
        path=path,
        line_number=index + 1,
        before=line,
        after=_INLINE_REV.sub(rf"\g<1>{new_rev}\g<3>", line),
    )


def _block_bounds(lines: list[str], header: re.Pattern, what: str) -> tuple[int, int]:
    """Line range of a `<name> = { … }` block, by counting braces from its header."""
    start = None
    for i, line in enumerate(lines):
        if header.match(line):
            start = i
            break
    if start is None:
        raise EditError(f"{what} not found in packages.nix")

    depth = 0
    for i in range(start, len(lines)):
        depth += lines[i].count("{") - lines[i].count("}")
        if depth <= 0 and i > start:
            return start, i
    return start, len(lines) - 1


def plan_alias_rev(path: Path, name: str, new_rev: str) -> Edit:
    """Point the named alias' `rev` at `new_rev`.

    The revision lives one level in — inside the alias' own block — so this
    narrows twice: first to `aliases = { … }`, then to `<name> = { … }` within
    it. That way a `rev` belonging to some program entry can never be hit.
    """
    _check_rev(new_rev)
    lines = path.read_text().splitlines()

    outer_start, outer_end = _block_bounds(
        lines, re.compile(r"^\s*aliases\s*=\s*\{"), "an `aliases = {` block"
    )
    window = lines[outer_start : outer_end + 1]

    inner_start, inner_end = _block_bounds(
        window,
        re.compile(rf"^\s*{re.escape(name)}\s*=\s*\{{"),
        f"an alias called `{name}`",
    )

    first = outer_start + inner_start
    candidates = [
        i for i in range(first, outer_start + inner_end + 1) if _INLINE_REV.search(lines[i])
    ]

    if not candidates:
        raise EditError(
            f'the alias `{name}` has no full-length `rev = "…"`. A partial alias '
            f"(one that only sets kind and owner) has no revision of its own: the "
            f"revision lives on each entry that uses it."
        )
    if len(candidates) > 1:
        raise EditError(f"the alias `{name}` has {len(candidates)} revisions; refusing to guess")

    edit = _edit_rev_on_line(path, lines, candidates[0], new_rev)
    if edit is None:  # unreachable: candidates came from the same pattern
        raise EditError(f"the alias `{name}` has no revision to change")
    return edit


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
    other_name = re.compile(r'\bname\s*=\s*"')
    indent = len(lines[anchor]) - len(lines[anchor].lstrip())

    # The entry is just as often a one-liner as a block, so look on the anchor
    # line first: `rev` usually sits right there next to `name`.
    edit = _edit_rev_on_line(path, lines, anchor, new_rev)
    if edit is not None:
        return edit

    # Block form. The entry ends at whichever comes first: the next entry's
    # `name`, or a closing brace outdented past this one. Counting braces from
    # the anchor would not work, since the opening one is on the line above.
    for i in range(anchor + 1, len(lines)):
        line = lines[i]
        edit = _edit_rev_on_line(path, lines, i, new_rev)
        if edit is not None:
            return edit
        stripped = line.strip()
        outdented_close = stripped.startswith("}") and (len(line) - len(line.lstrip())) < indent
        if other_name.search(line) or outdented_close:
            break

    raise EditError(
        f'"{program}" has no full-length `rev = "..."` line to change. '
        "Packages that come from nixpkgs cite an alias by name instead of "
        "carrying their own revision — move the alias, or give this program its "
        "own alias in `aliases`."
    )

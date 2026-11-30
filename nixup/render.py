"""Plain-text output. No dependencies, works over ssh, pipes into grep."""

from __future__ import annotations

import os
import sys

from .forge import Commit
from .report import Report, Row


def _colour() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    return sys.stdout.isatty()


class _Style:
    def __init__(self, enabled: bool):
        self.enabled = enabled

    def _wrap(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.enabled else text

    def dim(self, text: str) -> str:
        return self._wrap("2", text)

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def green(self, text: str) -> str:
        return self._wrap("32", text)

    def yellow(self, text: str) -> str:
        return self._wrap("33", text)

    def red(self, text: str) -> str:
        return self._wrap("31", text)


def _cache_mark(row: Row, style: _Style) -> str:
    if not row.outdated:
        return ""
    if row.cached is True:
        return style.green("cached")
    if row.cached is False:
        return style.red("will build")
    return style.dim("?")


def aliases_block(report: Report, style: _Style) -> list[str]:
    lines = [style.bold("aliases")]
    for alias in report.aliases:
        latest = report.alias_latest.get(alias.name)
        role = f"  ({alias.roles})" if alias.roles else ""
        if not alias.rev:
            # A partial alias — owner and kind but no revision, meant to be
            # completed by each entry that uses it. Nothing to track.
            state = style.dim("partial")
        elif latest and latest != alias.rev:
            state = style.yellow(f"→ {latest[:7]}")
        elif latest:
            state = style.green("up to date")
        else:
            state = style.dim("unknown")
        lines.append(
            f"  {alias.name:<16} {alias.short or '':<8} "
            f"{style.dim(alias.branch or alias.kind):<26} {state}{style.dim(role)}"
        )
    return lines


def table(report: Report, *, only_outdated: bool = False) -> str:
    style = _Style(_colour())
    rows = report.outdated if only_outdated else report.rows

    out: list[str] = []
    out.extend(aliases_block(report, style))
    out.append("")

    if not rows:
        out.append(style.green("Everything is on its latest known version."))
        return "\n".join(out)

    name_w = max(len(r.program.name) for r in rows)
    origin_w = max(len(r.source_label) for r in rows)
    pin_w = max(max(len(r.pinned_label) for r in rows), 7)
    new_w = max(max(len(r.latest_label) for r in rows), 6)

    header = (
        f"  {'PROGRAM':<{name_w}}  {'SOURCE':<{origin_w}}  {'PINNED':<{pin_w}}  {'LATEST':<{new_w}}"
    )
    out.append(style.bold(header))

    for row in rows:
        if row.error:
            out.append(
                f"  {row.program.name:<{name_w}}  {row.source_label:<{origin_w}}  "
                + style.red(row.error)
            )
            continue

        latest = row.latest_label
        if row.outdated:
            marker = style.yellow("↑")
            latest = style.yellow(f"{latest:<{new_w}}")
        else:
            marker = " "
            latest = style.dim(f"{latest:<{new_w}}")

        out.append(
            f"{marker} {row.program.name:<{name_w}}  "
            f"{style.dim(f'{row.source_label:<{origin_w}}')}  "
            f"{row.pinned_label:<{pin_w}}  {latest}  {_cache_mark(row, style)}".rstrip()
        )

    behind = len(report.outdated)
    out.append("")
    if behind:
        out.append(
            f"{behind} of {len(report.rows)} behind. "
            + style.dim("`nixup show <program>` lists the commits.")
        )
    else:
        out.append(style.green(f"All {len(report.rows)} programs on their latest known version."))

    for warning in report.warnings:
        out.append(style.dim(f"note: {warning}"))

    return "\n".join(out)


def detail(row: Row, commits: list[Commit]) -> str:
    style = _Style(_colour())
    program = row.program

    out = [
        style.bold(program.name) + (f" — {program.desc}" if program.desc else ""),
        f"  source   {row.source_label}",
    ]
    if program.from_nixpkgs:
        out.append(f"  version  {row.pinned_label}  →  {row.latest_label}")
        if row.path:
            out.append(f"  defined  {row.path}")
    if not row.trackable:
        out.append(f"  pinned   by hash: {program.hash or program.url or 'n/a'}")
    if row.pinned_rev:
        out.append(f"  pinned   {row.pinned_rev}")
    if row.latest_rev and row.latest_rev != row.pinned_rev:
        out.append(f"  latest   {row.latest_rev}")
    if row.outdated:
        out.append(f"  cache    {_cache_mark(row, style) or 'unknown'}")
    out.append("")

    if not row.trackable:
        out.append(
            style.dim(
                "Pinned to a URL and a hash: there is no branch and no history to\n"
                "compare against, which is the point of pinning it that way."
            )
        )
        return "\n".join(out)

    if not row.outdated:
        out.append(style.green("Already on the latest known revision."))
        return "\n".join(out)

    if not commits:
        out.append(style.dim("No commits found for this package in that range."))
        return "\n".join(out)

    what = "commit" if len(commits) == 1 else "commits"
    where = "touching this package" if program.from_nixpkgs else "in this repository"
    out.append(style.bold(f"{len(commits)} {what} {where} since your pin, newest first:"))
    out.append("")
    for commit in commits:
        out.append(f"  {style.yellow(commit.short)}  {style.dim(commit.day)}  {commit.subject}")
    out.append("")
    out.append(style.dim("Copy a revision into packages.nix to move to that exact point, then run"))
    out.append(style.dim("`nixos-rebuild dry-build` to see what it would cost."))
    return "\n".join(out)

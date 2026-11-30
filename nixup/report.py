"""Putting the pieces together into one report.

The expensive resource is the GitHub API budget, so the report is built in two
tiers:

  * The survey — every program, what you have pinned, what the tracked branch
    offers, and whether that newer build is cached. Costs one `git ls-remote`
    per remote and one `nix eval` per nixpkgs revision. No API calls at all for
    packages that come from nixpkgs, which is almost the whole list.

  * The detail — the commits behind a single program. One API call, on demand.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import bcache, forge, probe
from .config import NIXPKGS_KIND, REPO_KINDS, Alias, Config, Program


@dataclass
class Row:
    """One program, as seen from both its pin and whatever it tracks."""

    program: Program
    alias: Alias | None = None

    pinned_rev: str | None = None
    latest_rev: str | None = None

    version: str | None = None
    latest_version: str | None = None

    path: str | None = None  # file inside nixpkgs that defines it
    cached: bool | None = None  # is the *newer* build in the binary cache?
    error: str | None = None

    @property
    def trackable(self) -> bool:
        """Can anything newer even be looked up?

        A pin to a URL plus a hash has nothing to track: there is no branch and
        no history, only the bytes you asked for.
        """
        return self.program.from_nixpkgs or self.program.kind in REPO_KINDS

    @property
    def outdated(self) -> bool:
        if not self.trackable:
            return False
        if self.program.from_nixpkgs:
            return bool(
                self.latest_version and self.version and self.latest_version != self.version
            )
        return bool(self.latest_rev and self.pinned_rev and self.latest_rev != self.pinned_rev)

    @property
    def source_label(self) -> str:
        program = self.program
        if program.from_nixpkgs:
            return program.alias or NIXPKGS_KIND
        if program.owner and program.repo:
            return f"{program.owner}/{program.repo}"
        return program.kind

    @property
    def pinned_label(self) -> str:
        if self.program.from_nixpkgs:
            return self.version or "?"
        if self.pinned_rev:
            return self.pinned_rev[:7]
        return self.program.version or self.program.kind

    @property
    def latest_label(self) -> str:
        if not self.trackable:
            return "—"
        if self.program.from_nixpkgs:
            return self.latest_version or "?"
        return (self.latest_rev or "?")[:7]


@dataclass
class Report:
    config: Config
    aliases: list[Alias] = field(default_factory=list)
    alias_latest: dict[str, str | None] = field(default_factory=dict)
    rows: list[Row] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def outdated(self) -> list[Row]:
        return [r for r in self.rows if r.outdated]


def _ordered_aliases(config: Config) -> list[Alias]:
    """The OS alias first: it is the consequential one."""
    return sorted(config.aliases.values(), key=lambda a: (not a.is_os, a.name))


def build(config: Config, *, check_cache: bool = True) -> Report:
    report = Report(config=config, aliases=_ordered_aliases(config))

    # ── 1. Where does each alias' branch point right now? ────────────────────
    tips: dict[tuple[str, str], str | None] = {}
    for alias in config.aliases.values():
        url, branch = alias.url, alias.branch
        if not (url and branch):
            report.alias_latest[alias.name] = None
            continue
        key = (url, branch)
        if key not in tips:
            try:
                tips[key] = forge.ls_remote(url, branch)
            except forge.ForgeError as exc:
                tips[key] = None
                report.warnings.append(f"{alias.name} ({branch}): {exc}")
        report.alias_latest[alias.name] = tips[key]

    # ── 2. One nixpkgs evaluation per revision, pinned and latest alike ──────
    wanted: dict[str, set[str]] = {}
    for program in config.programs:
        if not program.from_nixpkgs or not program.rev:
            continue
        wanted.setdefault(program.rev, set()).add(program.nixpkgs_attr)
        tip = report.alias_latest.get(program.alias or "")
        if tip:
            wanted.setdefault(tip, set()).add(program.nixpkgs_attr)

    probed: dict[str, dict[str, probe.Probed | None]] = {}
    for rev, names in wanted.items():
        try:
            probed[rev] = probe.probe(rev, sorted(names))
        except Exception as exc:  # a bad revision should not sink the run
            probed[rev] = {}
            report.warnings.append(f"could not evaluate nixpkgs at {rev[:7]}: {exc}")

    # ── 3. One row per program ───────────────────────────────────────────────
    cache_probes: dict[str, Row] = {}
    for program in config.programs:
        row = Row(program=program, alias=config.alias_of(program))

        if program.from_nixpkgs:
            row.pinned_rev = program.rev
            row.latest_rev = report.alias_latest.get(program.alias or "")

            here = probed.get(program.rev or "", {}).get(program.nixpkgs_attr)
            there = probed.get(row.latest_rev or "", {}).get(program.nixpkgs_attr)

            if here is None:
                row.error = "not found in nixpkgs at the pinned revision"
            else:
                row.version = here.label
                row.path = here.path
            if there is not None:
                row.latest_version = there.label
                row.path = there.path or row.path  # prefer the newer location
                if there.store_hash:
                    cache_probes[there.store_hash] = row

        elif program.kind in REPO_KINDS:
            row.pinned_rev = program.rev
            url = program.forge_url
            if url:
                try:
                    row.latest_rev = forge.ls_remote(url)
                except forge.ForgeError as exc:
                    # On the row itself, not only in a footnote: an unreachable
                    # remote must never read as "up to date".
                    row.error = str(exc)
                    report.warnings.append(f"{program.name}: {exc}")
        else:
            # tarball / binary / local: pinned by hash or by path. Nothing to
            # compare against, and that is the point of them.
            row.pinned_rev = None

        report.rows.append(row)

    # ── 4. Is the newer build already built for us? ──────────────────────────
    if check_cache and cache_probes:
        for store_hash, cached in bcache.are_cached(list(cache_probes)).items():
            cache_probes[store_hash].cached = cached

    return report


# ── the detail tier ──────────────────────────────────────────────────────────


def commits_for(row: Row) -> list[forge.Commit]:
    """The commits between a program's pin and whatever it tracks.

    For nixpkgs this is filtered to the file that defines the package: without
    that filter the answer would be forty thousand commits, four of which
    matter.
    """
    program = row.program

    if not row.trackable or not row.outdated:
        return []

    if program.kind in REPO_KINDS:
        if not (program.owner and program.repo and row.pinned_rev and row.latest_rev):
            return []
        return forge.compare(program.owner, program.repo, row.pinned_rev, row.latest_rev).commits

    if not (row.path and row.latest_rev and row.pinned_rev):
        return []
    since = forge.commit_date("NixOS", "nixpkgs", row.pinned_rev)
    return forge.commits_touching(
        "NixOS",
        "nixpkgs",
        row.path,
        sha=row.latest_rev,
        since=since,
    )


def to_json(report: Report) -> dict:
    return {
        "packages_nix": str(report.config.path),
        "roles": {"os": report.config.os_alias, "default": report.config.default_alias},
        "aliases": [
            {
                "name": a.name,
                "kind": a.kind,
                "rev": a.rev,
                "branch": a.branch,
                "roles": a.roles,
                "latest_rev": report.alias_latest.get(a.name),
                "outdated": bool(
                    report.alias_latest.get(a.name) and report.alias_latest[a.name] != a.rev
                ),
            }
            for a in report.aliases
        ],
        "programs": [
            {
                "name": r.program.name,
                "desc": r.program.desc,
                "kind": r.program.kind,
                "alias": r.program.alias,
                "origin": r.source_label,
                "pinned_rev": r.pinned_rev,
                "latest_rev": r.latest_rev,
                "version": r.version,
                "latest_version": r.latest_version,
                "nixpkgs_path": r.path,
                "cached": r.cached,
                "trackable": r.trackable,
                "outdated": r.outdated,
                "error": r.error,
            }
            for r in report.rows
        ],
        "warnings": report.warnings,
    }

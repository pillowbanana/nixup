"""Putting the pieces together into one report.

The expensive resource here is the GitHub API budget, so the report is built in
two tiers:

  * The survey — every program, what you have pinned, what the tracked branch
    offers, and whether that newer build is cached. Costs one `git ls-remote`
    per remote and one `nix eval` per revision. No API calls at all for nixpkgs
    packages, which is almost the whole list.

  * The detail — the commits behind a single program. One API call, on demand.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import bcache, forge, probe
from .config import Config, Program, Snapshot

NIXPKGS_URL = "https://github.com/NixOS/nixpkgs"


@dataclass
class Row:
    """One program, as seen from both its pin and the branch it tracks."""

    program: Program
    snapshot: Snapshot | None = None

    pinned_rev: str | None = None
    latest_rev: str | None = None

    version: str | None = None
    latest_version: str | None = None

    path: str | None = None  # file inside nixpkgs that defines it
    cached: bool | None = None  # is the *newer* build in the binary cache?
    error: str | None = None

    @property
    def outdated(self) -> bool:
        if self.program.from_nixpkgs:
            return bool(
                self.latest_version and self.version and self.latest_version != self.version
            )
        return bool(self.latest_rev and self.pinned_rev and self.latest_rev != self.pinned_rev)

    @property
    def source_label(self) -> str:
        if self.program.from_nixpkgs:
            return self.program.source
        return f"{self.program.owner}/{self.program.repo}"

    @property
    def pinned_label(self) -> str:
        if self.program.from_nixpkgs:
            return self.version or "?"
        return (self.pinned_rev or "?")[:7]

    @property
    def latest_label(self) -> str:
        if self.program.from_nixpkgs:
            return self.latest_version or "?"
        return (self.latest_rev or "?")[:7]


@dataclass
class Report:
    config: Config
    snapshots: list[Snapshot] = field(default_factory=list)
    snapshot_latest: dict[str, str | None] = field(default_factory=dict)
    rows: list[Row] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def outdated(self) -> list[Row]:
        return [r for r in self.rows if r.outdated]


def _dedup_snapshots(config: Config) -> list[Snapshot]:
    """`base = stable` means two names, one revision. Show the real entries.

    Keep every name — the user wrote them for a reason — but sort so the OS
    snapshot comes first, since it is the consequential one.
    """
    return sorted(config.snapshots.values(), key=lambda s: (not s.is_base, s.name))


def build(config: Config, *, check_cache: bool = True) -> Report:
    report = Report(config=config, snapshots=_dedup_snapshots(config))

    # ── 1. Where do the tracked branches point right now? ────────────────────
    branch_tips: dict[str, str | None] = {}
    for snapshot in config.snapshots.values():
        if snapshot.branch not in branch_tips:
            try:
                branch_tips[snapshot.branch] = forge.ls_remote(NIXPKGS_URL, snapshot.branch)
            except forge.ForgeError as exc:
                branch_tips[snapshot.branch] = None
                report.warnings.append(f"{snapshot.branch}: {exc}")
        report.snapshot_latest[snapshot.name] = branch_tips[snapshot.branch]

    # ── 2. One nixpkgs evaluation per revision, pinned and latest alike ──────
    wanted: dict[str, set[str]] = {}
    for program in config.programs:
        if not program.from_nixpkgs:
            continue
        snapshot = config.snapshot_for(program)
        if snapshot is None:
            continue
        wanted.setdefault(snapshot.rev, set()).add(program.name)
        tip = report.snapshot_latest.get(snapshot.name)
        if tip:
            wanted.setdefault(tip, set()).add(program.name)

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
        row = Row(program=program)

        if program.from_nixpkgs:
            snapshot = config.snapshot_for(program)
            row.snapshot = snapshot
            if snapshot is None:
                known = ", ".join(sorted(config.snapshots)) or "none"
                row.error = f'source "{program.source}" is not in sources (have: {known})'
                report.rows.append(row)
                continue

            row.pinned_rev = snapshot.rev
            row.latest_rev = report.snapshot_latest.get(snapshot.name)

            here = probed.get(snapshot.rev, {}).get(program.name)
            there = probed.get(row.latest_rev or "", {}).get(program.name)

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
        else:
            row.pinned_rev = program.rev
            url = program.forge_url
            if url:
                try:
                    row.latest_rev = forge.ls_remote(url)
                except forge.ForgeError as exc:
                    # Shown on the row itself, not only in a footnote: an
                    # unreachable remote must never read as "up to date".
                    row.error = str(exc)
                    report.warnings.append(f"{program.name}: {exc}")

        report.rows.append(row)

    # ── 4. Is the newer build already built for us? ──────────────────────────
    if check_cache and cache_probes:
        for store_hash, cached in bcache.are_cached(list(cache_probes)).items():
            cache_probes[store_hash].cached = cached

    return report


# ── the detail tier ──────────────────────────────────────────────────────────


def commits_for(row: Row) -> list[forge.Commit]:
    """The commits between a program's pin and the tip it tracks.

    For nixpkgs this is filtered to the file that defines the package: without
    that filter the answer would be forty thousand commits, four of which
    matter.
    """
    program = row.program

    if not program.from_nixpkgs:
        if not (program.owner and program.repo and row.pinned_rev and row.latest_rev):
            return []
        if row.pinned_rev == row.latest_rev:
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
        "sources": [
            {
                "name": s.name,
                "rev": s.rev,
                "branch": s.branch,
                "is_base": s.is_base,
                "latest_rev": report.snapshot_latest.get(s.name),
                "outdated": bool(
                    report.snapshot_latest.get(s.name) and report.snapshot_latest[s.name] != s.rev
                ),
            }
            for s in report.snapshots
        ],
        "programs": [
            {
                "name": r.program.name,
                "desc": r.program.desc,
                "source": r.program.source,
                "origin": r.source_label,
                "pinned_rev": r.pinned_rev,
                "latest_rev": r.latest_rev,
                "version": r.version,
                "latest_version": r.latest_version,
                "nixpkgs_path": r.path,
                "cached": r.cached,
                "outdated": r.outdated,
                "error": r.error,
            }
            for r in report.rows
        ],
        "warnings": report.warnings,
    }

"""Reading packages.nix, plus the one thing it does not record.

`sources` maps a name to a revision. That is all a rebuild needs — a revision is
a complete answer. But to say "you are N commits behind" nixup needs to know
*which branch* each snapshot is tracking, and a revision does not carry that: a
commit does not belong to a branch, a branch is a movable pointer at a commit.

Rather than complicate packages.nix (flake.nix reads `sources` before nixpkgs
exists, so it has to stay plain data), the branch mapping lives here: guessed
from the snapshot's name, overridable in nixup.toml.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .nix import eval_json, nix_string

DEFAULT_NIXOS_DIR = Path("/etc/nixos")

# Names that mean "the current stable NixOS release" rather than a rolling tree.
_STABLE_ALIASES = {"stable", "base", "release", "nixos"}


def nixos_dir() -> Path:
    return Path(os.environ.get("NIXUP_NIXOS_DIR", DEFAULT_NIXOS_DIR))


@dataclass(frozen=True)
class Snapshot:
    """One entry of `sources`: a named nixpkgs revision."""

    name: str
    rev: str
    branch: str
    is_base: bool = False

    @property
    def short(self) -> str:
        return self.rev[:7]


@dataclass
class Program:
    """One entry of `programs`, as written in packages.nix."""

    name: str
    desc: str = ""
    source: str = "stable"
    owner: str | None = None
    repo: str | None = None
    rev: str | None = None
    version: str | None = None
    recipe: str | None = None
    install: bool = True
    raw: dict = field(default_factory=dict)

    @property
    def from_nixpkgs(self) -> bool:
        return self.source not in ("flake", "github")

    @property
    def forge_url(self) -> str | None:
        if self.owner and self.repo:
            return f"https://github.com/{self.owner}/{self.repo}"
        return None


@dataclass
class Config:
    snapshots: dict[str, Snapshot]
    programs: list[Program]
    path: Path

    def snapshot_for(self, program: Program) -> Snapshot | None:
        return self.snapshots.get(program.source)


# `recipe` is a Nix path; asking for it as JSON would copy the file into the
# store. toString keeps it a plain string. Everything else in an entry is
# already a string or a bool, so it survives JSON untouched.
_READ_EXPR = """
let
  data = import {path};
in
{{
  sources = data.sources;
  programs = map (
    e:
    builtins.removeAttrs e [ "recipe" ]
    // {{
      recipe = if e ? recipe then toString e.recipe else null;
    }}
  ) data.programs;
}}
"""


def _nixos_release() -> str:
    """The NixOS release this host runs, in `YY.MM` form; used to guess a branch."""
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            if line.startswith("VERSION_ID="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return "unstable"


def guess_branch(name: str, release: str | None = None) -> str:
    """Which branch a snapshot called `name` is most likely following.

    Only a default. Hydra builds the channel branches before advancing them, so
    their tips are guaranteed to be in the binary cache — which is why nixup
    compares against a branch tip and not against master.
    """
    lowered = name.lower()
    if "unstable" in lowered:
        return "nixpkgs-unstable"
    if lowered in _STABLE_ALIASES:
        release = release or _nixos_release()
        return "nixpkgs-unstable" if release == "unstable" else f"nixos-{release}"
    return "nixpkgs-unstable"


def _branch_overrides(directory: Path) -> dict[str, str]:
    """[branches] from nixup.toml, next to packages.nix or under ~/.config."""
    candidates = [
        directory / "nixup.toml",
        Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "nixup/config.toml",
    ]
    for candidate in candidates:
        try:
            data = tomllib.loads(candidate.read_text())
        except (OSError, tomllib.TOMLDecodeError):
            continue
        branches = data.get("branches")
        if isinstance(branches, dict):
            return {str(k): str(v) for k, v in branches.items()}
    return {}


def load(directory: Path | None = None) -> Config:
    directory = directory or nixos_dir()
    packages_nix = directory / "packages.nix"
    if not packages_nix.is_file():
        raise FileNotFoundError(
            f"{packages_nix} not found. Point nixup at your config with "
            "NIXUP_NIXOS_DIR=/path/to/dir."
        )

    # --impure because the expression reaches outside any flake, at an absolute
    # path. Reading a local file is the one impure thing nixup does.
    data = eval_json(_READ_EXPR.format(path=nix_string(str(packages_nix))), impure=True)
    if not isinstance(data, dict):
        raise TypeError("packages.nix did not evaluate to an attribute set")

    raw_sources = data.get("sources") or {}
    raw_programs = data.get("programs") or []

    overrides = _branch_overrides(directory)
    release = _nixos_release()

    # `base` usually aliases another entry (`base = stable;`), so the same rev
    # shows up twice. Keep both names but remember which one is the OS.
    base_rev = raw_sources.get("base")
    snapshots: dict[str, Snapshot] = {}
    for name, rev in raw_sources.items():
        if not isinstance(rev, str):
            continue
        snapshots[name] = Snapshot(
            name=name,
            rev=rev,
            branch=overrides.get(name) or guess_branch(name, release),
            is_base=rev == base_rev,
        )

    programs = []
    for entry in raw_programs:
        if not isinstance(entry, dict) or "name" not in entry:
            continue
        programs.append(
            Program(
                name=entry["name"],
                desc=entry.get("desc", ""),
                source=entry.get("source", "stable"),
                owner=entry.get("owner"),
                repo=entry.get("repo"),
                rev=entry.get("rev"),
                version=entry.get("version"),
                recipe=entry.get("recipe"),
                install=entry.get("install", True),
                raw=entry,
            )
        )

    return Config(snapshots=snapshots, programs=programs, path=packages_nix)

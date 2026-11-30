"""Reading packages.nix.

The file has four parts, three of which matter here:

    os       the name of the alias whose nixpkgs builds the operating system
    default  the name of the alias used by an entry that only says name + desc
    aliases  name → a half-written entry, merged under whatever the entry says
    programs the list

An alias is just a partial entry, so resolving one is a dict merge with the
entry's own fields winning. That is done on the Nix side, where the data lives.

One thing packages.nix does not have to record is which *branch* a nixpkgs
snapshot follows: a revision is a complete answer for building, and a commit
does not belong to a branch — a branch is a movable pointer at a commit. So
`branch` is optional, and when it is absent nixup guesses from the alias name.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .nix import eval_json, nix_string

DEFAULT_NIXOS_DIR = Path("/etc/nixos")

NIXPKGS_KIND = "nixpkgs"

# Kinds pinned by a revision, so there is a branch to compare against. The rest
# (tarball, binary, local) are pinned by a hash or a path and have no history.
REPO_KINDS = ("github", "gitlab", "git")

# Alias names that mean "the current stable NixOS release" when no branch is
# declared. Only a fallback; `branch` in the alias always wins.
_STABLE_ALIASES = {"stable", "nixos-stable", "os", "default", "release", "nixos"}


def nixos_dir() -> Path:
    return Path(os.environ.get("NIXUP_NIXOS_DIR", DEFAULT_NIXOS_DIR))


@dataclass(frozen=True)
class Alias:
    """One entry of `aliases`."""

    name: str
    kind: str
    rev: str | None = None
    branch: str | None = None
    owner: str | None = None
    repo: str | None = None
    domain: str | None = None
    is_os: bool = False
    is_default: bool = False
    raw: dict = field(default_factory=dict)

    @property
    def short(self) -> str:
        return (self.rev or "")[:7]

    @property
    def is_nixpkgs(self) -> bool:
        return self.kind == NIXPKGS_KIND

    @property
    def roles(self) -> str:
        parts = [n for n, on in (("os", self.is_os), ("default", self.is_default)) if on]
        return "+".join(parts)

    @property
    def url(self) -> str | None:
        """Where to ask `git ls-remote` about this alias' branch."""
        if not self.is_nixpkgs and self.kind not in REPO_KINDS:
            return None
        host = self.domain or ("gitlab.com" if self.kind == "gitlab" else "github.com")
        owner = self.owner or ("NixOS" if self.is_nixpkgs else None)
        repo = self.repo or ("nixpkgs" if self.is_nixpkgs else None)
        if not (owner and repo):
            return None
        return f"https://{host}/{owner}/{repo}"


@dataclass
class Program:
    """One entry of `programs`, with its alias already merged in."""

    name: str
    desc: str = ""
    kind: str = NIXPKGS_KIND
    alias: str | None = None  # which alias it came from, for display
    owner: str | None = None
    repo: str | None = None
    domain: str | None = None
    rev: str | None = None
    version: str | None = None
    attr: str | None = None
    url: str | None = None
    hash: str | None = None
    recipe: str | None = None
    install: bool = True
    raw: dict = field(default_factory=dict)

    @property
    def from_nixpkgs(self) -> bool:
        return self.kind == NIXPKGS_KIND

    @property
    def nixpkgs_attr(self) -> str:
        return self.attr or self.name

    @property
    def forge_url(self) -> str | None:
        if self.kind not in REPO_KINDS:
            return None
        host = self.domain or ("gitlab.com" if self.kind == "gitlab" else "github.com")
        if self.owner and self.repo:
            return f"https://{host}/{self.owner}/{self.repo}"
        return None


@dataclass
class Config:
    aliases: dict[str, Alias]
    programs: list[Program]
    path: Path
    os_alias: str
    default_alias: str

    def alias_of(self, program: Program) -> Alias | None:
        return self.aliases.get(program.alias) if program.alias else None


# The alias merge happens in Nix: it is the same `alias // entry` the manager
# does, so nixup cannot drift from what actually gets built. `recipe` is a Nix
# path, and asking for it as JSON would copy the file into the store, so it is
# flattened to a string first.
_READ_EXPR = """
let
  data = import @PATH@;
  aliases = data.aliases or { };
  roles = {
    os = data.os or null;
    default = data.default or null;
  };

  resolve =
    e:
    let
      aliasName =
        if e ? from then
          e.from
        else if e ? kind then
          null
        else
          roles.default;
      alias = if aliasName == null then { } else (aliases.${aliasName} or { });
    in
    alias
    // builtins.removeAttrs e [ "from" ]
    // {
      __alias = aliasName;
      recipe = if e ? recipe then toString e.recipe else null;
    };
in
{
  inherit roles aliases;
  programs = map resolve (data.programs or [ ]);
}
"""


def _nixos_release() -> str:
    """The NixOS release this host runs, in `YY.MM` form."""
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            if line.startswith("VERSION_ID="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return "unstable"


def guess_branch(name: str, release: str | None = None) -> str:
    """Fallback for an alias that declares no `branch`.

    Hydra builds the channel branches before advancing them, so a revision taken
    from a channel tip is in the binary cache by construction — which is why
    nixup compares against a channel branch and not against master.
    """
    lowered = name.lower()
    if "unstable" in lowered:
        return "nixpkgs-unstable"
    if lowered in _STABLE_ALIASES:
        release = release or _nixos_release()
        return "nixpkgs-unstable" if release == "unstable" else f"nixos-{release}"
    return "nixpkgs-unstable"


def load(directory: Path | None = None) -> Config:
    directory = directory or nixos_dir()
    packages_nix = directory / "packages.nix"
    if not packages_nix.is_file():
        raise FileNotFoundError(
            f"{packages_nix} not found. Point nixup at your config with "
            "NIXUP_NIXOS_DIR=/path/to/dir."
        )

    # A token rather than str.format: the expression is full of Nix braces, and
    # escaping every one of them makes it unreadable.
    expr = _READ_EXPR.replace("@PATH@", nix_string(str(packages_nix)))

    # --impure because the expression reaches an absolute path outside any
    # flake. Reading a local file is the one impure thing nixup does.
    data = eval_json(expr, impure=True)
    if not isinstance(data, dict):
        raise TypeError("packages.nix did not evaluate to an attribute set")

    roles = data.get("roles") or {}
    os_alias = roles.get("os") or ""
    default_alias = roles.get("default") or ""
    release = _nixos_release()

    aliases: dict[str, Alias] = {}
    for name, body in (data.get("aliases") or {}).items():
        if not isinstance(body, dict):
            continue
        kind = body.get("kind") or NIXPKGS_KIND
        aliases[name] = Alias(
            name=name,
            kind=kind,
            rev=body.get("rev"),
            branch=body.get("branch")
            or (guess_branch(name, release) if kind == NIXPKGS_KIND else None),
            owner=body.get("owner"),
            repo=body.get("repo"),
            domain=body.get("domain"),
            is_os=name == os_alias,
            is_default=name == default_alias,
            raw=body,
        )

    programs = []
    for entry in data.get("programs") or []:
        if not isinstance(entry, dict) or "name" not in entry:
            continue
        programs.append(
            Program(
                name=entry["name"],
                desc=entry.get("desc", ""),
                kind=entry.get("kind") or NIXPKGS_KIND,
                alias=entry.get("__alias"),
                owner=entry.get("owner"),
                repo=entry.get("repo"),
                domain=entry.get("domain"),
                rev=entry.get("rev"),
                version=entry.get("version"),
                attr=entry.get("attr"),
                url=entry.get("url"),
                hash=entry.get("hash"),
                recipe=entry.get("recipe"),
                install=entry.get("install", True),
                raw=entry,
            )
        )

    return Config(
        aliases=aliases,
        programs=programs,
        path=packages_nix,
        os_alias=os_alias,
        default_alias=default_alias,
    )

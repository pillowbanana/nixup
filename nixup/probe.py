"""Asking a pinned nixpkgs tree about a list of packages.

One `nix eval` per revision, not one per package: evaluating nixpkgs costs a
couple of seconds and a few hundred megabytes of RAM, so it is the thing to
batch. Fifty-four packages from the same snapshot cost exactly one evaluation.

`meta.position` is the interesting field. Nix knows the file inside nixpkgs
where each package is defined, which is what turns "you are N commits behind"
from a useless number (nixpkgs sees thousands of commits a week, four of which
touch your package) into the actual list of commits that changed *this* package.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .nix import current_system, eval_json, nix_string

# /nix/store/<hash>-source/pkgs/by-name/ya/yazi/package.nix:100
_POSITION = re.compile(r"^/nix/store/[^/]+/(?P<path>.+?)(?::(?P<line>\d+))?$")

# tryEval only catches what it is wrapped around, and it does not force nested
# values — hence toJSON inside it, which forces the whole attrset deeply. A
# package that is marked broken, fails an assertion or simply does not exist
# then comes back as null instead of taking the whole run down.
_PROBE = """
let
  np = builtins.fetchTree {{
    type = "github";
    owner = "NixOS";
    repo = "nixpkgs";
    rev = {rev};
  }};
  pkgs = import np {{
    system = {system};
    config.allowUnfree = true;
  }};
  inherit (pkgs) lib;

  probe =
    name:
    let
      drv = lib.getAttrFromPath (lib.splitString "." name) pkgs;
      attempt = builtins.tryEval (
        builtins.toJSON {{
          version = drv.version or null;
          # Not every package has a `version`; texliveFull is one. Its `name`
          # still carries enough to compare two revisions, so keep it as a
          # fallback label rather than rendering a useless "?".
          name = drv.name or null;
          position = drv.meta.position or null;

          # Called storePath and NOT outPath on purpose: an attribute set with
          # an `outPath` is derivation-shaped, and toJSON would collapse the
          # whole set into that single string instead of serialising an object.
          #
          # unsafeDiscardStringContext because a store path carries a reference
          # to the derivation that builds it, and fromJSON refuses to decode a
          # string that does. We want the characters, not the dependency.
          storePath = builtins.unsafeDiscardStringContext drv.outPath;
        }}
      );
    in
    if attempt.success then builtins.fromJSON (builtins.unsafeDiscardStringContext attempt.value) else null;
in
lib.genAttrs [ {names} ] probe
"""


@dataclass(frozen=True)
class Probed:
    """What a given nixpkgs revision has to say about one package."""

    version: str | None
    drv_name: str | None  # "pname-version"; the fallback when version is absent
    path: str | None  # path inside nixpkgs, store prefix stripped
    line: int | None
    out_path: str | None

    @property
    def label(self) -> str | None:
        return self.version or self.drv_name

    @property
    def store_hash(self) -> str | None:
        """The part of the store path that names the .narinfo in the cache."""
        if not self.out_path:
            return None
        return self.out_path.removeprefix("/nix/store/").split("-", 1)[0]


def _split_position(position: str | None) -> tuple[str | None, int | None]:
    if not position:
        return None, None
    match = _POSITION.match(position)
    if not match:
        return position, None
    line = match.group("line")
    return match.group("path"), int(line) if line else None


def probe(rev: str, names: list[str], *, timeout: int = 900) -> dict[str, Probed | None]:
    """Query one nixpkgs revision about many package names at once."""
    if not names:
        return {}

    expr = _PROBE.format(
        rev=nix_string(rev),
        system=nix_string(current_system()),
        names=" ".join(nix_string(n) for n in sorted(set(names))),
    )
    raw = eval_json(expr, timeout=timeout)
    if not isinstance(raw, dict):
        raise TypeError("probe did not return an attribute set")

    result: dict[str, Probed | None] = {}
    for name, value in raw.items():
        if not isinstance(value, dict):
            result[name] = None
            continue
        path, line = _split_position(value.get("position"))
        result[name] = Probed(
            version=value.get("version"),
            drv_name=value.get("name"),
            path=path,
            line=line,
            out_path=value.get("storePath"),
        )
    return result

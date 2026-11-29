# ─────────────────────────────────────────────────────────────────────────────
# The package.
#
# Written callPackage-style so it can be built two ways:
#
#   * from this flake's overlay, which leaves `src` and `version` at their
#     defaults and builds against the host's nixpkgs;
#
#   * directly by a packages.nix entry with `source = "github"` and no recipe,
#     in which case the caller passes `src` and `version` explicitly — this is
#     why both are optional arguments rather than hardcoded.
#
# Watch out for one trap: `pkgs.src` exists in nixpkgs as a deprecation stub
# that throws, and callPackage fills every argument it can find in pkgs, with
# autoArgs beating defaults. So the `src ? ./.` below is only reached when
# callPackage is handed an explicit `src`. Every caller here passes one; if you
# add another, do the same.
#
# Deliberately no NixOS module: nixup is a CLI, it has nothing to configure and
# nothing to install on your behalf. Put it in your package list like any other
# program.
# ─────────────────────────────────────────────────────────────────────────────
{
  lib,
  python3Packages,
  git,
  src ? ./.,
  version ? "0.1.0",
}:

python3Packages.buildPythonApplication {
  pname = "nixup";
  inherit src version;

  pyproject = true;
  build-system = [ python3Packages.setuptools ];

  dependencies = [ python3Packages.textual ];

  # nixup shells out to `git ls-remote` to learn where a branch points, and to
  # `nix eval` to read packages.nix and query pinned nixpkgs trees.
  #
  # --suffix, not --prefix: on a NixOS host the user's own git and nix win, and
  # these are only a fallback. `nix` itself is deliberately not in the closure —
  # it is always present on the systems this tool targets, and pinning a second
  # copy of it would be silly.
  makeWrapperArgs = [
    "--suffix"
    "PATH"
    ":"
    (lib.makeBinPath [ git ])
  ];

  # No test suite yet; keep the hook honest instead of letting it claim success.
  doCheck = false;

  pythonImportsCheck = [ "nixup" ];

  meta = {
    description = "See how far behind your declarative NixOS package list has drifted";
    longDescription = ''
      nixup reads a packages.nix that declares, per program, which nixpkgs
      snapshot or git revision it comes from. It reports the version you have
      pinned against the version the tracked branch currently offers, tells you
      whether the newer build is already in the binary cache, and can list the
      individual commits that touched a given package since your pin.
    '';
    homepage = "https://github.com/pillowbanana/nixup";
    license = lib.licenses.unlicense;
    mainProgram = "nixup";
    platforms = lib.platforms.unix;
  };
}

{
  description = "See how far behind your declarative NixOS package list has drifted";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { self, nixpkgs }:
    let
      inherit (nixpkgs) lib;

      # Pure Python with no compiled bits, but it only makes sense next to a Nix
      # installation, so: unix only.
      systems = [
        "x86_64-linux"
        "aarch64-linux"
        "x86_64-darwin"
        "aarch64-darwin"
      ];
      forAllSystems = f: lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});

      # `src = ./.` is passed explicitly rather than left to the default in
      # package.nix, because `pkgs.src` exists in nixpkgs as a deprecation stub
      # that throws, and callPackage fills any argument it can find in pkgs —
      # defaults lose to autoArgs. Without this the build dies complaining about
      # a package called "src".
      mkNixup = pkgs: pkgs.callPackage ./package.nix { src = ./.; };
    in
    {
      # The useful entry point for a host that pins this repo by revision:
      # applying the overlay builds nixup against the *host's* nixpkgs instead of
      # the one pinned above, which keeps a second nixpkgs out of the closure.
      overlays.default = final: _prev: {
        nixup = final.callPackage ./package.nix { src = ./.; };
      };

      packages = forAllSystems (pkgs: rec {
        nixup = mkNixup pkgs;
        default = nixup;
      });

      apps = forAllSystems (pkgs: rec {
        nixup = {
          type = "app";
          program = lib.getExe (mkNixup pkgs);
          meta.description = "Report package drift in a declarative NixOS config";
        };
        default = nixup;
      });

      checks = forAllSystems (pkgs: {
        package = mkNixup pkgs;

        ruff =
          pkgs.runCommand "nixup-ruff" { nativeBuildInputs = [ pkgs.ruff ]; }
            ''
              cd ${./.}
              ruff check nixup
              ruff format --check nixup
              touch "$out"
            '';
      });

      devShells = forAllSystems (pkgs: {
        default = pkgs.mkShellNoCC {
          packages = [
            (pkgs.python3.withPackages (ps: [
              ps.textual
              ps.textual-dev
            ]))
            pkgs.ruff
            pkgs.git
          ];
        };
      });

      formatter = forAllSystems (pkgs: pkgs.nixfmt);
    };
}

# nixup

A companion for NixOS configurations that declare their packages, and the
revision each one comes from, in a single list.

If your `packages.nix` looks like this —

```nix
{
  sources = rec {
    base = stable;
    # Any commit from the branch. Prefer a channel branch: Hydra builds those
    # before advancing them, so their tips are in the binary cache.
    stable   = "0000000000000000000000000000000000000000"; # from nixos-25.11
    unstable = "1111111111111111111111111111111111111111"; # from nixpkgs-unstable
  };

  programs = [
    { name = "ripgrep"; desc = "fast grep"; }
    { name = "jq";      desc = "json filter"; }
    { name = "helix";   desc = "editor";    source = "unstable"; }

    { name = "my-tool";
      source = "github";
      owner = "someone"; repo = "my-tool";
      rev = "2222222222222222222222222222222222222222";
      recipe = ./pkgs/my-tool.nix;
      desc = "a repo with no nix support of its own"; }
  ];

  system = { pkgs, ... }: { /* services, hardware, fonts… */ };
}
```

— then `nixup` tells you what has drifted, and what catching up would cost:

```
sources
  base       0000000  nixos-25.11           → 3333333 (the OS)
  stable     0000000  nixos-25.11           → 3333333 (the OS)
  unstable   1111111  nixpkgs-unstable      → 4444444

  PROGRAM      SOURCE    PINNED    LATEST
↑ ripgrep      stable    14.1.0    14.1.1    cached
↑ helix        unstable  25.01     25.07     will build
  jq           stable    1.7.1     1.7.1
  my-tool      someone/my-tool     2222222   2222222
  …

4 of 38 behind. `nixup show <program>` lists the commits.
```

## Why the commit list matters

"ripgrep is 4000 commits behind" is a useless number: nixpkgs sees thousands of
commits a week and two of them touch your package. Nix knows which file defines
each package (`meta.position`), so nixup filters the history down to that file:

```
$ nixup show ripgrep
ripgrep — fast grep
  source   stable
  version  14.1.0  →  14.1.1
  defined  pkgs/by-name/ri/ripgrep/package.nix
  cache    cached

2 commits touching this package since your pin, newest first:

  aaaaaaaaa  2026-03-14  ripgrep: 14.1.0 -> 14.1.1
  bbbbbbbbb  2026-02-02  ripgrep: use the caller's pcre2
```

## Why "cached" / "will build" matters

A store path's hash names its `.narinfo` in the binary cache, so one HEAD
request to `cache.nixos.org` answers whether a newer build already exists:
`cached` means updating costs a download, `will build` means it costs a compile.

Hydra builds the channel branches before advancing them, so a revision taken
from a branch tip is cached by construction. Revisions plucked out of `master`
usually are too — "usually" being exactly the sort of thing worth checking
rather than assuming.

## Commands

```
nixup                      the table
nixup --outdated           only what has drifted
nixup --json               machine-readable
nixup show <program>       the commits between your pin and the tracked tip
nixup tui                  interactive: browse, drill down, write a revision back
```

Flags: `-C DIR` / `$NIXUP_NIXOS_DIR` to point at a config other than
`/etc/nixos`, and `--no-cache-check` to skip the binary-cache queries.

In the TUI: `enter` opens a program, `o` filters to the outdated ones, `r`
refreshes, and in the detail view `y` copies a revision while `a` writes it into
`packages.nix` — after showing you the exact one-line diff and asking.

Note what `a` does for a package that comes from nixpkgs. Such a package has no
revision of its own; it cites a *snapshot* by name. Pinning a commit therefore
moves that whole snapshot, and every program citing it. nixup says how many
before it asks. To move one package alone, give it its own entry in `sources`
and point only that program at it.

## Install

As a flake input pinned by revision, built against your own nixpkgs:

```nix
{ name = "nixup";
  source = "flake";
  owner = "pillowbanana"; repo = "nixup";
  rev = "<a full 40-character commit>";
  overlay = true;
  desc = "package drift report"; }
```

Or without the flake machinery at all — the repo's `package.nix` is a plain
`callPackage` function, so a `source = "github"` entry with no `recipe` works
too. Elsewhere: `nix run github:pillowbanana/nixup`, or
`nix profile install github:pillowbanana/nixup`.

## Configuration

`sources` maps a name to a revision, which is everything a rebuild needs — a
revision is a complete answer. But to say "N behind", nixup has to know which
*branch* each snapshot follows, and a revision does not carry that: a commit
does not belong to a branch, a branch is a movable pointer at a commit.

So nixup guesses — anything with `unstable` in the name follows
`nixpkgs-unstable`; `stable`, `base` and `release` follow `nixos-<your
release>`, read from `/etc/os-release`. Override in `nixup.toml` next to
`packages.nix`, or in `~/.config/nixup/config.toml`:

```toml
[branches]
stable = "nixos-25.11"
unstable = "nixpkgs-unstable"
old-editor = "nixos-24.11"
```

## Rate limits

The table costs **no** GitHub API calls: branch tips come from `git ls-remote`,
versions from `nix eval`, cache status from `cache.nixos.org`. Only the commit
lists use the API, which allows 60 requests an hour unauthenticated — enough,
since they are fetched one program at a time and cached for six hours under
`~/.cache/nixup`. Set `GITHUB_TOKEN` to raise the ceiling to 5000/hour.

## Known limits

- **Renamed packages lose history.** The commit filter follows a path, so if a
  package moved inside nixpkgs (into `pkgs/by-name`, say) only the commits since
  the move show up. The version numbers are still right.
- **Packages with no `version`.** A few derivations do not set one; nixup falls
  back to the derivation name.
- **Each extra revision costs an evaluation.** Every distinct revision in
  `sources` means another `nix eval` of the whole of nixpkgs — a couple of
  seconds and a few hundred megabytes each. Two or three snapshots is
  comfortable; fifteen is not.
- **Private repositories cannot be checked.** GitHub answers 401 for a repo you
  cannot read and for one that does not exist, so nixup reports both the same
  way rather than guessing.

## Requirements

`nix` and `git` on `PATH`, and Python 3.11+. The TUI needs
[textual](https://textual.textualize.io/); the rest is standard library.

## Licence

Unlicense — public domain.

"""Command line entry point."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import config as config_mod
from . import render, report
from .forge import ForgeError
from .nix import NixError


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nixup",
        description=(
            "See how far behind the programs in your packages.nix have drifted, "
            "and what it would cost to catch up."
        ),
    )
    parser.add_argument(
        "-C",
        "--dir",
        type=Path,
        default=None,
        metavar="DIR",
        help="directory holding packages.nix (default: /etc/nixos, or $NIXUP_NIXOS_DIR)",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--outdated", action="store_true", help="only list programs that are behind"
    )
    parser.add_argument(
        "--no-cache-check",
        action="store_true",
        help="skip asking cache.nixos.org whether the newer builds are prebuilt",
    )

    sub = parser.add_subparsers(dest="command")

    show = sub.add_parser(
        "show",
        help="list the commits between one program's pin and the tip it tracks",
    )
    show.add_argument("program", help="name as written in packages.nix")

    sub.add_parser("tui", help="interactive table with per-program commit logs")

    return parser


def _load(args) -> report.Report:
    cfg = config_mod.load(args.dir)
    return report.build(cfg, check_cache=not args.no_cache_check)


def _cmd_show(args) -> int:
    rep = _load(args)
    match = next((r for r in rep.rows if r.program.name == args.program), None)
    if match is None:
        print(f"nixup: no program called {args.program!r} in {rep.config.path}", file=sys.stderr)
        candidates = [r.program.name for r in rep.rows if args.program in r.program.name]
        if candidates:
            print("did you mean: " + ", ".join(candidates), file=sys.stderr)
        return 1

    try:
        commits = report.commits_for(match)
    except ForgeError as exc:
        print(render.detail(match, []))
        print(f"\nnixup: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(
            json.dumps(
                {
                    "program": match.program.name,
                    "commits": [vars(c) for c in commits],
                },
                indent=2,
            )
        )
    else:
        print(render.detail(match, commits))
    return 0


def _cmd_tui(args) -> int:
    try:
        from .tui import run
    except ImportError as exc:  # textual missing in a bare checkout
        print(f"nixup: the TUI needs textual installed ({exc})", file=sys.stderr)
        return 1
    return run(_load(args))


def _cmd_table(args) -> int:
    rep = _load(args)
    if args.json:
        print(json.dumps(report.to_json(rep), indent=2))
    else:
        print(render.table(rep, only_outdated=args.outdated))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "show":
            return _cmd_show(args)
        if args.command == "tui":
            return _cmd_tui(args)
        return _cmd_table(args)
    except (NixError, ForgeError, FileNotFoundError) as exc:
        print(f"nixup: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

"""Talking to Nix.

Everything here funnels through `nix eval`. That is deliberate: packages.nix is
a Nix expression, and the only thing that can be trusted to parse a Nix
expression is Nix. Writing a parser would mean reimplementing laziness, `rec`,
string interpolation and operator precedence just to read a config file.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from functools import lru_cache


class NixError(RuntimeError):
    """A `nix` invocation failed, with its stderr attached."""


def _run(args: list[str], timeout: int) -> str:
    if shutil.which("nix") is None:
        raise NixError(
            "`nix` is not on PATH. nixup is a tool for Nix-managed systems and "
            "cannot do anything without it."
        )
    try:
        proc = subprocess.run(
            ["nix", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise NixError(f"`nix {args[0]}` timed out after {timeout}s") from exc

    if proc.returncode != 0:
        # Nix errors are multi-line and the useful part is usually at the end.
        tail = "\n".join(proc.stderr.strip().splitlines()[-12:])
        raise NixError(tail or f"`nix {args[0]}` failed with status {proc.returncode}")
    return proc.stdout


def eval_json(expr: str, *, impure: bool = False, timeout: int = 900) -> object:
    """Evaluate a Nix expression and decode its JSON value."""
    args = ["eval", "--json", "--expr", expr]
    if impure:
        args.append("--impure")
    return json.loads(_run(args, timeout))


def eval_raw(expr: str, *, impure: bool = False, timeout: int = 120) -> str:
    args = ["eval", "--raw", "--expr", expr]
    if impure:
        args.append("--impure")
    return _run(args, timeout).strip()


@lru_cache(maxsize=1)
def current_system() -> str:
    """The Nix system double of this machine, e.g. "x86_64-linux"."""
    return eval_raw("builtins.currentSystem", impure=True)


def nix_string(value: str) -> str:
    """Quote a Python string as a Nix string literal."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
    return f'"{escaped}"'

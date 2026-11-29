"""Where branches point, and which commits touched what.

Two different jobs with two different costs:

  * Resolving a branch to a revision is free and unlimited — `git ls-remote`
    asks the remote directly, no API, no rate limit. The main table only ever
    needs this.

  * Listing commits needs the GitHub API, which allows 60 requests an hour
    unauthenticated. With a list of fifty programs that budget is gone in one
    pass, so commit lists are fetched on demand (one package at a time) and
    cached on disk. Set GITHUB_TOKEN to raise the ceiling to 5000/h.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

API = "https://api.github.com"
_CACHE_TTL = 6 * 3600


class ForgeError(RuntimeError):
    pass


class RateLimited(ForgeError):
    """GitHub refused the request because the hourly budget is spent."""


@dataclass(frozen=True)
class Commit:
    sha: str
    date: str  # ISO-8601, as GitHub returns it
    subject: str
    author: str

    @property
    def short(self) -> str:
        return self.sha[:9]

    @property
    def day(self) -> str:
        return self.date[:10]


# ── branch resolution ────────────────────────────────────────────────────────


def ls_remote(url: str, ref: str = "HEAD") -> str | None:
    """The revision a remote ref currently points at.

    Returns None when the remote is reachable but has no such ref; raises when
    the remote itself could not be read. The distinction matters: a private or
    renamed repository must not look like "up to date".
    """
    if shutil.which("git") is None:
        raise ForgeError("`git` is not on PATH")
    try:
        proc = subprocess.run(
            ["git", "ls-remote", "--exit-code", url, ref],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
            # Without this, git blocks forever asking for a username whenever
            # GitHub answers 401 — which is also what it answers for a repo you
            # cannot see, so this is the common path, not the rare one.
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired:
        raise ForgeError(f"git ls-remote {url} timed out") from None

    if proc.returncode == 2:
        return None  # reachable, but nothing matches `ref`
    if proc.returncode != 0:
        detail = proc.stderr.strip().splitlines()
        hint = detail[-1] if detail else f"git exited {proc.returncode}"
        if "could not read Username" in hint or "Authentication failed" in hint:
            hint = "repository is private or does not exist (GitHub answers 401 for both)"
        raise ForgeError(hint)
    for line in proc.stdout.splitlines():
        sha, _, name = line.partition("\t")
        if name.strip() in (ref, f"refs/heads/{ref}", f"refs/tags/{ref}"):
            return sha.strip()
    first = proc.stdout.split("\t", 1)[0].strip()
    return first or None


# ── the API, with a disk cache ───────────────────────────────────────────────


def _cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")
    path = Path(base) / "nixup"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _cached_get(url: str, *, ttl: int = _CACHE_TTL) -> object:
    key = hashlib.sha256(url.encode()).hexdigest()[:32]
    entry = _cache_dir() / f"{key}.json"

    if entry.is_file() and time.time() - entry.stat().st_mtime < ttl:
        try:
            return json.loads(entry.read_text())
        except (OSError, json.JSONDecodeError):
            pass

    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "nixup",
            **(
                {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}"}
                if os.environ.get("GITHUB_TOKEN")
                else {}
            ),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            raise RateLimited(
                "GitHub rate limit reached (60 requests/hour without a token). "
                "Set GITHUB_TOKEN for 5000/hour, or try again later."
            ) from exc
        raise ForgeError(f"GitHub returned {exc.code} for {url}") from exc
    except urllib.error.URLError as exc:
        raise ForgeError(f"could not reach GitHub: {exc.reason}") from exc

    try:
        entry.write_text(json.dumps(payload))
    except OSError:
        pass  # a cold cache is a slow day, not a failure
    return payload


def _commits_from(payload: object) -> list[Commit]:
    out = []
    for item in payload if isinstance(payload, list) else []:
        commit = item.get("commit", {}) if isinstance(item, dict) else {}
        author = commit.get("author") or {}
        out.append(
            Commit(
                sha=item.get("sha", ""),
                date=author.get("date", ""),
                subject=(commit.get("message") or "").splitlines()[0],
                author=author.get("name", ""),
            )
        )
    return out


def commits_touching(
    owner: str,
    repo: str,
    path: str,
    *,
    sha: str,
    since: str | None = None,
    limit: int = 60,
) -> list[Commit]:
    """Commits reachable from `sha` that changed `path`, newest first.

    This is the drill-down the main table cannot afford: it answers "what
    actually changed about *this* package" rather than "how far has nixpkgs
    moved", which for a tree the size of nixpkgs are wildly different questions.
    """
    query = urllib.parse.urlencode(
        {
            "path": path,
            "sha": sha,
            "per_page": min(limit, 100),
            **({"since": since} if since else {}),
        }
    )
    return _commits_from(_cached_get(f"{API}/repos/{owner}/{repo}/commits?{query}"))


@dataclass(frozen=True)
class Comparison:
    ahead_by: int
    behind_by: int
    commits: list[Commit]


def compare(owner: str, repo: str, base: str, head: str) -> Comparison:
    """How `head` relates to `base`, with the commits in between.

    Used for pinned repositories, where every commit is relevant — unlike
    nixpkgs, a small repo's history *is* the package's history.
    """
    payload = _cached_get(f"{API}/repos/{owner}/{repo}/compare/{base}...{head}")
    if not isinstance(payload, dict):
        raise ForgeError("unexpected compare payload")
    commits = _commits_from(payload.get("commits"))
    commits.reverse()  # GitHub returns oldest-first here; be consistent
    return Comparison(
        ahead_by=int(payload.get("ahead_by") or 0),
        behind_by=int(payload.get("behind_by") or 0),
        commits=commits,
    )


def commit_date(owner: str, repo: str, rev: str) -> str | None:
    payload = _cached_get(f"{API}/repos/{owner}/{repo}/commits/{rev}")
    if isinstance(payload, dict):
        return ((payload.get("commit") or {}).get("author") or {}).get("date")
    return None

"""Is this build already in the binary cache?

The single most useful thing to know before changing a revision, and the one
that turns updating from an act of faith into a decision. A store path's hash is
the name of its .narinfo on the cache, so one cheap HEAD request answers it:

    200 → a prebuilt binary exists, updating costs a download
    404 → nothing there, updating costs a compile

Hydra builds the channel branches before advancing them, so a revision taken
from a branch tip is cached by construction. A commit plucked out of master
usually is too — but "usually" is exactly the kind of thing worth checking
rather than assuming.
"""

from __future__ import annotations

import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

SUBSTITUTER = "https://cache.nixos.org"


def is_cached(store_hash: str, *, substituter: str = SUBSTITUTER, timeout: int = 15) -> bool | None:
    """True if cached, False if not, None if the cache could not be reached."""
    if not store_hash:
        return None
    request = urllib.request.Request(
        f"{substituter}/{store_hash}.narinfo",
        method="HEAD",
        headers={"User-Agent": "nixup"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status == 200
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        return None
    except (urllib.error.URLError, TimeoutError):
        return None


def are_cached(
    store_hashes: list[str], *, substituter: str = SUBSTITUTER, workers: int = 16
) -> dict[str, bool | None]:
    """Check many paths at once; they are independent HEAD requests."""
    unique = [h for h in dict.fromkeys(store_hashes) if h]
    if not unique:
        return {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = pool.map(lambda h: is_cached(h, substituter=substituter), unique)
        return dict(zip(unique, results))

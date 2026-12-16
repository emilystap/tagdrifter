"""Cover image file names: which file in a folder is its cover, and the name it should have."""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from typing import Any

COVER_FILE_CHECK = "album.cover_file"


def cover_names(options: Mapping[str, Any]) -> tuple[str, ...]:
    """The accepted names, from the `album.cover_file` check's options (none = off)."""
    names = options.get("names", ())
    return (names,) if isinstance(names, str) else tuple(names)


def _key(name: str) -> str:
    """The same for names that differ only in letter case or .jpeg / .jpg (one format)."""
    stem, ext = os.path.splitext(name.casefold())
    return stem + (".jpg" if ext == ".jpeg" else ext)


def find_cover(names: Iterable[str], present: Iterable[str]) -> tuple[str, list[str]] | None:
    """(accepted name, files that stand for it) for a folder's files, or None without a cover.
    The files are just the accepted name itself when it's there; otherwise every variant of
    it (`Cover.jpg`, `cover.jpeg`), of which a single one can be renamed to it."""
    names, present = list(names), sorted(present)
    for name in names:
        if name in present:
            return name, [name]
    for name in names:
        if variants := [p for p in present if _key(p) == _key(name)]:
            return name, variants
    return None


def cover_rename(names: Iterable[str], present: Iterable[str]) -> tuple[str, str] | None:
    """(current name, accepted name) when the cover has another spelling of an accepted name.
    None when several files could take it: which one to keep isn't ours to pick."""
    found = find_cover(names, present)
    if found is None or len(found[1]) != 1 or found[1][0] == found[0]:
        return None
    return found[1][0], found[0]

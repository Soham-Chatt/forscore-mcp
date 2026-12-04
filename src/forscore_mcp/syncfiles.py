"""forScore's per-score sync files.

forScore syncs metadata between devices through one ``<pdf name>.itm`` file per score in
``Preferences/Sync`` (a gzipped binary plist), not through the database. The app rewrites a
score's file whenever it is edited in the app and notices changed files by size and mtime
(``.syncFolderState``). Edits made directly in the database must therefore also be written
here, or other devices never see them. Bookmarks live inside their score's file, under
``bookmarks``, with capitalised keys and matched by ``Identifier`` (the bookmark's UUID).
File paths inside sync files are in Unicode NFD, as macOS file names are.
Libraries and setlists have one file each, ``<title>.lib`` and ``<title>.set``; renaming one
replaces its file. forScore picks up added and removed files on its next launch.
See docs/schema.md.
"""

from __future__ import annotations

import gzip
import plistlib
import shutil
import unicodedata
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import keys
from .models import Item, ItemKind, parse_duration

SUFFIX = ".itm"
LIBRARY_SUFFIX = ".lib"
SETLIST_SUFFIX = ".set"
_SUFFIXES = (SUFFIX, LIBRARY_SUFFIX, SETLIST_SUFFIX)
_SEPARATOR = ", "
# Keys forScore writes into every library/setlist file alongside the data.
_RECOVERABLE = {
    LIBRARY_SUFFIX: ["index", "title"],
    SETLIST_SUFFIX: ["items", "lastPlayed", "library", "menuIndex", "title"],
}


def _join(values: list[str]) -> str | None:
    return _SEPARATOR.join(values) or None


def _key(item: Item) -> int | None:
    return keys.encode(item.key) if item.key and not item.key.startswith("unknown") else None


def _duration_part(index: int) -> Callable[[Item], int | None]:
    return lambda item: parse_duration(item.duration)[index] if item.duration else None


# Item -> sync-file value, per key. None or "" removes the key, as forScore does.
_Getter = Callable[[Item], Any]
_COMMON: dict[str, _Getter] = {
    "title": lambda i: i.title,
    "composer": lambda i: _join(i.composers),
    "genre": lambda i: _join(i.genres),
    "reference": lambda i: i.reference,
    "key": _key,
    "rating": lambda i: i.rating,
    "difficulty": lambda i: i.difficulty,
    "minutes": _duration_part(0),
    "seconds": _duration_part(1),
}
SCORE_FIELDS: dict[str, _Getter] = {
    **_COMMON,
    "keywords": lambda i: _join(i.tags),
    "labels": lambda i: _join(i.labels),
    "libraries": lambda i: _join(i.libraries),
}
BOOKMARK_FIELDS: dict[str, _Getter] = {
    **{name.capitalize(): get for name, get in _COMMON.items()},
    "Keyword": lambda i: _join(i.tags),
    "Label": lambda i: _join(i.labels),
}
# Keys forScore writes into every bookmark entry alongside the data.
_BOOKMARK_PADDED = [
    "BPM", "Composer", "Difficulty", "Fadeout", "FilePath", "First Page", "Genre", "Identifier",
    "Indent", "Key", "Keyword", "Label", "Last Page", "MIDI", "Minutes", "Pitch", "Presets",
    "Rating", "Recordings", "Reference", "Seconds", "Shortcut", "Signature", "Title", "Tracks",
    "Version", "Versions",
]  # fmt: skip
_LIST_FIELDS = {"composer", "genre", "keywords", "labels", "libraries", "keyword", "label"}


@dataclass(frozen=True)
class Drift:
    item: str
    field: str
    sync_file: Any
    library: Any

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def sync_dir(library_path: Path) -> Path:
    return library_path.parent / "Sync"


def path_for(directory: Path, item: Item) -> Path | None:
    return directory / f"{item.path}{SUFFIX}" if item.path else None


def read(path: Path) -> dict[str, Any]:
    return plistlib.loads(gzip.decompress(path.read_bytes()))


def write(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(gzip.compress(plistlib.dumps(data, fmt=plistlib.FMT_BINARY)))
    tmp.replace(path)


def update(directory: Path, item: Item) -> bool:
    """Write ``item``'s metadata into its sync file, keeping all other keys.

    Returns False if there is nothing to update yet (forScore creates the file or bookmark
    entry itself later).
    """
    path = path_for(directory, item)
    if path is None or not path.exists():
        return False
    data = read(path)
    entry, fields = _entry(data, item)
    if entry is None:
        return False
    for name, get in fields.items():
        value = get(item)
        if value in (None, ""):
            entry.pop(name, None)
        else:
            entry[name] = value
    write(path, data)
    return True


def add_bookmark(directory: Path, bookmark: Item) -> bool:
    """Add a new bookmark's entry to its score's sync file; `update` then fills in metadata.

    Returns False if the score has no sync file yet (forScore writes it, bookmarks included).
    """
    path = path_for(directory, bookmark)
    if path is None or not path.exists() or bookmark.pages is None:
        return False
    data = read(path)
    bookmarks = data.setdefault("bookmarks", [])
    if any(isinstance(b, dict) and b.get("Identifier") == bookmark.uuid for b in bookmarks):
        return False
    first, _, last = bookmark.pages.partition("-")
    bookmarks.append(
        {
            "kRecoverablePaddedKeys": _BOOKMARK_PADDED,
            "FilePath": _nfd(bookmark.path or ""),
            "Title": bookmark.title,
            "Identifier": bookmark.uuid,
            "First Page": int(first),
            "Last Page": int(last or first),
        }
    )
    write(path, data)
    return True


def remove_bookmark(directory: Path, bookmark: Item) -> bool:
    """Remove a deleted bookmark's entry from its score's sync file."""
    path = path_for(directory, bookmark)
    if path is None or not path.exists():
        return False
    data = read(path)
    kept = [
        b
        for b in data.get("bookmarks", [])
        if not (isinstance(b, dict) and b.get("Identifier") == bookmark.uuid)
    ]
    if len(kept) == len(data.get("bookmarks", [])):
        return False
    data["bookmarks"] = kept
    write(path, data)
    return True


def drift(directory: Path, items: list[Item]) -> list[Drift]:
    """Fields where an item's sync file disagrees with the library (what other devices see)."""
    found = []
    cache: dict[Path, dict[str, Any]] = {}
    for item in items:
        path = path_for(directory, item)
        if path is None or not path.exists():
            continue
        if path not in cache:
            cache[path] = read(path)
        entry, fields = _entry(cache[path], item)
        if entry is None:
            found.append(Drift(item.name, "bookmark", None, item.title))
            continue
        for name, get in fields.items():
            expected, actual = get(item), entry.get(name)
            if _normalise(name, actual) != _normalise(name, expected):
                found.append(Drift(item.name, name, actual, expected))
    return found


def write_collection(
    directory: Path, suffix: str, record: dict[str, Any], *, old_title: str | None = None
) -> None:
    """Write a library (``.lib``) or setlist (``.set``) file from ``record``.

    Keeps other keys of the existing file (``old_title``'s, when renaming) and removes the
    old file after a rename.
    """
    old = directory / f"{old_title or record['title']}{suffix}"
    data = read(old) if old.exists() else {}
    data |= record
    for item in data.get("items", []):
        if isinstance(item, dict) and isinstance(item.get("FilePath"), str):
            item["FilePath"] = _nfd(item["FilePath"])
    data["kRecoverableDestination"] = 4
    data["kRecoverablePaddedKeys"] = _RECOVERABLE[suffix]
    new = directory / f"{record['title']}{suffix}"
    write(new, data)
    if old != new:
        old.unlink(missing_ok=True)


def remove_collection(directory: Path, suffix: str, title: str) -> None:
    (directory / f"{title}{suffix}").unlink(missing_ok=True)


def copy_dir(source: Path, target: Path, *, mirror: bool = False) -> None:
    """Copy the sync files (not forScore's hidden state files) for a backup or restore.

    With ``mirror``, library and setlist files in ``target`` that ``source`` lacks are removed
    (a restore must undo created and renamed ones). Score files are never removed.
    """
    target.mkdir(parents=True, exist_ok=True)
    if mirror:
        for suffix in (LIBRARY_SUFFIX, SETLIST_SUFFIX):
            for file in target.glob(f"*{suffix}"):
                if not (source / file.name).exists():
                    file.unlink()
    for suffix in _SUFFIXES:
        for file in source.glob(f"*{suffix}"):
            shutil.copy2(file, target / file.name)


def _nfd(path: str) -> str:
    return unicodedata.normalize("NFD", path)


def _entry(data: dict[str, Any], item: Item) -> tuple[dict[str, Any] | None, dict[str, _Getter]]:
    if item.kind is ItemKind.SCORE:
        return data, SCORE_FIELDS
    for bookmark in data.get("bookmarks", []):
        if isinstance(bookmark, dict) and bookmark.get("Identifier") == item.uuid:
            return bookmark, BOOKMARK_FIELDS
    return None, BOOKMARK_FIELDS


def _normalise(name: str, value: Any) -> Any:
    if value in (None, "", 0):
        return None
    if name.lower() in _LIST_FIELDS:  # forScore may reorder list values
        return frozenset(v.strip() for v in str(value).split(","))
    return value

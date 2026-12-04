"""Declarative changesets: parse, run against a Store, report what changed.

A changeset is JSON (see examples/changeset.example.json)::

    {
      "renames": {"composers": {"Chopin": "Frédéric Chopin"}},
      "sort_names": {"Ralph Vaughan Williams": "Vaughan Williams"},
      "items": [
        {"match": "Waltz in B Minor",            # UUID, exact title, or "Score › Bookmark"
         "set": {"title": "Waltz in B minor", "reference": "Op. 69 No. 2", "key": "B minor",
                 "rating": 4, "difficulty": 2, "duration": "2:45", "genres": ["Romantic"]},
         "add": {"tags": ["ABRSM Grade 5"], "libraries": ["Personal"]},
         "remove": {"tags": ["Old tag"]}}
      ],
      "prune": true,                             # delete values left unused (default)
      "bookmarks": {"create": [{"score": "Album für die Jugend", "title": "Soldatenmarsch",
                                "pages": "2"}],                  # "7" or "7-9"
                    "delete": ["Kinderszenen › Träumerei"]},
      "libraries": {"create": ["Technique"], "rename": {"Personal": "Repertoire"},
                    "delete": ["ABRSM - Grade 4"]},
      "setlists": {"create": {"Lesson ideas": ["Wet Hands", "<uuid>"]},
                   "rename": {"Old name": "New name"},
                   "set": {"Lesson ideas": ["Sweden"]},       # replace the entries, in order
                   "delete": ["Old setlist"]}
    }

"scores" is accepted as an alias of "items". Library changes run first, then bookmark
deletions and creations, then renames and sort names, so item entries may already use new
libraries, bookmarks and names. Setlist changes run last; their entries are scores or
bookmarks, matched like items. Library, bookmark and setlist changes need direct writes
(forScore's CSV import cannot make them).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .errors import ChangesetError
from .models import FIELDS, MAX_DIFFICULTY, MAX_RATING, SCALAR_FIELDS, Item, MetaKind
from .repository import Store
from .syncfiles import LIBRARY_SUFFIX, SETLIST_SUFFIX

_KINDS = {kind.value: kind for kind in MetaKind}
_INT_FIELDS = {"rating": MAX_RATING, "difficulty": MAX_DIFFICULTY}
_SECTIONS = {
    "renames", "sort_names", "items", "scores", "prune", "libraries", "setlists", "bookmarks",
}  # fmt: skip
_PAGES = re.compile(r"^\s*(\d+)\s*(?:-\s*(\d+)\s*)?$")


@dataclass(frozen=True)
class ItemChange:
    match: str
    set: dict[str, Any] = field(default_factory=dict)
    add: dict[MetaKind, list[str]] = field(default_factory=dict)
    remove: dict[MetaKind, list[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class Collections:
    """Library or setlist changes. ``entries`` (setlists only) maps a title to item matches."""

    create: dict[str, list[str]] = field(default_factory=dict)
    rename: dict[str, str] = field(default_factory=dict)
    entries: dict[str, list[str]] = field(default_factory=dict)
    delete: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.create or self.rename or self.entries or self.delete)


@dataclass(frozen=True)
class NewBookmark:
    score: str  # matched like an item
    title: str
    first: int
    last: int


@dataclass(frozen=True)
class Bookmarks:
    create: list[NewBookmark] = field(default_factory=list)
    delete: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Changeset:
    renames: dict[MetaKind, dict[str, str]] = field(default_factory=dict)
    sort_names: dict[str, str] = field(default_factory=dict)
    items: list[ItemChange] = field(default_factory=list)
    prune: bool = True
    libraries: Collections = field(default_factory=Collections)
    setlists: Collections = field(default_factory=Collections)
    bookmarks: Bookmarks = field(default_factory=Bookmarks)

    @property
    def needs_direct(self) -> bool:
        """True if it changes libraries, setlists or bookmarks, which the CSV import cannot."""
        return not (
            self.libraries.empty and self.setlists.empty
            and not self.bookmarks.create and not self.bookmarks.delete
        )  # fmt: skip


# A sync-file change for a library (".lib") or setlist (".set"): (suffix, old title, new
# title). Old None: created; new None: deleted; both: renamed or changed.
FileChange = tuple[str, str | None, str | None]


@dataclass
class Report:
    """Outcome of running a changeset. ``changes`` maps item name -> field -> [before, after].

    Changed items that share a name are keyed ``"name (uuid)"`` so none is hidden.
    """

    dry_run: bool
    changes: dict[str, dict[str, list[Any]]] = field(default_factory=dict)
    renamed: dict[str, dict[str, str]] = field(default_factory=dict)
    sort_names: dict[str, str] = field(default_factory=dict)
    pruned: dict[str, list[str]] = field(default_factory=dict)
    libraries: dict[str, Any] = field(default_factory=dict)
    setlists: dict[str, Any] = field(default_factory=dict)
    bookmarks: dict[str, Any] = field(default_factory=dict)
    backup: str | None = None
    sync_files_updated: int = 0
    updated: list[Item] = field(default_factory=list, repr=False)  # after-state, not serialised
    previous: list[Item] = field(default_factory=list, repr=False)  # before-state of the same
    extra: dict[str, Any] = field(default_factory=dict)  # write-method details (CSV import...)
    file_changes: list[FileChange] = field(default_factory=list, repr=False)
    added_bookmarks: list[Item] = field(default_factory=list, repr=False)
    removed_bookmarks: list[Item] = field(default_factory=list, repr=False)

    @property
    def empty(self) -> bool:
        return not (
            self.changes or self.renamed or self.sort_names or self.pruned
            or self.libraries or self.setlists or self.bookmarks
        )  # fmt: skip

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "items_changed": len(self.changes),
            "changes": self.changes,
            "renamed": self.renamed,
            "sort_names": self.sort_names,
            "pruned": self.pruned,
            **({"libraries": self.libraries} if self.libraries else {}),
            **({"setlists": self.setlists} if self.setlists else {}),
            **({"bookmarks": self.bookmarks} if self.bookmarks else {}),
            "backup": self.backup,
            "sync_files_updated": self.sync_files_updated,
            **self.extra,
        }


def parse(data: Any) -> Changeset:
    if not isinstance(data, dict):
        raise ChangesetError("A changeset must be a JSON object.")
    _only(data, _SECTIONS, "changeset")
    if "items" in data and "scores" in data:
        raise ChangesetError("Use either 'items' or 'scores', not both.")
    renames = {
        _kind(name): _str_map(mapping, f"renames.{name}")
        for name, mapping in _dict(data.get("renames", {}), "renames").items()
    }
    entries = data.get("items", data.get("scores", []))
    if not isinstance(entries, list):
        raise ChangesetError("'items' must be a list.")
    prune = data.get("prune", True)
    if not isinstance(prune, bool):
        raise ChangesetError("'prune' must be true or false.")
    return Changeset(
        renames=renames,
        sort_names=_str_map(data.get("sort_names", {}), "sort_names"),
        items=[_parse_item(entry, i) for i, entry in enumerate(entries)],
        prune=prune,
        libraries=_parse_libraries(data.get("libraries", {})),
        setlists=_parse_setlists(data.get("setlists", {})),
        bookmarks=_parse_bookmarks(data.get("bookmarks", {})),
    )


PageCount = Callable[[str], int | None]  # PDF file name -> its number of pages, if known


def run(
    store: Store, changeset: Changeset, *, dry_run: bool, page_count: PageCount | None = None
) -> Report:
    """Apply ``changeset`` to ``store`` (caller owns the transaction) and report the diff."""
    before = dict(zip(store.item_pks(), store.items(), strict=True))
    report = Report(dry_run=dry_run)
    touched: set[int] = _run_libraries(store, changeset.libraries, report)
    deleted, created = _run_bookmarks(store, changeset.bookmarks, report, page_count)
    touched = (touched - deleted) | created

    for kind, mapping in changeset.renames.items():
        for old, new in mapping.items():
            items = store.rename(kind, old, new)
            if items is not None:
                touched |= items
                report.renamed.setdefault(kind.value, {})[old] = new
    for composer, sort_name in changeset.sort_names.items():
        if store.set_sort_name(composer, sort_name):
            report.sort_names[composer] = sort_name

    for change in changeset.items:
        pk = store.find(change.match)
        for name, value in change.set.items():
            if name in _KINDS:
                store.set_values(pk, _KINDS[name], value)
            else:
                store.set_scalar(pk, name, value)
        for kind, values in change.add.items():
            store.add_values(pk, kind, values)
        for kind, values in change.remove.items():
            store.remove_values(pk, kind, values)
        touched.add(pk)
        if MetaKind.LIBRARIES in (*change.add, *change.remove) or "libraries" in change.set:
            touched.update(store.bookmark_pks(pk))

    if changeset.prune:
        for kind in MetaKind:
            if removed := store.prune(kind):
                report.pruned[kind.value] = removed
    _run_setlists(store, changeset.setlists, report)

    after = dict(zip(touched, store.items(touched), strict=True))
    for pk in created:  # diffed against an empty bookmark: shows everything it starts with
        before[pk] = Item(uuid=after[pk].uuid, title="", kind=after[pk].kind)
    changed = [pk for pk in store.item_pks() if pk in touched and after[pk] != before[pk]]
    names = Counter(after[pk].name for pk in changed)
    for pk in changed:
        item = after[pk]
        key = item.name if names[item.name] == 1 else f"{item.name} ({item.uuid})"
        report.changes[key] = _diff(before[pk], item)
    store.touch(changed)
    report.updated = [after[pk] for pk in changed]
    report.previous = [before[pk] for pk in changed]
    report.added_bookmarks = [after[pk] for pk in changed if pk in created]
    report.removed_bookmarks = [before[pk] for pk in deleted]
    return report


def _run_bookmarks(
    store: Store, change: Bookmarks, report: Report, page_count: PageCount | None
) -> tuple[set[int], set[int]]:
    """Delete, then create bookmarks; returns (deleted, created) primary keys."""
    deleted: set[int] = set()
    created: set[int] = set()
    summary: dict[str, list[str]] = {}
    for match in change.delete:
        pk = store.find(match)
        name = store.item(pk).name
        for title in store.delete_bookmark(pk):
            report.file_changes.append((SETLIST_SUFFIX, title, title))
        deleted.add(pk)
        summary.setdefault("deleted", []).append(name)
    for new in change.create:
        score_pk = store.find(new.score)
        score = store.item(score_pk)
        pages = page_count(score.path) if page_count and score.path else None
        if pages is not None and new.last > pages:
            raise ChangesetError(
                f"{score.name!r} has {pages} pages; bookmark {new.title!r} ends on page {new.last}."
            )
        pk = store.create_bookmark(score_pk, new.title, new.first, new.last)
        if pk is not None:
            created.add(pk)
            span = str(new.first) if new.first == new.last else f"{new.first}-{new.last}"
            summary.setdefault("created", []).append(f"{score.name} › {new.title} (p. {span})")
    report.bookmarks = summary
    return deleted, created


def _run_libraries(store: Store, change: Collections, report: Report) -> set[int]:
    """Create, rename and delete libraries; returns the items whose libraries changed."""
    touched: set[int] = set()
    summary: dict[str, Any] = {}
    for title in change.create:
        if store.create_library(title):
            summary.setdefault("created", []).append(title.strip())
            report.file_changes.append((LIBRARY_SUFFIX, None, title.strip()))
    for old, new in change.rename.items():
        members = store.rename_library(old, new)
        if members is not None and old != new.strip():
            touched |= members
            summary.setdefault("renamed", {})[old] = new.strip()
            report.file_changes.append((LIBRARY_SUFFIX, old, new.strip()))
    for title in change.delete:
        touched |= store.delete_library(title)
        summary.setdefault("deleted", []).append(title)
        report.file_changes.append((LIBRARY_SUFFIX, title, None))
    report.libraries = summary
    return {pk for item in touched for pk in (item, *store.bookmark_pks(item))}


def _run_setlists(store: Store, change: Collections, report: Report) -> None:
    summary: dict[str, Any] = {}
    for title, matches in change.create.items():
        if store.create_setlist(title, [store.find(m) for m in matches]):
            summary.setdefault("created", {})[title.strip()] = matches
            report.file_changes.append((SETLIST_SUFFIX, None, title.strip()))
    for old, new in change.rename.items():
        if store.rename_setlist(old, new) and old != new.strip():
            summary.setdefault("renamed", {})[old] = new.strip()
            report.file_changes.append((SETLIST_SUFFIX, old, new.strip()))
    for title, matches in change.entries.items():
        if store.set_setlist_items(title, [store.find(m) for m in matches]):
            summary.setdefault("entries_set", {})[title] = matches
            report.file_changes.append((SETLIST_SUFFIX, title, title))
    for title in change.delete:
        store.delete_setlist(title)
        summary.setdefault("deleted", []).append(title)
        report.file_changes.append((SETLIST_SUFFIX, title, None))
    report.setlists = summary


def _parse_libraries(value: Any) -> Collections:
    data = _dict(value, "libraries")
    _only(data, {"create", "rename", "delete"}, "libraries")
    return Collections(
        create={t: [] for t in _str_list(data.get("create", []), "libraries.create")},
        rename=_str_map(data.get("rename", {}), "libraries.rename"),
        delete=_str_list(data.get("delete", []), "libraries.delete"),
    )


def _parse_setlists(value: Any) -> Collections:
    data = _dict(value, "setlists")
    _only(data, {"create", "rename", "set", "delete"}, "setlists")

    def entries(name: str) -> dict[str, list[str]]:
        return {
            title: _str_list(matches, f"setlists.{name}.{title}") if matches else []
            for title, matches in _dict(data.get(name, {}), f"setlists.{name}").items()
        }

    return Collections(
        create=entries("create"),
        rename=_str_map(data.get("rename", {}), "setlists.rename"),
        entries=entries("set"),
        delete=_str_list(data.get("delete", []), "setlists.delete"),
    )


def _parse_bookmarks(value: Any) -> Bookmarks:
    data = _dict(value, "bookmarks")
    _only(data, {"create", "delete"}, "bookmarks")
    create = data.get("create", [])
    if not isinstance(create, list):
        raise ChangesetError("bookmarks.create must be a list.")
    return Bookmarks(
        create=[_parse_new_bookmark(entry, i) for i, entry in enumerate(create)],
        delete=_str_list(data.get("delete", []), "bookmarks.delete"),
    )


def _parse_new_bookmark(entry: Any, index: int) -> NewBookmark:
    where = f"bookmarks.create[{index}]"
    entry = _dict(entry, where)
    _only(entry, {"score", "title", "pages"}, where)
    score, title, pages = entry.get("score"), entry.get("title"), entry.get("pages")
    if not isinstance(score, str) or not score.strip():
        raise ChangesetError(f"{where}.score must be the score's UUID or title.")
    if not isinstance(title, str) or not title.strip():
        raise ChangesetError(f"{where}.title must be a non-empty string.")
    match = _PAGES.match(str(pages)) if isinstance(pages, str | int) else None
    if not match or isinstance(pages, bool):
        raise ChangesetError(f'{where}.pages must look like "7" or "7-9".')
    first = int(match[1])
    last = int(match[2] or first)
    if not 1 <= first <= last:
        raise ChangesetError(f"{where}.pages: the first page must be 1 or more, up to the last.")
    return NewBookmark(score, title.strip(), first, last)


def _diff(before: Item, after: Item) -> dict[str, list[Any]]:
    return {
        name: [before.get(name), after.get(name)]
        for name in FIELDS
        if before.get(name) != after.get(name)
    }


def _parse_item(entry: Any, index: int) -> ItemChange:
    where = f"items[{index}]"
    entry = _dict(entry, where)
    _only(entry, {"match", "set", "add", "remove"}, where)
    match = entry.get("match")
    if not isinstance(match, str) or not match:
        raise ChangesetError(f"{where}.match must be a UUID or title.")
    updates = _dict(entry.get("set", {}), f"{where}.set")
    _only(updates, set(FIELDS), f"{where}.set")
    for name, value in updates.items():
        here = f"{where}.set.{name}"
        if name in _KINDS:
            updates[name] = _str_list(value, here)
        elif name in _INT_FIELDS:
            if value is not None and (
                not isinstance(value, int) or isinstance(value, bool)
                or not 0 <= value <= _INT_FIELDS[name]
            ):  # fmt: skip
                raise ChangesetError(f"{here} must be 0-{_INT_FIELDS[name]} or null.")
        elif name in SCALAR_FIELDS and value is not None and not isinstance(value, str):
            raise ChangesetError(f"{here} must be text or null.")
    return ItemChange(
        match=match,
        set=updates,
        add=_kind_lists(entry.get("add", {}), f"{where}.add"),
        remove=_kind_lists(entry.get("remove", {}), f"{where}.remove"),
    )


def _kind_lists(value: Any, where: str) -> dict[MetaKind, list[str]]:
    return {
        _kind(name): _str_list(items, f"{where}.{name}")
        for name, items in _dict(value, where).items()
    }


def _kind(name: str) -> MetaKind:
    if name not in _KINDS:
        raise ChangesetError(f"Unknown category {name!r}; use one of {sorted(_KINDS)}.")
    return _KINDS[name]


def _only(data: dict[str, Any], allowed: set[str], where: str) -> None:
    if unknown := set(data) - allowed:
        raise ChangesetError(f"Unknown keys in {where}: {sorted(unknown)}.")


def _dict(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ChangesetError(f"{where} must be an object.")
    return dict(value)


def _str_list(value: Any, where: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ChangesetError(f"{where} must be a list of non-empty strings.")
    return value


def _str_map(value: Any, where: str) -> dict[str, str]:
    mapping = _dict(value, where)
    if not all(isinstance(v, str) and v.strip() for v in mapping.values()):
        raise ChangesetError(f"{where} values must be non-empty strings.")
    return mapping

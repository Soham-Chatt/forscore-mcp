"""Read and write primitives on an open library connection.

Writes here are low-level and do no safety checks of their own; callers go through
`library.Library`, which adds guards, backups, transactions and sync-file updates.
"""

from __future__ import annotations

import random
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from uuid import uuid4

from . import keys
from .db import core_data_now
from .errors import ChangesetError, NotFoundError
from .models import (
    MAX_DIFFICULTY,
    MAX_RATING,
    Item,
    ItemKind,
    MetaKind,
    MetaValue,
    Setlist,
    format_duration,
    parse_duration,
)
from .schema import (
    ITEM_TABLE,
    LIBRARY_TABLE,
    META_TABLE,
    SETLIST_ENTRY_TABLE,
    SETLIST_TABLE,
    Schema,
)
from .sorttitle import sort_title

_PATH_SEPARATOR = re.compile(r"\s*[›>]\s*")
_ORDER_STEP = 1024  # forScore spaces setlist entries (Z_FOK_SETLIST) 1024 apart
_SCALE_MAX = {"rating": MAX_RATING, "difficulty": MAX_DIFFICULTY}
# What a new bookmark takes over from its score, as observed in forScore (it did not take the
# difficulty).
_BOOKMARK_INHERITS = (MetaKind.COMPOSERS, MetaKind.GENRES, MetaKind.TAGS, MetaKind.LIBRARIES)
_MEDIA_TABLES = ("ZRECORDING", "ZTRACK")  # rows here belong to an item; not in every library


def _decode_key(code: object) -> str | None:
    if code in (None, "", 0):
        return None
    try:
        return keys.decode(int(str(code)))
    except ValueError:
        return f"unknown ({code})"


def _pages(start: int | None, end: int | None) -> str | None:
    if start is None:
        return None
    return str(start) if end in (None, start) else f"{start}-{end}"


class Store:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.schema = Schema.load(conn)

    # ---- reads -------------------------------------------------------------------------

    def item_pks(self) -> list[int]:
        """Scores in sort order, each followed by its bookmarks in page order."""
        s = self.schema
        rows = self.conn.execute(
            f"SELECT i.Z_PK FROM {ITEM_TABLE} i LEFT JOIN {ITEM_TABLE} p ON p.Z_PK = i.ZSCORE "
            "WHERE i.Z_ENT IN (?, ?) ORDER BY COALESCE(p.ZSORTTITLE, i.ZSORTTITLE) COLLATE NOCASE, "
            "COALESCE(p.Z_PK, i.Z_PK), i.ZSCORE IS NOT NULL, i.ZSTARTPAGE",
            (s.score_entity, s.bookmark_entity),
        )
        return [pk for (pk,) in rows]

    def items(self, pks: Iterable[int] | None = None) -> list[Item]:
        wanted = list(self.item_pks() if pks is None else pks)
        values = {kind: self._values_by_item(kind) for kind in MetaKind}
        rating, difficulty = self.schema.scales["rating"], self.schema.scales["difficulty"]
        rows = {
            row[0]: row
            for row in self.conn.execute(
                f"SELECT i.Z_PK, i.ZUUID, i.ZTITLE, i.Z_ENT, p.ZTITLE, i.ZSTARTPAGE, i.ZENDPAGE, "
                f"i.ZREFERENCE, i.ZKEY, r.{rating.value_column}, d.{difficulty.value_column}, "
                f"i.ZMINUTES, i.ZSECONDS, COALESCE(i.ZPATH, p.ZPATH) FROM {ITEM_TABLE} i "
                f"LEFT JOIN {ITEM_TABLE} p ON p.Z_PK = i.ZSCORE "
                f"LEFT JOIN {META_TABLE} r ON r.Z_PK = i.{rating.item_column} "
                f"LEFT JOIN {META_TABLE} d ON d.Z_PK = i.{difficulty.item_column} "
                "WHERE i.Z_ENT IN (?, ?)",
                (self.schema.score_entity, self.schema.bookmark_entity),
            )
        }
        result = []
        for pk in wanted:
            _, uuid, title, ent, parent, start, end, ref, key, rate, diff, mins, secs, path = rows[
                pk
            ]
            bookmark = ent == self.schema.bookmark_entity
            result.append(
                Item(
                    uuid=uuid,
                    title=title or "",
                    kind=ItemKind.BOOKMARK if bookmark else ItemKind.SCORE,
                    parent=parent if bookmark else None,
                    pages=_pages(start, end) if bookmark else None,
                    reference=ref or None,
                    key=_decode_key(key),
                    rating=rate or None,
                    difficulty=diff or None,
                    duration=format_duration(mins, secs),
                    path=path,
                    **{kind.value: values[kind].get(pk, []) for kind in MetaKind},
                )
            )
        return result

    def item(self, pk: int) -> Item:
        return self.items([pk])[0]

    def find(self, match: str) -> int:
        """Resolve a UUID, an exact title, or "Score › Bookmark" to an item's primary key."""
        s = self.schema
        base = (
            f"SELECT i.Z_PK, i.ZTITLE, p.ZTITLE FROM {ITEM_TABLE} i "
            f"LEFT JOIN {ITEM_TABLE} p ON p.Z_PK = i.ZSCORE WHERE i.Z_ENT IN (?, ?) AND "
        )
        ents = (s.score_entity, s.bookmark_entity)
        rows = self.conn.execute(base + "i.ZUUID = ?", (*ents, match)).fetchall()
        if not rows:
            parts = _PATH_SEPARATOR.split(match.strip(), maxsplit=1)
            if len(parts) == 2:
                rows = self.conn.execute(
                    base + "p.ZTITLE = ? COLLATE NOCASE AND i.ZTITLE = ? COLLATE NOCASE",
                    (*ents, *parts),
                ).fetchall()
            if not rows:
                rows = self.conn.execute(
                    base + "i.ZTITLE = ? COLLATE NOCASE", (*ents, match)
                ).fetchall()
        if not rows:
            raise NotFoundError(f"No score or bookmark with UUID or title {match!r}.")
        if len(rows) > 1:
            names = ", ".join(f"{p} › {t}" if p else t for _, t, p in rows)
            raise ChangesetError(
                f"{match!r} matches {len(rows)} items ({names}); "
                "use 'Score › Bookmark' or the UUID."
            )
        return rows[0][0]

    def values(self, kind: MetaKind) -> list[MetaValue]:
        k = self.schema.kinds[kind]
        sort = "m.ZLAST" if kind is MetaKind.COMPOSERS else "NULL"
        rows = self.conn.execute(
            f"SELECT m.{k.value_column}, COUNT(j.{k.join_item}), {sort} FROM {k.table} m "
            f"LEFT JOIN {k.join_table} j ON j.{k.join_meta} = m.Z_PK "
            f"WHERE m.Z_ENT = ? AND COALESCE(m.{k.value_column}, '') <> '' "
            f"GROUP BY m.Z_PK ORDER BY m.{k.value_column} COLLATE NOCASE",
            (k.entity,),
        )
        return [MetaValue(value, count, sort_name) for value, count, sort_name in rows]

    def setlists(self) -> list[Setlist]:
        result = []
        for pk, title, uuid in self.conn.execute(
            f"SELECT Z_PK, ZTITLE, ZUUID FROM {SETLIST_TABLE} ORDER BY ZTITLE COLLATE NOCASE"
        ).fetchall():
            entries = self.conn.execute(
                f"SELECT ZITEM FROM {SETLIST_ENTRY_TABLE} WHERE ZSETLIST = ? "
                "ORDER BY Z_FOK_SETLIST",
                (pk,),
            ).fetchall()
            members = self.items(item for (item,) in entries if item is not None)
            result.append(Setlist(title or "", uuid or "", [m.name for m in members]))
        return result

    def _values_by_item(self, kind: MetaKind) -> dict[int, list[str]]:
        k = self.schema.kinds[kind]
        result: dict[int, list[str]] = defaultdict(list)
        for item, value in self.conn.execute(
            f"SELECT j.{k.join_item}, m.{k.value_column} FROM {k.join_table} j "
            f"JOIN {k.table} m ON m.Z_PK = j.{k.join_meta} ORDER BY m.Z_PK"
        ):
            if value:
                result[item].append(value)
        return result

    def _meta_pk(self, kind: MetaKind, value: str) -> int | None:
        k = self.schema.kinds[kind]
        row = self.conn.execute(
            f"SELECT Z_PK FROM {k.table} WHERE Z_ENT = ? AND {k.value_column} = ?",
            (k.entity, value),
        ).fetchone()
        return row[0] if row else None

    def _items_with(self, kind: MetaKind, meta_pk: int) -> set[int]:
        k = self.schema.kinds[kind]
        rows = self.conn.execute(
            f"SELECT {k.join_item} FROM {k.join_table} WHERE {k.join_meta} = ?", (meta_pk,)
        )
        return {pk for (pk,) in rows}

    # ---- writes ------------------------------------------------------------------------

    def set_scalar(self, pk: int, name: str, value: object) -> None:
        if name == "title":
            if not isinstance(value, str) or not value.strip():
                raise ChangesetError("A title cannot be empty.")
            self._update_item(pk, ZTITLE=value, ZSORTTITLE=sort_title(value))
        elif name == "reference":
            self._update_item(pk, ZREFERENCE=value or None)
        elif name == "key":
            try:
                self._update_item(pk, ZKEY=keys.encode(str(value)) if value else None)
            except ValueError as exc:
                raise ChangesetError(str(exc)) from exc
        elif name in _SCALE_MAX:
            scale = self.schema.scales[name]
            meta = self._ensure_scale(name, int(str(value))) if value else None
            self._update_item(pk, **{scale.item_column: meta})
        elif name == "duration":
            try:
                minutes, seconds = parse_duration(str(value)) if value else (None, None)
            except ValueError as exc:
                raise ChangesetError(str(exc)) from exc
            self._update_item(pk, ZMINUTES=minutes, ZSECONDS=seconds)
        else:
            raise ChangesetError(f"Unknown field {name!r}.")

    def set_values(self, pk: int, kind: MetaKind, values: list[str]) -> None:
        k = self.schema.kinds[kind]
        for target in self._targets(pk, kind):
            self.conn.execute(f"DELETE FROM {k.join_table} WHERE {k.join_item} = ?", (target,))
        self.add_values(pk, kind, values)

    def add_values(self, pk: int, kind: MetaKind, values: list[str]) -> None:
        k = self.schema.kinds[kind]
        for value in values:
            meta_pk = self._ensure_meta(kind, value)
            for target in self._targets(pk, kind):
                self.conn.execute(
                    f"INSERT OR IGNORE INTO {k.join_table} ({k.join_item}, {k.join_meta}) "
                    "VALUES (?, ?)",
                    (target, meta_pk),
                )

    def remove_values(self, pk: int, kind: MetaKind, values: list[str]) -> None:
        k = self.schema.kinds[kind]
        for value in values:
            meta_pk = self._meta_pk(kind, value)
            for target in self._targets(pk, kind) if meta_pk is not None else ():
                self.conn.execute(
                    f"DELETE FROM {k.join_table} WHERE {k.join_item} = ? AND {k.join_meta} = ?",
                    (target, meta_pk),
                )

    def bookmark_pks(self, score_pk: int) -> list[int]:
        rows = self.conn.execute(
            f"SELECT Z_PK FROM {ITEM_TABLE} WHERE ZSCORE = ? AND Z_ENT = ?",
            (score_pk, self.schema.bookmark_entity),
        )
        return [pk for (pk,) in rows]

    def _targets(self, pk: int, kind: MetaKind) -> list[int]:
        """forScore keeps a score's bookmarks in the same libraries as the score."""
        return [pk, *self.bookmark_pks(pk)] if kind is MetaKind.LIBRARIES else [pk]

    def rename(self, kind: MetaKind, old: str, new: str) -> set[int] | None:
        """Rename a value everywhere; merges into ``new`` if it already exists.

        Returns the affected items, or None if ``old`` is gone but ``new`` exists (already done).
        """
        if kind is MetaKind.LIBRARIES:
            raise ChangesetError(
                "Rename libraries with the changeset's 'libraries' section "
                '({"libraries": {"rename": {"Old": "New"}}}).'
            )
        old_pk = self._meta_pk(kind, old)
        if old_pk is None:
            if self._meta_pk(kind, new) is not None:
                return None
            raise NotFoundError(f"No {kind.value[:-1]} called {old!r}.")
        items = self._items_with(kind, old_pk)
        existing = self._meta_pk(kind, new)
        if existing is None or existing == old_pk:
            k = self.schema.kinds[kind]
            extra = ", ZLAST = ?" if kind is MetaKind.COMPOSERS else ""
            params = (new, _last_name(new)) if extra else (new,)
            self.conn.execute(
                f"UPDATE {META_TABLE} SET {k.value_column} = ?{extra}, Z_OPT = Z_OPT + 1 "
                "WHERE Z_PK = ?",
                (*params, old_pk),
            )
        else:
            for pk in items:
                self.add_values(pk, kind, [new])
            self._delete_meta(kind, old_pk)
        return items

    def set_sort_name(self, composer: str, sort_name: str) -> bool:
        """Set a composer's sort name (ZLAST). Returns False if it already had that value."""
        meta_pk = self._meta_pk(MetaKind.COMPOSERS, composer)
        if meta_pk is None:
            raise NotFoundError(f"No composer called {composer!r}.")
        cursor = self.conn.execute(
            f"UPDATE {META_TABLE} SET ZLAST = ?, Z_OPT = Z_OPT + 1 "
            "WHERE Z_PK = ? AND COALESCE(ZLAST, '') <> ?",
            (sort_name, meta_pk, sort_name),
        )
        return cursor.rowcount > 0

    def prune(self, kind: MetaKind) -> list[str]:
        """Delete values no item uses any more; returns their names. Never prunes libraries."""
        if kind is MetaKind.LIBRARIES:
            return []
        k = self.schema.kinds[kind]
        orphans = self.conn.execute(
            f"SELECT Z_PK, {k.value_column} FROM {META_TABLE} WHERE Z_ENT = ? AND Z_PK NOT IN "
            f"(SELECT {k.join_meta} FROM {k.join_table}) AND COALESCE({k.value_column}, '') <> ''",
            (k.entity,),
        ).fetchall()
        for meta_pk, _ in orphans:
            self._delete_meta(kind, meta_pk)
        return [value for _, value in orphans]

    # ---- libraries and setlists --------------------------------------------------------
    # Each also has a sync file (<title>.lib / <title>.set); see `library_record` and
    # `setlist_record`, which give their contents. Titles name those files, so they are unique.

    def library_record(self, title: str) -> dict[str, object]:
        pk = self._library_pk(title)
        if pk is None:
            raise NotFoundError(f"No library called {title!r}.")
        (index,) = self.conn.execute(
            f"SELECT ZINDEX FROM {LIBRARY_TABLE} WHERE Z_PK = ?", (pk,)
        ).fetchone()
        return {"title": title, "index": index or 0}

    def create_library(self, title: str) -> bool:
        """Create an empty library. Returns False if it already exists."""
        title = _collection_title(title, "library")
        if self._library_pk(title) is not None:
            return False
        self._require_free(LIBRARY_TABLE, self.schema.library_entity, title, "library")
        (index,) = self.conn.execute(
            f"SELECT MAX(COALESCE(MAX(ZINDEX), -1), COUNT(*) - 1) + 1 FROM {LIBRARY_TABLE} "
            "WHERE Z_ENT = ?",
            (self.schema.library_entity,),
        ).fetchone()
        pk = self._next_pk("Library", LIBRARY_TABLE)
        self.conn.execute(
            f"INSERT INTO {LIBRARY_TABLE} (Z_PK, Z_ENT, Z_OPT, ZINDEX, ZTITLE) "
            "VALUES (?, ?, 1, ?, ?)",
            (pk, self.schema.library_entity, index, title),
        )
        return True

    def rename_library(self, old: str, new: str) -> set[int] | None:
        """Rename a library; returns its members, or None if already renamed."""
        new = _collection_title(new, "library")
        pk = self._library_pk(old)
        if pk is None:
            if self._library_pk(new) is not None:
                return None
            raise NotFoundError(f"No library called {old!r}.")
        if old != new:
            self._require_free(LIBRARY_TABLE, self.schema.library_entity, new, "library", pk)
        self.conn.execute(
            f"UPDATE {LIBRARY_TABLE} SET ZTITLE = ?, Z_OPT = COALESCE(Z_OPT, 0) + 1 WHERE Z_PK = ?",
            (new, pk),
        )
        return self._items_with(MetaKind.LIBRARIES, pk)

    def delete_library(self, title: str) -> set[int]:
        """Delete a library (not its scores); returns the items that were in it."""
        pk = self._library_pk(title)
        if pk is None:
            raise NotFoundError(f"No library called {title!r}.")
        k = self.schema.kinds[MetaKind.LIBRARIES]
        members = self._items_with(MetaKind.LIBRARIES, pk)
        self.conn.execute(f"DELETE FROM {k.join_table} WHERE {k.join_meta} = ?", (pk,))
        self.conn.execute(f"DELETE FROM {LIBRARY_TABLE} WHERE Z_PK = ?", (pk,))
        return members

    def setlist_record(self, title: str) -> dict[str, object]:
        pk = self._setlist_pk(title)
        if pk is None:
            raise NotFoundError(f"No setlist called {title!r}.")
        (menu_index,) = self.conn.execute(
            f"SELECT ZMENUINDEX FROM {SETLIST_TABLE} WHERE Z_PK = ?", (pk,)
        ).fetchone()
        entries = self.conn.execute(
            f"SELECT e.ZUUID, i.ZTITLE, i.ZPATH, i.Z_ENT, i.ZSTARTPAGE, i.ZENDPAGE "
            f"FROM {SETLIST_ENTRY_TABLE} e JOIN {ITEM_TABLE} i ON i.Z_PK = e.ZITEM "
            "WHERE e.ZSETLIST = ? ORDER BY e.Z_FOK_SETLIST",
            (pk,),
        ).fetchall()
        items = []
        for entry, item_title, path, ent, start, end in entries:
            item: dict[str, object] = {"FilePath": path, "Title": item_title, "Identifier": entry}
            if ent == self.schema.bookmark_entity:  # page numbers as text, as forScore writes
                item |= {"First Page": str(start), "Last Page": str(end), "Bookmark": "YES"}
            items.append(item)
        return {"title": title, "menuIndex": menu_index or 0, "items": items}

    def create_setlist(self, title: str, item_pks: list[int]) -> bool:
        """Create a setlist with these items, in order. Returns False if it already exists."""
        title = _collection_title(title, "setlist")
        if self._setlist_pk(title) is not None:
            return False
        self._require_free(SETLIST_TABLE, self.schema.setlist_entity, title, "setlist")
        (index,) = self.conn.execute(
            f"SELECT MAX(COALESCE(MAX(ZMENUINDEX), -1), COUNT(*) - 1) + 1 FROM {SETLIST_TABLE}"
        ).fetchone()
        pk = self._next_pk("Setlist", SETLIST_TABLE)
        self.conn.execute(
            f"INSERT INTO {SETLIST_TABLE} (Z_PK, Z_ENT, Z_OPT, ZINDEX, ZMENUINDEX, ZTITLE, ZUUID) "
            "VALUES (?, ?, 1, ?, ?, ?, ?)",
            (pk, self.schema.setlist_entity, index, index, title, _new_uuid()),
        )
        self._insert_entries(pk, item_pks)
        return True

    def rename_setlist(self, old: str, new: str) -> bool:
        """Rename a setlist. Returns False if it was already renamed."""
        new = _collection_title(new, "setlist")
        pk = self._setlist_pk(old)
        if pk is None:
            if self._setlist_pk(new) is not None:
                return False
            raise NotFoundError(f"No setlist called {old!r}.")
        if old != new:
            self._require_free(SETLIST_TABLE, self.schema.setlist_entity, new, "setlist", pk)
        self.conn.execute(
            f"UPDATE {SETLIST_TABLE} SET ZTITLE = ?, Z_OPT = COALESCE(Z_OPT, 0) + 1 WHERE Z_PK = ?",
            (new, pk),
        )
        return True

    def set_setlist_items(self, title: str, item_pks: list[int]) -> bool:
        """Replace a setlist's entries. Returns False if it already had exactly these."""
        pk = self._setlist_pk(title)
        if pk is None:
            raise NotFoundError(f"No setlist called {title!r}.")
        current = [
            item
            for (item,) in self.conn.execute(
                f"SELECT ZITEM FROM {SETLIST_ENTRY_TABLE} WHERE ZSETLIST = ? "
                "ORDER BY Z_FOK_SETLIST",
                (pk,),
            )
        ]
        if current == item_pks:
            return False
        self.conn.execute(f"DELETE FROM {SETLIST_ENTRY_TABLE} WHERE ZSETLIST = ?", (pk,))
        self._insert_entries(pk, item_pks)
        self.conn.execute(
            f"UPDATE {SETLIST_TABLE} SET Z_OPT = COALESCE(Z_OPT, 0) + 1 WHERE Z_PK = ?", (pk,)
        )
        return True

    def delete_setlist(self, title: str) -> None:
        pk = self._setlist_pk(title)
        if pk is None:
            raise NotFoundError(f"No setlist called {title!r}.")
        self.conn.execute(f"DELETE FROM {SETLIST_ENTRY_TABLE} WHERE ZSETLIST = ?", (pk,))
        self.conn.execute(f"DELETE FROM {SETLIST_TABLE} WHERE Z_PK = ?", (pk,))

    def _insert_entries(self, setlist_pk: int, item_pks: list[int]) -> None:
        s = self.schema
        for position, item_pk in enumerate(item_pks, start=1):
            (ent,) = self.conn.execute(
                f"SELECT Z_ENT FROM {ITEM_TABLE} WHERE Z_PK = ?", (item_pk,)
            ).fetchone()
            self.conn.execute(
                f"INSERT INTO {SETLIST_ENTRY_TABLE} (Z_PK, Z_ENT, Z_OPT, ZSHUFFLE, ZITEM, "
                f"{s.entry_item_entity_column}, ZSETLIST, Z_FOK_SETLIST, ZUUID) "
                "VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?)",
                (
                    self._next_pk("Cylon", SETLIST_ENTRY_TABLE), s.entry_entity,
                    random.randrange(1 << 16), item_pk, ent, setlist_pk,
                    position * _ORDER_STEP, _new_uuid(),
                ),
            )  # fmt: skip

    # ---- bookmarks ---------------------------------------------------------------------
    # A bookmark also has an entry in its score's sync file; see syncfiles.add_bookmark.

    def create_bookmark(self, score_pk: int, title: str, start: int, end: int) -> int | None:
        """Add a bookmark for pages ``start``-``end`` of a score, as forScore does.

        Like forScore, it starts with the score's composers, genres, tags and libraries.
        Returns its primary key, or None if the score already has it (same title and pages).
        """
        s = self.schema
        title = title.strip()
        if not title:
            raise ChangesetError("A bookmark title cannot be empty.")
        if not 1 <= start <= end:
            raise ChangesetError(f"Bad pages {start}-{end} for bookmark {title!r}.")
        row = self.conn.execute(
            f"SELECT Z_ENT, ZPATH, ZTITLE FROM {ITEM_TABLE} WHERE Z_PK = ?", (score_pk,)
        ).fetchone()
        if row is None or row[0] != s.score_entity:
            raise ChangesetError("Bookmarks can only be added to scores.")
        _, path, score_title = row
        existing = self.conn.execute(
            f"SELECT ZSTARTPAGE, ZENDPAGE FROM {ITEM_TABLE} WHERE ZSCORE = ? AND Z_ENT = ? "
            "AND ZTITLE = ? COLLATE NOCASE",
            (score_pk, s.bookmark_entity, title),
        ).fetchone()
        if existing is not None:
            if tuple(existing) == (start, end):
                return None
            raise ChangesetError(
                f"{score_title!r} already has a bookmark called {title!r} "
                f"(pages {_pages(*existing)}); delete it first to change its pages."
            )
        pk = self._next_pk("Item", ITEM_TABLE)
        self.conn.execute(
            f"INSERT INTO {ITEM_TABLE} (Z_PK, Z_ENT, Z_OPT, ZPLACEHOLDER, ZSTARTPAGE, ZENDPAGE, "
            "ZSCORE, ZPATH, ZTITLE, ZSORTTITLE, ZUUID) VALUES (?, ?, 1, 0, ?, ?, ?, ?, ?, ?, ?)",
            (pk, s.bookmark_entity, start, end, score_pk, path, title, sort_title(title),
             _new_uuid()),
        )  # fmt: skip
        for kind in _BOOKMARK_INHERITS:
            k = s.kinds[kind]
            self.conn.execute(
                f"INSERT OR IGNORE INTO {k.join_table} ({k.join_item}, {k.join_meta}) "
                f"SELECT ?, {k.join_meta} FROM {k.join_table} WHERE {k.join_item} = ?",
                (pk, score_pk),
            )
        self.touch([score_pk])
        return pk

    def delete_bookmark(self, pk: int) -> list[str]:
        """Delete a bookmark (not its pages); returns the setlists it was removed from."""
        s = self.schema
        row = self.conn.execute(
            f"SELECT Z_ENT, ZSCORE FROM {ITEM_TABLE} WHERE Z_PK = ?", (pk,)
        ).fetchone()
        if row is None or row[0] != s.bookmark_entity:
            raise ChangesetError("Only bookmarks can be deleted; delete scores in forScore.")
        for table in _MEDIA_TABLES:
            if (
                self._has_table(table)
                and self.conn.execute(f"SELECT 1 FROM {table} WHERE ZITEM = ?", (pk,)).fetchone()
            ):
                raise ChangesetError(
                    "This bookmark has recordings or audio tracks; delete it in forScore."
                )
        setlists = [
            title
            for (title,) in self.conn.execute(
                f"SELECT DISTINCT s.ZTITLE FROM {SETLIST_ENTRY_TABLE} e "
                f"JOIN {SETLIST_TABLE} s ON s.Z_PK = e.ZSETLIST WHERE e.ZITEM = ?",
                (pk,),
            )
        ]
        self.conn.execute(
            f"UPDATE {SETLIST_TABLE} SET Z_OPT = COALESCE(Z_OPT, 0) + 1 WHERE Z_PK IN "
            f"(SELECT ZSETLIST FROM {SETLIST_ENTRY_TABLE} WHERE ZITEM = ?)",
            (pk,),
        )
        self.conn.execute(f"DELETE FROM {SETLIST_ENTRY_TABLE} WHERE ZITEM = ?", (pk,))
        for k in s.kinds.values():
            self.conn.execute(f"DELETE FROM {k.join_table} WHERE {k.join_item} = ?", (pk,))
        self.conn.execute(f"DELETE FROM {ITEM_TABLE} WHERE Z_PK = ?", (pk,))
        self.touch([row[1]])
        return setlists

    def _has_table(self, table: str) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
            ).fetchone()
            is not None
        )

    def _library_pk(self, title: str) -> int | None:
        row = self.conn.execute(
            f"SELECT Z_PK FROM {LIBRARY_TABLE} WHERE Z_ENT = ? AND ZTITLE = ?",
            (self.schema.library_entity, title),
        ).fetchone()
        return row[0] if row else None

    def _setlist_pk(self, title: str) -> int | None:
        row = self.conn.execute(
            f"SELECT Z_PK FROM {SETLIST_TABLE} WHERE ZTITLE = ?", (title,)
        ).fetchone()
        return row[0] if row else None

    def _require_free(
        self, table: str, entity: int, title: str, what: str, own_pk: int | None = None
    ) -> None:
        """Titles name sync files, so they must be unique, ignoring case (as macOS does)."""
        row = self.conn.execute(
            f"SELECT ZTITLE FROM {table} WHERE Z_ENT = ? AND ZTITLE = ? COLLATE NOCASE "
            "AND Z_PK IS NOT ?",
            (entity, title, own_pk),
        ).fetchone()
        if row:
            raise ChangesetError(f"There is already a {what} called {row[0]!r}.")

    def _next_pk(self, entity_name: str, table: str) -> int:
        """Next primary key for an entity; never below the highest one in use."""
        (z_max,) = self.conn.execute(
            "SELECT Z_MAX FROM Z_PRIMARYKEY WHERE Z_NAME = ?", (entity_name,)
        ).fetchone()
        (used,) = self.conn.execute(f"SELECT COALESCE(MAX(Z_PK), 0) FROM {table}").fetchone()
        pk = max(z_max or 0, used) + 1
        self.conn.execute("UPDATE Z_PRIMARYKEY SET Z_MAX = ? WHERE Z_NAME = ?", (pk, entity_name))
        return pk

    def touch(self, pks: Iterable[int]) -> None:
        """Bump Core Data's version and modification date on changed items."""
        now = core_data_now()
        for pk in pks:
            self.conn.execute(
                f"UPDATE {ITEM_TABLE} SET Z_OPT = COALESCE(Z_OPT, 0) + 1, ZMODIFIED = ? "
                "WHERE Z_PK = ?",
                (now, pk),
            )

    def _update_item(self, pk: int, **columns: object) -> None:
        assignments = ", ".join(f"{name} = ?" for name in columns)
        self.conn.execute(
            f"UPDATE {ITEM_TABLE} SET {assignments} WHERE Z_PK = ?", (*columns.values(), pk)
        )

    def _next_meta_pk(self) -> int:
        (pk,) = self.conn.execute(
            "SELECT Z_MAX + 1 FROM Z_PRIMARYKEY WHERE Z_ENT = ?", (self.schema.meta_entity,)
        ).fetchone()
        self.conn.execute(
            "UPDATE Z_PRIMARYKEY SET Z_MAX = ? WHERE Z_ENT = ?", (pk, self.schema.meta_entity)
        )
        return pk

    def _insert_meta(self, columns: dict[str, object]) -> None:
        self.conn.execute(
            f"INSERT INTO {META_TABLE} ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' * len(columns))})",
            tuple(columns.values()),
        )

    def _ensure_meta(self, kind: MetaKind, value: str) -> int:
        value = value.strip()
        if not value:
            raise ChangesetError(f"Empty {kind.value[:-1]} value.")
        existing = self._meta_pk(kind, value)
        if existing is not None:
            return existing
        if kind is MetaKind.LIBRARIES:
            raise ChangesetError(
                f"No library called {value!r}; create it first with the changeset's "
                '\'libraries\' section ({"libraries": {"create": ["..."]}}).'
            )
        k = self.schema.kinds[kind]
        pk = self._next_meta_pk()
        columns: dict[str, object] = {"Z_PK": pk, "Z_ENT": k.entity, "Z_OPT": 1}
        columns[k.value_column] = value
        if kind is MetaKind.COMPOSERS:
            columns["ZLAST"] = _last_name(value)
        self._insert_meta(columns)
        return pk

    def _ensure_scale(self, name: str, value: int) -> int:
        if not 1 <= value <= _SCALE_MAX[name]:
            raise ChangesetError(f"{name} must be between 0 and {_SCALE_MAX[name]}.")
        scale = self.schema.scales[name]
        row = self.conn.execute(
            f"SELECT Z_PK FROM {META_TABLE} WHERE Z_ENT = ? AND {scale.value_column} = ?",
            (scale.entity, value),
        ).fetchone()
        if row:
            return row[0]
        pk = self._next_meta_pk()
        self._insert_meta(
            {"Z_PK": pk, "Z_ENT": scale.entity, "Z_OPT": 1, scale.value_column: value}
        )
        return pk

    def _delete_meta(self, kind: MetaKind, meta_pk: int) -> None:
        k = self.schema.kinds[kind]
        self.conn.execute(f"DELETE FROM {k.join_table} WHERE {k.join_meta} = ?", (meta_pk,))
        self.conn.execute(f"DELETE FROM {META_TABLE} WHERE Z_PK = ?", (meta_pk,))


def _last_name(name: str) -> str:
    return name.split()[-1]


def _new_uuid() -> str:
    return str(uuid4()).upper()


def _collection_title(title: str, what: str) -> str:
    """A library or setlist title; it becomes a sync file name, so no path characters."""
    title = title.strip()
    if not title or title.startswith(".") or any(c in title for c in "/:\\"):
        raise ChangesetError(
            f"{title!r} cannot be a {what} name: it must be non-empty, not start with '.', and "
            "not contain '/', ':' or '\\'."
        )
    return title

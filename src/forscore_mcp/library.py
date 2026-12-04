"""High-level API used by the CLI and MCP server. All safety policy lives here."""

from __future__ import annotations

import sqlite3
import subprocess
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from . import changeset as cs
from . import csvimport, paths, safety, syncfiles
from .audit import AuditReport
from .audit import run as run_audit
from .db import connect, require_integrity, snapshot, transaction
from .errors import ChangesetError, NotFoundError
from .models import FIELDS, Item, ItemKind, MetaKind, MetaValue, Setlist
from .repository import Store


@dataclass(frozen=True)
class Filters:
    """Item filters; all given criteria must match. Value filters are exact, case-insensitive."""

    query: str | None = None  # substring of title, parent, reference, composers, genres, tags
    kind: ItemKind | None = None
    composer: str | None = None
    genre: str | None = None
    tag: str | None = None
    label: str | None = None
    library: str | None = None
    missing: str | None = None  # a field name: only items where it is empty

    def matches(self, item: Item) -> bool:
        if self.kind and item.kind is not self.kind:
            return False
        if self.query and self.query.casefold() not in _haystack(item):
            return False
        for wanted, values in (
            (self.composer, item.composers), (self.genre, item.genres), (self.tag, item.tags),
            (self.label, item.labels), (self.library, item.libraries),
        ):  # fmt: skip
            if wanted and wanted.casefold() not in {v.casefold() for v in values}:
                return False
        return not self.missing or item.get(self.missing) in (None, [], "")


@dataclass(frozen=True)
class Page:
    total: int
    offset: int
    items: list[Item]


WriteMethod = Literal["csv", "direct"]


class Library:
    def __init__(self, path: Path | None = None, backup_dir: Path | None = None) -> None:
        self.path = path or paths.library_path()
        self.backup_dir = backup_dir or paths.backup_dir()
        self.sync_dir = syncfiles.sync_dir(self.path)
        self.documents = paths.documents_dir(self.path)
        self.imports_dir = paths.imports_dir()

    @contextmanager
    def _store(self, *, write: bool = False) -> Generator[Store]:
        with closing(connect(self.path, write=write)) as conn:
            yield Store(conn)

    # ---- reads -------------------------------------------------------------------------

    def items(self, filters: Filters | None = None) -> list[Item]:
        filters = filters or Filters()
        if filters.missing and filters.missing not in FIELDS:
            raise ValueError(f"Unknown field {filters.missing!r}; use one of {list(FIELDS)}.")
        with self._store() as store:
            return [item for item in store.items() if filters.matches(item)]

    def page(self, filters: Filters | None = None, *, offset: int = 0, limit: int = 50) -> Page:
        items = self.items(filters)
        return Page(len(items), offset, items[offset : offset + max(limit, 0)])

    def item(self, match: str) -> Item:
        with self._store() as store:
            return store.item(store.find(match))

    def values(self, kind: MetaKind, *, include_unused: bool = False) -> list[MetaValue]:
        """Values in use (forScore hides unused ones too); libraries are always listed."""
        with self._store() as store:
            values = store.values(kind)
        if include_unused or kind is MetaKind.LIBRARIES:
            return values
        return [v for v in values if v.count]

    def setlists(self) -> list[Setlist]:
        with self._store() as store:
            return store.setlists()

    def audit(self) -> AuditReport:
        with self._store() as store:
            items, composers = store.items(), store.values(MetaKind.COMPOSERS)
        return run_audit(items, composers, self.documents)

    def sync_drift(self) -> list[syncfiles.Drift]:
        """Differences between the library and the sync files other devices receive."""
        return syncfiles.drift(self.sync_dir, self.items())

    # ---- writes ------------------------------------------------------------------------

    def preview(self, data: object) -> cs.Report:
        """Run a changeset on an in-memory copy. Safe while forScore is open."""
        changeset = cs.parse(data)
        with closing(connect(self.path)) as conn, closing(snapshot(conn)) as copy:
            return cs.run(Store(copy), changeset, dry_run=True, page_count=self._page_count)

    def apply(
        self, data: object, *, method: WriteMethod = "csv", deliver: bool = True
    ) -> cs.Report:
        """Write a changeset.

        ``csv`` (default, supported by forScore): writes an import CSV and hands it to forScore;
        the user reviews forScore's preview and taps Save; then call ``verify_import``.
        ``direct``: writes the database and sync files; only when direct writes are on.
        """
        if method == "direct":
            safety.require_direct_writes()
            report = self._apply_direct(data)
            report.extra = {"method": "direct", "warning": safety.DIRECT_WRITE_WARNING}
            return report
        if cs.parse(data).needs_direct:
            raise ChangesetError(
                "Changing libraries, setlists or bookmarks needs method 'direct': forScore's "
                "CSV import cannot do it. Direct writes must be on and forScore quit."
            )
        report = self.preview(data)
        report.pruned = {}  # the CSV import cannot delete values; forScore hides unused ones
        skipped: dict[str, list[str]] = {}
        before, expected = [], []
        with_bookmarks = {i.path for i in self.items() if i.kind is ItemKind.BOOKMARK}
        for old, change in zip(report.previous, report.updated, strict=True):
            new, reasons = csvimport.importable(
                old, change, has_bookmarks=change.path in with_bookmarks
            )
            if reasons:
                skipped[change.name] = reasons
            if new and any(old.get(name) != new.get(name) for name in csvimport.CSV_FIELDS):
                before.append(old)
                expected.append(new)
        if report.sort_names:
            skipped["composer sort names"] = [f"{c} → {s}" for c, s in report.sort_names.items()]
        extra: dict[str, Any] = {"method": "csv", "skipped": skipped}
        if not expected:
            extra["next_step"] = "Nothing to import."
            report.extra = extra
            return report
        pending = csvimport.create(self.imports_dir, before, expected)
        delivered = deliver and csvimport.deliver(pending.csv_path)
        extra |= {
            "status": "awaiting import in forScore",
            "import_id": pending.id,
            "csv_file": str(pending.csv_path),
            "items_in_csv": len(expected),
            "next_step": _import_instructions(pending, delivered),
        }
        report.extra = extra
        return report

    def verify_import(self, import_id: str) -> dict[str, Any]:
        """Check whether forScore applied an import, field by field."""
        pending = csvimport.PendingImport.load(self.imports_dir, import_id)
        current = {item.uuid: item for item in self.items()}
        mismatches = csvimport.differences(pending.expected, current)
        if not mismatches:
            status = "imported"
        elif not csvimport.differences(pending.before, current):
            status = "not imported yet"
        else:
            status = "partly applied; check the mismatches"
        return {
            "import_id": import_id,
            "status": status,
            "items": len(pending.expected),
            "mismatches": [m.to_dict() for m in mismatches],
        }

    def undo_import(self, import_id: str, *, deliver: bool = True) -> dict[str, Any]:
        """Write a CSV that puts the items of an earlier import back to how they were."""
        pending = csvimport.PendingImport.load(self.imports_dir, import_id)
        current = {item.uuid: item for item in self.items()}
        now = [current[b.uuid] for b in pending.before if b.uuid in current]
        restore = [b for b in pending.before if b.uuid in current]
        undo = csvimport.create(self.imports_dir, now, restore)
        delivered = deliver and csvimport.deliver(undo.csv_path)
        return {
            "import_id": undo.id,
            "undoes": import_id,
            "csv_file": str(undo.csv_path),
            "items_in_csv": len(restore),
            "next_step": _import_instructions(undo, delivered),
        }

    def _apply_direct(self, data: object) -> cs.Report:
        """Back up, then apply a changeset to the database and the sync files.

        The database changes run in one transaction; if writing any sync file fails, the
        transaction rolls back and the sync files are restored from the backup.
        """
        changeset = cs.parse(data)
        self.preview(data)  # fail on a copy (bad match, bad key...) before backing up/writing
        with self._writable() as conn:
            backup = safety.create_backup(conn, self.backup_dir, self.sync_dir)
            try:
                with transaction(conn):
                    store = Store(conn)
                    report = cs.run(store, changeset, dry_run=False, page_count=self._page_count)
                    require_integrity(conn)
                    for bookmark in report.removed_bookmarks:
                        syncfiles.remove_bookmark(self.sync_dir, bookmark)
                    for bookmark in report.added_bookmarks:
                        syncfiles.add_bookmark(self.sync_dir, bookmark)
                    report.sync_files_updated = (
                        sum(syncfiles.update(self.sync_dir, item) for item in report.updated)
                        + len(report.removed_bookmarks)
                        + self._write_collection_files(store, report.file_changes)
                    )
            except BaseException:
                safety.restore_sync_files(backup, self.sync_dir)
                raise
        report.backup = backup.id
        return report

    def _write_collection_files(self, store: Store, changes: list[cs.FileChange]) -> int:
        """Write the .lib/.set files for changed libraries and setlists, in order.

        forScore notices added, replaced and removed files on its next launch and syncs them.
        A change to a setlist that a later change renames or deletes is skipped; that later
        change writes or removes the file.
        """
        written = 0
        for suffix, old, new in changes:
            if new is None:
                syncfiles.remove_collection(self.sync_dir, suffix, old or "")
                written += 1
                continue
            try:
                record = (
                    store.library_record(new)
                    if suffix == syncfiles.LIBRARY_SUFFIX
                    else store.setlist_record(new)
                )
            except NotFoundError:
                continue
            syncfiles.write_collection(self.sync_dir, suffix, record, old_title=old)
            written += 1
        return written

    def _page_count(self, pdf: str) -> int | None:
        """A PDF's page count from Spotlight (macOS), or None if unknown."""
        try:
            out = subprocess.run(
                ["mdls", "-raw", "-name", "kMDItemNumberOfPages", str(self.documents / pdf)],
                capture_output=True, text=True, timeout=10, check=False,
            ).stdout.strip()  # fmt: skip
        except (OSError, subprocess.SubprocessError):
            return None
        return int(out) if out.isdigit() else None

    def backup(self) -> safety.Backup:
        with closing(connect(self.path)) as conn:
            return safety.create_backup(conn, self.backup_dir, self.sync_dir)

    def backups(self) -> list[safety.Backup]:
        return safety.list_backups(self.backup_dir)

    def restore(self, backup_id: str) -> safety.Backup:
        """Replace the library with a backup, backing up the current state first.

        Direct writes only.
        """
        safety.require_direct_writes()
        source = safety.find_backup(self.backup_dir, backup_id)
        with self._writable() as conn:
            current = safety.create_backup(conn, self.backup_dir, self.sync_dir)
            safety.restore_backup(source, conn, self.sync_dir)
            require_integrity(conn)
        return current

    @contextmanager
    def _writable(self) -> Generator[sqlite3.Connection]:
        safety.require_quit()
        with closing(connect(self.path, write=True)) as conn:
            Store(conn)  # schema check
            require_integrity(conn)
            yield conn


def _haystack(item: Item) -> str:
    parts = [item.name, item.reference or "", *item.composers, *item.genres, *item.tags]
    return " ".join(parts).casefold()


def _import_instructions(pending: csvimport.PendingImport, delivered: bool) -> str:
    where = (
        "It has been sent to forScore."
        if delivered
        else f"Open {pending.csv_path} with forScore (e.g. `open -a forScore <file>`) first."
    )
    return (
        f"{where} In forScore, open Backups › Metadata (CSV) › Import, tap "
        f"'{pending.csv_path.name}', check forScore's preview of the changes and tap Save. "
        f"Then verify with verify_import('{pending.id}'). To revert later: undo_import."
    )

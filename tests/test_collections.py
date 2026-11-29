"""Creating, renaming, filling and deleting libraries and setlists (direct writes)."""

import sqlite3
from pathlib import Path

import pytest

from forscore_mcp import safety, syncfiles
from forscore_mcp.errors import ChangesetError, NotFoundError
from forscore_mcp.library import Library
from forscore_mcp.models import MetaKind


def sync_file(library: Library, name: str) -> dict:
    return syncfiles.read(library.sync_dir / name)


def libraries(library: Library) -> set[str]:
    return {v.value for v in library.values(MetaKind.LIBRARIES)}


def entries(library: Library, title: str) -> list[tuple]:
    with sqlite3.connect(library.path) as conn:
        return conn.execute(
            "SELECT e.Z_ENT, e.Z4_ITEM, i.ZTITLE, e.Z_FOK_SETLIST, e.ZUUID FROM ZCYLON e "
            "JOIN ZSETLIST s ON s.Z_PK = e.ZSETLIST JOIN ZITEM i ON i.Z_PK = e.ZITEM "
            "WHERE s.ZTITLE = ? ORDER BY e.Z_FOK_SETLIST",
            (title,),
        ).fetchall()


# ---- libraries -----------------------------------------------------------------------------


def test_create_library_and_add_items(library: Library) -> None:
    report = library.apply(
        {
            "libraries": {"create": ["Technique"]},
            "items": [{"match": "Fur Elise", "add": {"libraries": ["Technique"]}}],
        }
    )
    assert report.libraries == {"created": ["Technique"]}
    assert "Technique" in libraries(library)
    assert library.item("Fur Elise").libraries == ["Technique"]
    assert sync_file(library, "Technique.lib") == {
        "title": "Technique",
        "index": 2,  # after the existing libraries
        "kRecoverableDestination": 4,
        "kRecoverablePaddedKeys": ["index", "title"],
    }
    assert sync_file(library, "Fur Elise.pdf.itm")["libraries"] == "Technique"
    with sqlite3.connect(library.path) as conn:  # primary-key counter advanced
        (z_max,) = conn.execute(
            "SELECT Z_MAX FROM Z_PRIMARYKEY WHERE Z_NAME = 'Library'"
        ).fetchone()
        assert z_max == 3
    assert library.preview({"libraries": {"create": ["Technique"]}}).empty  # idempotent


def test_rename_library_updates_members_and_files(library: Library) -> None:
    syncfiles.write_collection(
        library.sync_dir, ".lib", {"title": "Lesson Materials", "index": 0, "extra": "kept"}
    )
    report = library.apply({"libraries": {"rename": {"Lesson Materials": "Repertoire"}}})
    assert report.libraries == {"renamed": {"Lesson Materials": "Repertoire"}}
    assert library.item("Kinderszenen").libraries == ["Repertoire"]
    assert "Kinderszenen" in report.changes
    assert sync_file(library, "Kinderszenen.pdf.itm")["libraries"] == "Repertoire"
    assert not (library.sync_dir / "Lesson Materials.lib").exists()
    renamed = sync_file(library, "Repertoire.lib")
    assert (renamed["title"], renamed["extra"]) == ("Repertoire", "kept")
    # running it again is a no-op
    assert library.preview({"libraries": {"rename": {"Lesson Materials": "Repertoire"}}}).empty


def test_delete_library_keeps_scores(library: Library) -> None:
    syncfiles.write_collection(library.sync_dir, ".lib", {"title": "Lesson Materials", "index": 0})
    report = library.apply({"libraries": {"delete": ["Lesson Materials"]}})
    assert report.libraries == {"deleted": ["Lesson Materials"]}
    assert libraries(library) == {"Personal"}
    assert library.item("Kinderszenen").libraries == []
    assert "libraries" not in sync_file(library, "Kinderszenen.pdf.itm")
    assert not (library.sync_dir / "Lesson Materials.lib").exists()
    with pytest.raises(NotFoundError):
        library.preview({"libraries": {"delete": ["Lesson Materials"]}})


@pytest.mark.parametrize("name", ["personal", "a/b", "x:y", ".hidden", " "])
def test_library_names_must_be_unique_and_file_safe(library: Library, name: str) -> None:
    with pytest.raises(ChangesetError):
        library.preview({"libraries": {"create": [name]}})


# ---- setlists ------------------------------------------------------------------------------


def test_setlist_lifecycle(library: Library) -> None:
    report = library.apply({"setlists": {"create": {"Lessons": ["Wet Hands", "UUID-ELISE"]}}})
    assert report.setlists == {"created": {"Lessons": ["Wet Hands", "UUID-ELISE"]}}
    rows = entries(library, "Lessons")
    assert [(ent, item_ent, title, order) for ent, item_ent, title, order, _ in rows] == [
        (2, 6, "Wet Hands", 1024),
        (2, 6, "Fur Elise", 2048),
    ]
    file = sync_file(library, "Lessons.set")
    assert file["title"] == "Lessons"
    assert file["items"] == [  # Identifier is the entry's UUID, not the score's
        {"FilePath": "Wet Hands.pdf", "Title": "Wet Hands", "Identifier": rows[0][4]},
        {"FilePath": "Fur Elise.pdf", "Title": "Fur Elise", "Identifier": rows[1][4]},
    ]
    assert {s.title: s.items for s in library.setlists()}["Lessons"] == ["Wet Hands", "Fur Elise"]

    library.apply({"setlists": {"set": {"Lessons": ["Fur Elise"]}}})
    assert [r[2] for r in entries(library, "Lessons")] == ["Fur Elise"]
    assert [i["Title"] for i in sync_file(library, "Lessons.set")["items"]] == ["Fur Elise"]

    report = library.apply({"setlists": {"rename": {"Lessons": "Student A"}}})
    assert report.setlists == {"renamed": {"Lessons": "Student A"}}
    assert not (library.sync_dir / "Lessons.set").exists()
    assert sync_file(library, "Student A.set")["title"] == "Student A"

    library.apply({"setlists": {"delete": ["Student A"]}})
    assert "Student A" not in {s.title for s in library.setlists()}
    assert not (library.sync_dir / "Student A.set").exists()
    assert entries(library, "Student A") == []


def test_setlists_take_scores_only(library: Library) -> None:
    with pytest.raises(ChangesetError, match="bookmarks"):
        library.preview({"setlists": {"create": {"X": ["Kinderszenen › Träumerei"]}}})


def test_csv_method_refuses_collection_changes(safe_library: Library) -> None:
    with pytest.raises(ChangesetError, match="needs method 'direct'"):
        safe_library.apply({"libraries": {"create": ["Technique"]}})


def test_preview_writes_no_files(library: Library) -> None:
    report = library.preview({"libraries": {"create": ["Technique"]}})
    assert report.to_dict()["libraries"] == {"created": ["Technique"]}
    assert not (library.sync_dir / "Technique.lib").exists()
    assert "Technique" not in libraries(library)


def test_failed_write_rolls_back_files(library: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    original = syncfiles.write_collection
    calls = []

    def flaky(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise OSError("disk full")
        original(*args, **kwargs)

    monkeypatch.setattr(syncfiles, "write_collection", flaky)
    with pytest.raises(OSError):
        library.apply({"libraries": {"create": ["One", "Two"]}})
    assert not (library.sync_dir / "One.lib").exists()  # created file removed again
    assert {"One", "Two"}.isdisjoint(libraries(library))


def test_restoring_an_old_backup_keeps_library_files(library: Library, tmp_path: Path) -> None:
    backup = library.backup()
    (backup.path.parent / "Sync" / safety.COLLECTIONS_MARKER).unlink()  # as made by <= 1.0.1
    library.apply({"libraries": {"create": ["Technique"]}})
    safety.restore_sync_files(backup, library.sync_dir)
    assert (library.sync_dir / "Technique.lib").exists()

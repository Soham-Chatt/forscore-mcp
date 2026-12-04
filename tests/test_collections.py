"""Creating, renaming, filling and deleting libraries, setlists and bookmarks (direct writes)."""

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


def test_setlists_take_bookmarks(library: Library) -> None:
    library.apply({"setlists": {"create": {"X": ["Fur Elise", "Kinderszenen › Träumerei"]}}})
    assert [(e[1], e[2]) for e in entries(library, "X")] == [(6, "Fur Elise"), (5, "Träumerei")]
    fur_elise, traumerei = sync_file(library, "X.set")["items"]
    assert "Bookmark" not in fur_elise
    assert traumerei == {
        "FilePath": "Kinderszenen.pdf",
        "Title": "Träumerei",
        "Identifier": traumerei["Identifier"],
        "First Page": "7",  # text, as forScore writes it
        "Last Page": "7",
        "Bookmark": "YES",
    }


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


# ---- bookmarks -----------------------------------------------------------------------------


def test_create_bookmark_like_forscore(library: Library) -> None:
    report = library.apply(
        {
            "bookmarks": {"create": [{"score": "Kinderszenen", "title": "Von fremden Ländern",
                                      "pages": "1-2"}]},
            "items": [{"match": "Kinderszenen › Von fremden Ländern", "set": {"difficulty": 2}}],
        }
    )  # fmt: skip
    assert report.bookmarks == {"created": ["Kinderszenen › Von fremden Ländern (p. 1-2)"]}
    assert report.changes["Kinderszenen › Von fremden Ländern"]["difficulty"] == [None, 2]
    item = library.item("Kinderszenen › Von fremden Ländern")
    assert (item.kind, item.pages, item.path) == ("bookmark", "1-2", "Kinderszenen.pdf")
    # starts with the score's composers and libraries, as in forScore
    assert (item.composers, item.libraries) == (["Robert Schumann"], ["Lesson Materials"])
    with sqlite3.connect(library.path) as conn:
        (z_max,) = conn.execute("SELECT Z_MAX FROM Z_PRIMARYKEY WHERE Z_NAME = 'Item'").fetchone()
        assert z_max == 6
        (score_opt,) = conn.execute("SELECT Z_OPT FROM ZITEM WHERE Z_PK = 4").fetchone()
        assert score_opt > 1  # the score changed too
    entry = sync_file(library, "Kinderszenen.pdf.itm")["bookmarks"][1]
    assert entry["Identifier"] == item.uuid
    assert (entry["Title"], entry["First Page"], entry["Last Page"]) == (
        "Von fremden Ländern", 1, 2,
    )  # fmt: skip
    assert (entry["Composer"], entry["Difficulty"]) == ("Robert Schumann", 2)
    assert "FilePath" in entry["kRecoverablePaddedKeys"]
    assert [d for d in library.sync_drift() if d.item == item.name] == []
    again = {"bookmarks": {"create": [{"score": "Kinderszenen", "title": "Von fremden Ländern",
                                       "pages": "1-2"}]}}  # fmt: skip
    assert library.preview(again).empty  # idempotent


def test_bookmark_pages_are_checked(library: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    def create(pages: object) -> dict:
        return {"bookmarks": {"create": [{"score": "Kinderszenen", "title": "X", "pages": pages}]}}

    for bad in ("0", "3-2", "two", True, None):
        with pytest.raises(ChangesetError, match="pages"):
            library.preview(create(bad))
    with pytest.raises(ChangesetError, match="already has a bookmark"):
        library.preview(
            {"bookmarks": {"create": [{"score": "Kinderszenen", "title": "träumerei",
                                       "pages": 8}]}}
        )  # fmt: skip
    with pytest.raises(ChangesetError, match="only be added to scores"):
        library.preview(
            {"bookmarks": {"create": [{"score": "Kinderszenen › Träumerei", "title": "X",
                                       "pages": 1}]}}
        )  # fmt: skip
    monkeypatch.setattr(Library, "_page_count", lambda self, pdf: 12)
    with pytest.raises(ChangesetError, match="has 12 pages"):
        library.preview(create("12-13"))
    assert not library.preview(create(12)).empty


def test_delete_bookmark_from_setlists_and_sync_file(library: Library) -> None:
    report = library.apply({"bookmarks": {"delete": ["Kinderszenen › Träumerei"]}})
    assert report.bookmarks == {"deleted": ["Kinderszenen › Träumerei"]}
    assert [i.name for i in library.items()] == [
        "Fur Elise", "Kinderszenen", "Waltz in B Minor", "Wet Hands",
    ]  # fmt: skip
    assert [e[2] for e in entries(library, "Gig")] == ["Wet Hands"]
    assert sync_file(library, "Gig.set")["items"][0]["Title"] == "Wet Hands"
    assert sync_file(library, "Kinderszenen.pdf.itm")["bookmarks"] == []
    with sqlite3.connect(library.path) as conn:
        assert conn.execute("SELECT * FROM Z_4COMPOSERS WHERE Z_4ITEMS1 = 5").fetchall() == []
    with pytest.raises(ChangesetError, match="Only bookmarks"):
        library.preview({"bookmarks": {"delete": ["Kinderszenen"]}})


def test_csv_method_refuses_bookmark_changes(safe_library: Library) -> None:
    with pytest.raises(ChangesetError, match="needs method 'direct'"):
        safe_library.apply({"bookmarks": {"delete": ["Kinderszenen › Träumerei"]}})

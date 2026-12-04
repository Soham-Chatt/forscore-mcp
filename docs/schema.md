# forScore library schema (reverse-engineered)

forScore (tested with 15.2 on macOS) stores its library in a Core Data SQLite database:

```
~/Library/Containers/com.mgsdevelopment.forscore/Data/Library/Preferences/library.4sl
```

Prior art: [forscore-cli](https://github.com/danielhopkins/forscore-cli) (Rust, MIT) edits the
same store and also writes the sync files. Its key decoding treats the middle digit as a sharp
flag, which does not match the data. Nothing here is a documented API. `schema.py` checks the parts listed below every time it opens
the store, and refuses to work with a store that does not match.

## Entities

`Z_PRIMARYKEY` maps entity names to ids (`Z_ENT`) and holds the per-entity primary-key counter
(`Z_MAX`). Sub-entities share their parent's table and counter.

| Entity | Table | Notes |
|---|---|---|
| Item | `ZITEM` | parent of Score and Bookmark |
| Score | `ZITEM` (`Z_ENT` = Score) | one PDF |
| Bookmark | `ZITEM` (`Z_ENT` = Bookmark) | page range within a score: `ZSCORE` → parent, `ZSTARTPAGE`/`ZENDPAGE`; `ZPATH` repeats the parent's PDF |
| Library | `ZLIBRARY` (`ZTITLE`, `ZINDEX` = menu position) | membership through `Z_4LIBRARIES`, like metadata values |
| Setlist | `ZSETLIST` (`ZTITLE`, `ZUUID`, `ZINDEX`/`ZMENUINDEX`) | entries are `ZCYLON` rows (entity "Cylon"), below |
| Meta | `ZMETA` | parent of Composer, Genre, Keyword, Label, Difficulty, Rating; new rows take `Z_MAX + 1` of **Meta** |

## Libraries and setlists

Observed in forScore 15.2 by creating, renaming and deleting them in the app:

- **Create library:** a `ZLIBRARY` row (`Z_PK` = `Z_MAX + 1` of Library, `Z_OPT` 1,
  `ZINDEX` = next position, `ZTITLE`) and the sync file `<title>.lib`.
- **Create setlist:** a `ZSETLIST` row (`ZUUID` a new upper-case UUID, `ZINDEX` and `ZMENUINDEX`
  the next position) and `<title>.set`. Each entry is a `ZCYLON` row: `ZITEM` (the item),
  `Z4_ITEM` (the item's entity, Score or Bookmark), `ZSETLIST`, `Z_FOK_SETLIST` (order; the
  app spaces entries 1024 apart), `ZSHUFFLE` (a random 16-bit number) and its own `ZUUID`.
- **Rename:** `ZTITLE` changes and `Z_OPT` goes up by one; the old sync file is deleted and a
  new one is written under the new title (it gets a new CloudKit record).
- **Delete library:** the row and its `Z_4LIBRARIES` links go; the scores stay. The `.lib`
  file is deleted.

The tool does the same with direct writes (`libraries` and `setlists` changeset sections) and
also rewrites the `.itm` files of scores whose libraries changed. Tested: with forScore quit,
the tool created a library and renamed a library and a setlist; on its next launch forScore
showed them, rewrote the new files, gave them CloudKit records and dropped the old files'
records without bringing them back.

## Creating and deleting bookmarks

Observed in forScore 15.2 by creating a bookmark (title and pages only) and adding it to a
setlist in the app:

- **Create:** a `ZITEM` row with `Z_ENT` = Bookmark, `Z_PK` = `Z_MAX + 1` of **Item** (shared
  with scores), `Z_OPT` 1, `ZPLACEHOLDER` 0, `ZSTARTPAGE`/`ZENDPAGE`, `ZSCORE` (the score),
  `ZPATH` (the score's PDF), `ZTITLE`, `ZSORTTITLE`, a new upper-case `ZUUID`; `ZADDED` and
  `ZMODIFIED` stay NULL. It is linked to the score's composers, genres, keywords (tags) and
  libraries, but not its difficulty. The score's `Z_OPT` goes up and `ZMODIFIED` changes. The
  score's `.itm` gets an entry in `bookmarks`: `kRecoverablePaddedKeys` (a fixed list of 27
  keys), `FilePath` (the PDF name in NFD), `Title`, `Identifier`, `First Page`/`Last Page`
  (integers) and the inherited `Composer`, `Genre`, `Keyword`.
- **In a setlist:** a `ZCYLON` row like a score's, with `Z4_ITEM` = Bookmark. Its `.set` item
  adds `"Bookmark": "YES"` and `First Page`/`Last Page` as *strings*; `FilePath` is in NFD.

The tool does the same (`bookmarks` changeset section). Deleting removes the row, its
category links and setlist entries, and its entry in the score's `.itm`; bookmarks with
recordings or audio tracks (`ZRECORDING`/`ZTRACK` rows) are refused. Tested with forScore
quit: forScore showed tool-made bookmarks and opened them on the right pages, showed them in
a tool-made setlist, rewrote the score's `.itm` with the same entries, and did not bring back
a bookmark the tool had deleted.

## Item columns used

| Column | Meaning |
|---|---|
| `ZUUID` | stable id, identical across synced devices |
| `ZTITLE`, `ZSORTTITLE` | title, and its sort form (leading article and punctuation removed) |
| `ZREFERENCE` | free-text reference field (Op./BWV/…) |
| `ZKEY` | three-digit key code (below) |
| `ZPATH` | PDF file name in the app's `Data/Documents` folder |
| `ZRATING`, `ZDIFFICULTY` | foreign keys to Rating (`ZVALUE5` = 1–5) and Difficulty (`ZVALUE1` = 1–3) rows in `ZMETA`, not the numbers themselves |
| `ZMINUTES`, `ZSECONDS` | duration |
| `Z_OPT`, `ZMODIFIED` | Core Data version counter; modification time in seconds since 2001-01-01 |

## Metadata values (`ZMETA`)

| Kind | Entity | Text column | Join table (item ↔ meta) |
|---|---|---|---|
| composers | Composer | `ZVALUE` (+ `ZLAST` = sort name) | `Z_4COMPOSERS` |
| genres | Genre | `ZVALUE2` | `Z_4GENRES` |
| tags | Keyword | `ZVALUE3` | `Z_4KEYWORDS` |
| labels | Label | `ZVALUE4` | `Z_4LABELS` |

Join-table and column names include entity ids (`Z_4ITEMS1`, `Z_10COMPOSERS`, …); `schema.py`
derives them instead of hard-coding them. Libraries use the same pattern with `ZLIBRARY.ZTITLE`.

## Key code

`ZKEY` = note × 100 + accidental × 10 + mode, where note C=1 … B=7, accidental 0 = ♭,
1 = natural, 2 = ♯, and mode 0 = major, 1 = minor. 611 = A minor, 300 = E♭ major,
421 = F♯ minor. Confirmed against values set in the app.

forScore's CSV export and PDF-metadata import use a MIDI-style pair instead: `keysf`, the
number of sharps (negative for flats), and `keymi`, 0 for major and 1 for minor. A CSV export
from the app agrees with the code above for every score, for example 511 = −2/1 = G minor.

## Sync

forScore does **not** sync the database. It syncs one sync file per score,
`Preferences/Sync/<pdf name>.itm`, through iCloud. Each file is a gzipped binary plist holding
that score's metadata, pages and other data. The app rewrites a score's file whenever the
score is edited in the app.

The metadata keys this tool writes are:
- Scores: `title`, `composer`, `genre`, `keywords` (tags), `labels`, `libraries`,
  `reference`, `key` (the same code as `ZKEY`), `rating`, `difficulty`, `minutes` and
  `seconds`.
- Bookmarks: an entry in their score's `bookmarks` array, matched by `Identifier` (the
  bookmark's `ZUUID`), with capitalised keys: `Title`, `Composer`, `Genre`, `Keyword`,
  `Label`, `Reference`, `Key`, `Rating`, `Difficulty`, `Minutes`, `Seconds`. `First Page`,
  `Last Page` and the rest are left alone (except when the tool creates the bookmark).
- Lists are joined with ", ", and an empty value removes the key.

Other files in `Sync/`: `<title>.lib` per library (`title`, `index`); `<title>.set` per setlist
(`title`, `menuIndex`, `items` of `{FilePath, Title, Identifier}`, where `Identifier` is the
entry's `ZCYLON.ZUUID`, not the score's; bookmark items add `Bookmark`, `First Page` and
`Last Page`). Both also carry `kRecoverableDestination` (4) and
`kRecoverablePaddedKeys` (the data keys: `index, title`; `items, lastPlayed, library,
menuIndex, title`).

forScore notices changed sync files through `.syncFolderState`, which lists each file's size and
modification time, and maps each file to its CloudKit record in `.syncFolderIDs` (an
NSKeyedArchiver plist). The tool never edits either: files it adds or removes while forScore
is quit are picked up on the next launch.

Editing only the database leaves the sync files stale, so other devices never see the change.
In practice, after database-only edits a synced iPad kept showing the old values for every
score whose sync file forScore had not rewritten itself. Bumping `Z_OPT` and `ZMODIFIED` is
*not* enough.

Direct writes therefore update each changed score's sync file in the same step, and bump
`Z_OPT`/`ZMODIFIED` so the database stays consistent. `forscore-mcp sync-check` (and the
`doctor` check) compares the two.

If they ever drift, force a full resync:
1. Turn sync off on the other devices.
2. On the Mac, turn sync off and on again, choosing to keep this device's data.
3. Turn sync back on on the other devices.

forScore must not be running during writes; otherwise it may overwrite the changes from memory.

## Official interfaces (for reference)

- URL scheme `forscore://open|service|action`: navigation only.
- Shortcuts (App Intents): the app declares metadata actions (`SetKey`, `SetReference`,
  `AddMetadataIntent`, `RemoveMetadataIntent`, `RenameScoreIntent`, …). This is a possible
  future backend that would not touch the database, but it needs user-built Shortcuts and is
  slow for bulk edits.
- **Backups › Metadata (CSV) › Import/Export: the write path this tool uses by default**
  (`csvimport.py`). forScore recommends it. Columns: `Filename, Title, Start Page (Bookmark),
  End Page (Bookmark), Composers, Genres, Tags, Labels, Reference, Rating, Difficulty, Minutes,
  Seconds, keysf, keymi`; UTF-8, comma-separated, lists joined with ", ". Verified with
  forScore 15.2:
  - `open -a forScore file.csv` copies the file into forScore's Documents, and the Import list
    shows CSVs from there.
  - forScore previews only the cells that differ and applies them on Save, updating the
    database and the sync files itself.
  - Rows match scores by `Filename`; unknown files are ignored.
  - An empty cell clears the field, and lists are replaced, not merged.
  - Bookmark rows must follow their score's row. Bookmark rows alone give "No usable data
    found". The rows under a score are meant as its complete bookmark list: they match by
    title, unknown titles are added, and missing bookmarks are removed.
  - A score row without bookmark rows removes all of that score's bookmarks.
  - Bookmark matching is unreliable (forScore 15.2): re-importing forScore's own unchanged
    export can list bookmarks as "Added", or as "Updated" with no fields. Saving such a
    preview deleted a bookmark in testing. The tool therefore never writes scores that have
    bookmarks, or bookmarks, to a CSV.
  - Values that become unused are not deleted, but forScore hides them.
- In October 2026 forScore's support confirmed that direct database or sync-file edits are risky
  and that the CSV import is the supported way. Direct writes are kept only as an opt-in.
- PDF metadata on import (Title, Author → composers, Subject → genres, Keywords → tags).

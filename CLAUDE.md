# CDASH Digester — Project Briefing

## What This Is

A PySide6 desktop application that validates, prescreens, and catalogs archival media batches for the CDASH (Cambridge Digital Architectural Survey History) system. It processes batch folders of JPEG, TIFF, and PDF files, checks them against acceptance criteria, and exports CSV catalogs.

## Project Layout

```
src/
  cdash_digester/
    digester.py          — Session facade; owns batch state, delegates to services/
    cdash_objects.py     — Domain constants, name parsers, BatchDB (facade over db/)
    models.py            — Dataclasses per working table (dict-compatible via Row mixin)
    prescreener.py       — Per-file acceptance checks; screen_file() is the core function
    repair_media.py      — repair_file()/rotate_file() + repair_reject.csv logging
    validator.py         — CDASHValidator: live Omeka-S REST lookups (folders, places)
    exiftool_util.py     — One-shot ExifTool subprocess helper (read/write tags)
    pdf_report.py        — PDF Archival Info: runs Poppler, builds a PdfReport
    exif_ex.py           — CLI: dump all ExifTool tags for a file
    db/
      database.py        — Connection, schema, migrations, bool-aware row factory
      repositories.py    — One repo per aggregate; all SQL lives here
    services/            — The real work, one class per operation
      scanning.py        — ScanService + FolderScanner (batch/folder/media scan)
      screening.py       — ScreeningService (prescreener results + file cache)
      validation.py      — ValidationService (folder/place validation + caches)
      assignment.py      — AssignmentService (interactive metadata assignment)
      repair.py / reject.py / rotate.py — per-action media services
      export.py          — CatalogExportService (CSV output)
    gui/
      main_window.py     — Top-level PySide6 window, menus, QThread worker
      folder_pane.py     — Left pane: item set folder tree
      folder_info_pane.py— Selected-folder detail panel
      media_table.py     — Right pane: media file table with status columns
      thumbnail_pane.py  — Thumbnail preview grid
      preview_window.py  — Full-size, read-only image viewer
      console_window.py  — Log output window
      status_colors.py   — Shared go/no-go colour helpers
```

Layering: `gui/ → Digester → services/ → BatchDB → db/ → sqlite3`. The GUI never
touches the DB or a service directly — every call goes through `Digester`.

## Naming Conventions

- **Batch folder**: `CDB<YYMMDD>[a-z]?-<name>` (e.g. `CDB260320-Test_batch`)
- **Media folder**: `[F<index>-]<slug>-OF<item_set_id>` (e.g. `F6-Mass_Ave-OF43111`)
  - The `F<index>` in the folder's own name is **authoritative**: a folder
    already named `F6-…` keeps index 6 across scans and cache purges. The
    folder cache is only memory — it raises the allocation floor and covers a
    folder that lost its prefix. Only a folder with no index gets a new number
    (the next free one, clearing both on-disk and cached indices). A duplicate
    claim is warned about and the later folder is reassigned. This keeps
    `batch_folder_id` — and the `batch_doc_id`/`batch_media_id` identifiers
    exported in `document.csv`/`media.csv` — stable. See
    `ScanService._assign_folder_indices`.
- **Media file stem**: `<place_slug>-<doc_index>p<page_index>[-<doc_type>][-OP<place_id>]`
  - e.g. `Mass_Ave-0027p0001-VE-OP43296`
  - The delimiter before `<doc_index>` is **written** as `-`
    (`naming.DOC_INDEX_DELIM`), but `_` is still **accepted** on input so
    legacy names keep parsing — `naming._MEDIA_RE` matches `[-_]` there. A
    legacy `_` name is renamed to the `-` form on its first scan. Note the
    place slug itself may contain `_`; only the delimiter changed.
  - `<doc_type>` is **optional** — the intermediate form `Mass_Ave-0027p0001-OP43296`
    is indexed and placed but not yet typed. The scanner writes that form and
    must be able to read it back, or a rescan would mint a second `doc_index`
    for a file that already has one. `-OP<id>` cannot be mis-parsed as a doc
    type: `[A-Z]{2}` can take the `OP`, but the trailing digits then anchor
    nothing and the match backtracks.
- **Slug length cap**: the folder slug and the place slug the digester writes
  are both capped at `naming.SLUG_MAX_LEN` (40) by `naming.short_slug`, which
  cuts at the last `_`/`-` within the limit (hard-cutting a single over-long
  word) and strips trailing delimiters. The reason is path length: Windows
  without long-path support refuses paths over 260 characters, and these two
  slugs come from free Omeka text. Relative paths don't avoid the limit;
  Windows resolves them to full paths first. `short_slug` is idempotent, so a
  rescan reproduces the same names. `batch_doc_id`/`batch_media_id` use the
  short form, since they're built from the same `id_slug`; `doc_title` keeps
  the full `place_item`. Backups in `repaired/` keep the name they had when
  backed up.
- **Path length check**: the cap can't help a batch that is stored deep on
  disk, so the scanner checks every media file's absolute path against
  `constants.PATH_LEN_LIMIT` (250 = Windows' 259 usable characters less room
  for a `repaired\` backup). It checks both the current path and the rename
  target. An over-long file is registered not ready with the filename issue
  `Path Length` (`constants.PATH_LENGTH_NOTE`) and is not renamed. If the
  current path is the long one, the file is also not screened, since opening
  it would fail and record a misleading "Unreadable"/Reject. It still goes
  through doc tracking, so its `doc_index` stays claimed. Each hit logs an
  error, and `scan_batch`/`rescan_folder` end with one console error that
  says how many characters shorter the batch's location needs to be and
  suggests moving it somewhere shallower. The check runs whether or not
  Windows long-path support is on, because batches move between machines.
- **Capture stem** (pre-canonical, as batches arrive from the field):
  `<place_slug>-<capture_seq>[-<doc_type>][-OP<place_id>]`, parsed by
  `naming.parse_capture_name`. See "Doc Index and Name Evolution" below.
  The number may be omitted when the place ID is present:
  `<mnemonic>[-<doc_type>]-OP<place_id>`.
- **Doc types**: 2-letter codes — VE (Exterior View), VI (Interior View), RF (Research Form), AI (Architectural Inventory), VP (Plan View), and others — defined in `cdash_objects.DOC_TYPES`

- **Place not in this folder**: a place ID that is valid in CDASH but whose
  `item_set_ids` don't include the parent folder's `OF<id>` is flagged
  (`PLACE_FOLDER_MISMATCH_NOTE`), not name-ready, and the file is **not
  renamed**, like an unresolved place. Its identifiers use the slug it arrived
  with. Assign Metadata refuses such a place, including via "No Change". A
  place that lists no item sets skips the check.

## Batch Folder Structure

Actual on-disk layout (lowercase; this diagram was aspirational/stale for a
long time and didn't match the real code — corrected here):

```
CDB<date>-<name>/
  media/
    <media-folder>/
      *.tif / *.jpg / *.pdf
      repaired/           — originals backed up here before an in-place repair
  catalog/
    batch_db.sqlite       — generated by digester
    repair_reject.csv     — shared log: repair attempts/refusals + reject moves
                            (MediaFolder, Filename, Repair_Issues,
                             Repair_Action, Format_Issues)
  rejects/
    <media-folder>/       — files moved here by the Reject action
```

## Data Model (SQLite via BatchDB)

Key tables: `cdash_batch`, `cdash_folder`, `cdash_place`, `cdash_doc`, `cdash_media` (plus the persistent `cdash_folder_cache`/`cdash_place_cache`/`cdash_file_cache`). There is no `cdash_rejects` table — rejected/repaired activity is tracked in `catalog/repair_reject.csv`, not the DB.

`cdash_media` important columns:
- `ready` INTEGER (0/1) — whether file passed prescreening
- `format` TEXT — PIL mode (e.g. `"RGB"`) or PDF flavor: the full PDF/A profile (`"PDF/A-2B"`, `"PDF/A-4"`, `"PDF/A-2?"` when the marker is incomplete) or `"PDF"` when there is no PDF/A claim; `"Unreadable"` if the file couldn't be opened/decoded/identified
- `format_issues` TEXT — pipe-delimited, human-readable format/repair/rejection explanations (replaces the old `qa_note`/`qa_parts`)
- `repair_issues` TEXT — comma-separated issue codes (e.g. `"Reject"` or `"Flatten"`)
- `filename_issues` TEXT — human-readable name-parsing / place-validation problems (was `notes`; unrelated to format). Problems only — empty means fine.
- `name_ready` INTEGER (0/1) — whether the *name* has every required token (doc index, page, doc type, validated place). `ready` is `accepted AND name_ready`.

## Prescreener Acceptance Criteria

| Format | Rules |
|--------|-------|
| JPEG | 24-bit RGB, ≤ 100 MB, ≤ 108 MP |
| TIFF | 24-bit RGB or 8-bit grayscale (L), single-frame, any **lossless** compression — uncompressed, LZW, Deflate or PackBits. Compression is **not required**: see below |
| PDF | PDF/A only, and only the profiles in `prescreener.PDFA_ADMITTED` — see below. Also probed for structural defects |

### PDF/A profiles

The XMP marker is read for **both** `pdfaid:part` and `pdfaid:conformance`
(`_PDFA_PART_RE` / `_PDFA_CONFORMANCE_RE`, each matching element and attribute
form under any namespace prefix). Reading only the conformance letter — which
is what the screener used to do — cannot tell PDF/A-1b from PDF/A-3b, and only
one of those is admissible.

`format` carries the full profile: `PDF/A-2B`, `PDF/A-4`, `PDF/A-2?`.

**Admitted** (`PDFA_ADMITTED`): `1A 1B 2A 2B 2U 4`
**Declined**: `3A 3B 3U` and `4F` — all permit embedded files of *arbitrary*
format, so a conforming file is a container that can carry non-archival
payloads — plus `4E`, which permits 3D/RichMedia. One rule: **no arbitrary
embedded files, no 3D.** `4F` is declined for the same reason as `3x`; a higher
part number does not make it admissible.

PDF/A-4's base profile has no conformance letter, hence the bare `4`.

| XMP claim | `format` | Verdict |
|---|---|---|
| part + level, admitted | `PDF/A-2B` | accept |
| part + level, declined | `PDF/A-3B` | **Reject** — "not an accepted PDF/A profile" |
| part 4, no level | `PDF/A-4` | accept — complete, not partial |
| part only, part admitted | `PDF/A-2?` | accept + "marker incomplete" note |
| part only, part declined | `PDF/A-3?` | **Reject** |
| level only, no part | `PDF/A-?B` | accept + note — could be any part, so not assumed to be the excluded one |
| non-existent combination | `PDF/A-1U` | **Reject** — "not a recognised PDF/A profile" |
| unknown part | `PDF/A-5B` | **Reject** — admit-list membership is the only test |
| no marker | `PDF` | **Reject** — "Non-archival PDF" |

A declined profile is rejected exactly like a non-PDF/A: `repair_issues =
["Reject"]`, handled via the Reject action.

This reads the file's **claim**. It is not conformance validation — a file can
declare PDF/A-2B and not be one; that would need something like veraPDF. What
it does guarantee is that a file claiming an inadmissible profile no longer
passes as a generic "PDF/A".

`_check_pdfa_profile` (renamed from `_check_pdf_a1b`, which stopped being
1b-specific long ago) returns an *issues list* rather than a single message, so
an accepted file can still report an incomplete marker; `Reject` is gated on
the verdict alone.

### MuPDF messages (`pdf_util.py`)

MuPDF reports malformed PDFs through two channels, and PyMuPDF wires them up
differently: **warnings** are buffered only, but **errors** are also written
straight to **file descriptor 1 (stdout)** — not stderr, and not through any
Python mechanism, so nothing could catch them and lines like
`MuPDF error: format error: No common ancestor in structure tree` appeared in
the console with no indication of which file caused them.

`pdf_util` turns that display off at import (importing it is what silences the
console, so every module that opens a PDF imports it) and returns the messages
instead, via `drain_pdf_messages()` / `describe_pdf_defects()`. Nothing is lost:
the text stays in the same buffer either way. The buffer is **global and
cumulative**, so every `fitz` call site must drain it or the next file inherits
the previous one's messages.

The prescreener folds the result into `format_issues` as
`PDF structure: <message>`. These are recorded, not rejected — MuPDF recovers,
and a broken tagged-structure tree does not disqualify PDF/A-1**b** (it would
disqualify 1**a**). Recovery chatter ("trying to repair…") and MuPDF's
"… repeated N times…" marker are filtered out.

**Screening has to provoke these messages**, because MuPDF only complains when
it reads the structure the problem lives in. Measured against the real test
batch, each stage finds what the earlier ones cannot:

| Stage | Finds |
|---|---|
| `fitz.open` | file-level damage (`xref`, `startxref`) |
| `load_page` (every page) | bad page tree, damaged page object |
| `get_pixmap` (page 1, 0.15×) | anything only visible when rasterising — including `No common ancestor in structure tree` |

The rasterising probe is why a defective file no longer screens as clean and
then surprises you at thumbnail time. It costs ~10–20 ms per PDF (even for a
107 MB one) and is paid once, since screening results are cached in
`cdash_file_cache`. Page 1 only — every page would be ~10 ms each.

## Repair Issue Codes

| Code | Meaning | Auto-repairable? |
|------|---------|-----------------|
| `Flatten` | TIFF is RGBA, LA, or I;16 (16-bit grayscale) mode | Yes — dropped to a clean mode (RGB/L) |
| `Unsupported Compression` | TIFF in a lossy or exotic codec (JPEG-in-TIFF, CCITT/fax, …) | Yes — re-saved with LZW compression |
| `Check MBs` | Uncompressed TIFF exceeds the size limit | Yes — compressed into a buffer and re-measured; committed only if it now fits, otherwise **refused** and the file left untouched. Stands alone (it used to be paired with `Compress LZW`) |
| `Reject` | Unsupported file type, multi-frame TIFF, PDF outside `PDFA_ADMITTED`, or any other oversized/wrong-format file | **No** — must be handled manually via the Reject action |

A Reject-flagged PDF (non-PDF/A, or a declined profile) has a second way out:
**Media > PDF to TIFFs** replaces it with one TIFF per page, once the PDF's
name is ready (Assign Metadata first). See "PDF to TIFFs"
at the end of this file.

For a multi-frame TIFF, unsupported file type, or any hard size-limit rejection, `repair_issues` is set to `["Reject"]` only — any other issues detected for that file are discarded in favor of the single `Reject` code.

### TIFF compression is optional

An uncompressed TIFF is a valid archival master and is **accepted as-is**. The
prescreener used to require tag 259 == 5 exactly, so a plain uncompressed file
was flagged `Compress LZW` and refused — asking the archivist to repair a file
with nothing wrong with it.

| Tag 259 | Codec | Verdict |
|---|---|---|
| absent / 1 | uncompressed | pass |
| 5 | LZW | pass |
| 8, 32946 | Deflate / ZIP | pass |
| 32773 | PackBits | pass |
| 6, 7 | JPEG-in-TIFF | `Unsupported Compression` |
| 2, 3, 4 | CCITT / Group 3 / Group 4 fax | `Unsupported Compression` |
| anything else | named from Pillow's own table | `Unsupported Compression` |

One rule: **lossless passes; lossy or exotic is re-saved as LZW.** The admitted
set is `prescreener._TIFF_ADMITTED_COMPRESSION`.

Repairs are unaffected — every TIFF write still applies
`compression="tiff_lzw"`, so a Flatten, a rotation or a `Check MBs` re-measure
all emit LZW. That is also why repairing `Unsupported Compression` needs no new
code: the existing commit path already re-encodes.

`format` now names the compression for TIFFs — `RGB 24-bit LZW`,
`RGB 24-bit uncompressed`, `RGB 24-bit JPEG`. LZW and uncompressed are both
accepted and have identical mode descriptions, so without this the GUI cannot
tell them apart. (This is the "add the flag LZW when appropriate" item deferred
from the Format Note ask below.)

Two consequences worth knowing:

- **`Check MBs` now stands alone.** It is raised only for an oversized
  *uncompressed* TIFF, keyed on the compression value itself rather than on
  `Compress LZW` being present. An oversized TIFF that already carries a codec
  — LZW, Deflate, or an unsupported one — is still an exclusive `Reject`:
  re-encoding compressed data to LZW does not shrink it.
- **`Compress LZW` is retired, not deleted.** The prescreener no longer raises
  it; `repair_media` still matches it, so a value stored by an older version
  keeps repairing. Same treatment `REPAIR_MULTIFRAME_TIFF` already has.


### One vocabulary, two spellings

The codes are named once in `constants.py` (`REPAIR_REJECT`, `REPAIR_FLATTEN`,
`REPAIR_COMPRESS_LZW`, `REPAIR_CHECK_MBS`) — the leaf both ends import, because
`prescreener.py` *raises* them, `repair_media.py` *matches* them, and
repair_media already imports prescreener for `MAX_FILE_MB`, so the vocabulary
cannot live in either without a cycle.

Two forms, and they must not be confused:

- **Canonical** (`"Compress LZW"`) — what is stored in
  `cdash_media.repair_issues` and shown in the GUI. Read a stored value back
  with `models.split_repair_issues`, the exact inverse of `join_repair_issues`.
- **Match token** (`"compress_lzw"`) — lowercase, spaces *and* hyphens folded
  to `_`, produced by `constants.normalize_repair_issue` (which
  `repair_media.parse_repair_issues` applies per code). Comparison only:
  deliberately lossy, so never store or display it. The tokens
  (`COMPRESS_LZW_TOKEN`, …) are **derived** from the canonical strings by that
  same function rather than written out, so the two cannot drift.

Both halves of that separation were bugs, found together and fixed together:

1. `normalize_repair_issue` folded hyphens but **not spaces**, so
   `"Compress LZW"` became `"compress lzw"` while repair_media tested for
   `"compress_lzw"`. Neither that branch nor `check_mbs` ever ran on a real
   file. LZW still got applied — the TIFF save path applies it unconditionally
   — so the only visible symptom was an empty `Repaired: ` in the log. The
   `Check MBs` refusal, however, was dead code, and a file still over the limit
   after compression was committed and reported as repaired.
2. `ScreeningService` read cached values back through `parse_repair_issues`
   (there was no `split_repair_issues`), so a code displayed as `Reject` on the
   scan that produced it and `reject` on every scan after.

The existing repair tests passed the underscore spelling directly, which is
exactly why they missed (1). `tests/test_repair_vocabulary.py` now drives
`repair_file` with whatever `screen_file` actually produced, and asserts every
canonical code normalizes to the token used to match it.

`iphone_vert` (EXIF-orientation rotation) has been retired from the prescreener's repair_issues vocabulary — it's no longer detected or flagged. Rotation is now a separate user-initiated action (`Media > Rotate CW / Rotate CCW`, see Phase 2 below), driven by `_ORIENTATION_ROTATE_CW`/`_CCW` and `_get_exif_orientation` in `repair_media.py`. The old `_ORIENTATION_ROTATION`/`_DEFAULT_VERT_ROTATION` tables that were reserved for it went unused once that shipped and have been deleted.

## Key Entry Points

- **GUI**: `cdash-digester` (script) or `python -m cdash_digester.gui.main_window`
- **Digester CLI test**: `python -m cdash_digester.digester`
- **Prescreener CLI** (inspect a single file): `python -m cdash_digester.prescreener <filepath>`
- **Repair CLI**: `python -m cdash_digester.repair_media <filepath> <issue_code> [...]`

## Key Dependencies

- `PySide6` — GUI framework
- `Pillow` — image reading, mode checks, frame counting, repair transforms
- `PyMuPDF (fitz)` — PDF metadata and XMP parsing; its console output is
  intercepted by `pdf_util.py` (see above), which every PDF-touching module
  must import for that reason
- `filetype` — pure-Python, no binary deps; magic-byte fallback in `prescreener.py` to identify a short format description (e.g. "ZIP", "MP4") for files PIL can't open
- `exiftool` (external executable, called via one-shot subprocess in `exiftool_util.read_tags`) — EXIF Orientation, HostComputer, DateTimeOriginal

## Development Notes

- ExifTool must be on PATH for EXIF reads to work.
- Repair backs up originals to a `repaired/` subfolder inside the file's own media folder (`Media/<media-folder>/repaired/`) — but only when a repair is actually committed. A refused (`Reject`) or reverted (still-oversized after `Check MBs` compression) repair leaves the original file completely untouched: no backup, no delete.
- The GUI runs `Digester` methods on a `QThread`; the `log` callback is the only UI coupling.
- `repair_file()` in `repair_media.py` must never attempt to repair `Reject`-flagged files — it returns early with a message pointing at the separate Reject action (`services/reject.py`), which is the only thing that moves/removes a file from the batch.


## Revisions to Repair Behavior:

These revisions are going to involve the data model of the Media class, the prescreener, the gui table view and the repair_media module. These changes will affect several getters and setters.

**Phase A — DONE.** `repair_issues` vocabulary (`Flatten`, `Compress LZW`, `Check MBs`, `Reject`) and retirement of `iphone_vert` are implemented in `prescreener.py`/`repair_media.py` (see Repair Issue Codes above). The four `repair_issues` sub-bullets that used to be listed here, and the "Changes to prescreener.py" `iphone_vert` bullet below, are both covered by this.

We recently made a clearer distinction between Repair and Reject functions.  Many classes and functions that are related to repairing image files, use names that involve the word 'reject.'  We want to clean replace these names with names that more effectively promote an understanding of the distinction.  For example, the rejects.csv table should be renamed repair_reject.csv.

## Changes to media Properties

**Phase B — DONE (with one simplification).** `format` (PIL mode / PDF flavor / `"Unreadable"`), `format_issues` (was `format_note`, now a pipe-delimited list built consistently across every format path), and `filename_issues` (was `notes`) are implemented across `prescreener.py`, `services/scanning.py`, `services/screening.py`, `db/repositories.py`, `models.py`, `db/database.py`, `gui/media_table.py`, and `services/export.py`. `qa_note`/`qa_parts` are retired. The dead `MediaPrescreener`/`write_rejects_csv`/`update_media_prescreener_props` code path (unreachable from the live app) was deleted as part of this. See Data Model above for the current column set.

Simplification: `format_issues` carries forward the same content `qa_note` used to (problems found, plus the PDF conformance message) — it does **not** yet add the richer positive descriptors the original ask below mentions. A clean file's `format_issues` is simply empty. (The "LZW flag" half of that ask has since been satisfied a different way — `format`, not `format_issues`, names a TIFF's compression; see "TIFF compression is optional" above.) Revisit if that richer always-populated version is wanted.

Lets add a new Media property named "format"  It should carry the pil mode code representing the current format of the media file. PDF should be the value for a PDF without conformance tags,  PDF/A for a conforming one. In the case of files that pil or fitz can't identify, the value for format should be "Unreadable."

## Redefine Format Note 

The property "format_note" should be a list of values representing human-oriented explnations of the format and of repair or rejection issues.  

* Lets make all of the format related values formerly assigned to the  "qa_notes" or qa_parts property values of "format_notes" 

* A human readable description of the pil mode or other format string when available.
* For a TIF image, add the flag, LZW when appropriate.
PDF plus Conformance tag when available.
* Any string formerly assigned to the property: "qa_notes"
* for files that exceed megabyte limit 
(different for images and pdfs), append [mb_size] + "MB- exceeds limit"

# Retire QA_Note
*  Retire the qa_note and qa_parts property of media and related getters make sure all related getters and setters now update "format_note"


## Changes to Rejects.csv 

**Phase D — DONE.** `repair_media.py`'s `_append_rejects_csv()`/`rejects.csv` (shared log for both repair attempts/refusals and reject moves) is renamed to `_append_repair_reject_csv()`/`catalog/repair_reject.csv`, along with its one caller in `services/reject.py` and `digester.py`'s `_read_rejects_csv_counts()` → `_read_repair_reject_csv_counts()`. Everything else with "reject" in the name (`RejectService`, `rejects_path`, `reject_media_files`, the `rejects/` archive folder, `rejected_count`/batch stats) was already correctly named and left alone — confirmed during the Phase D audit.

* The table formerly known as rejects.csv is not repair-reject.csv

* in the rejects.csv , the field "qa_note" should be replaced with "format_note" field piopulated with pipe delimited values. — **Moot**: this referred to the old dead `MediaPrescreener.write_rejects_csv()`'s `qa_note` column, deleted in Phase B. The live `repair_reject.csv` never had a `qa_note` field (its columns are `MediaFolder, Filename, Repair_Issues, Repair_Action`), so there was nothing left to rename here beyond the file itself. (A
`Format_Issues` column has since been added as the last field, carrying the
media row's `format_issues` so the log records *why* a file needed attention.
`_append_repair_reject_csv` migrates a log written under an older header.)

## Changes to prescreener.py

* DONE — we are no longer concerned about iphone_vert repair issue.  Note this also affects the remaie_media.repair_file function. 

## Changes to repair_media module.

**Phase C — DONE.** `repair_file()` in `repair_media.py` implements all four bullets below. One deliberate deviation: `Reject` no longer backs up + deletes the file (as it used to) — it leaves the file completely untouched, since the separate Reject action (`services/reject.py`) is now the only thing that moves/removes files from the batch. The backup-then-commit step was restructured to happen only after every refusal/revert check has passed, so a `Check MBs` repair that's still oversized after compression also leaves the file untouched rather than partially applying anything.

These changes are probably mostly in the repair_file module.  The logic is different in the following ways:

* If a file's repair_issue includes "Reject" return with a message saying that the file can't be repaired, and recommend that the use process it with the Reject function. 

* If a file's repair_issue list includes "Flatten", check the mode and decide what the mode should be withuot an alpha channel and return the transformed image with LZW compression.

* If a file repair_issue list includes Compress LZW but not "Flatten" return the image having been re-written with LZW compression. 

* If a media file has a repair issue == "Check Size" check the size against the max value after flattening and compressing.

After all of this, if the size is now within tolerances, copy the original image to the ./repaired folder and replace the original with the current form of the in-memory pil image. 



______________________________

## Phase 2

**Media > Rotate CW/CCW — DONE.** Implemented in `repair_media.py` (`rotate_file()`, plus the `_ORIENTATION_ROTATE_CW`/`_CCW` composition tables — empirically derived and round-trip verified against Pillow's own `ImageOps.exif_transpose()`, not hand-worked-out), `services/rotate.py` (`RotateService`), `digester.py` delegates, and `gui/main_window.py` (two new Media-menu actions, live enable/disable driven by the current pane selection). Two real bugs were caught and fixed while implementing this:
- `_get_exif_orientation()`'s ExifTool lookup only checked the `"EXIF:Orientation"` key; ExifTool only group-prefixes a tag when it needs to disambiguate from another group in that file, so it was silently always returning `None` for files without a collision. Now checks both `"EXIF:Orientation"` and the bare `"Orientation"` key.
- The "carry EXIF forward on PIL re-write" general practice below can't use `exif=` for TIFF output — passing a TIFF-sourced `getexif()`/`tag_v2` back through `exif=` corrupts the written file (reproduced against Pillow 12.2). TIFF saves instead get a small allowlist of purely descriptive IFD0 tags (`_SAFE_TIFF_METADATA_TAGS`: ImageDescription/Make/Model/Software/DateTime/Artist/Copyright) via `tiffinfo=`, excluding structural/raster tags that only make sense for the original file's exact byte layout. JPEG saves use `exif=` as originally planned.

* Add menu items Media > Rotate CW and Media Rotate CCW.  

* These will be associated with new functionality in repair_media.py 

* In the case of a jpeg image, modify the exif orientation tag to achieve a 90 degree clockwise or counter-clockwise rotation.

* In the case of a TIF, rotate the pixels.  

* If a TIF file has a native orientation tag or EXIF orientation tag, set this to the normal position. 

* Rotation does not apply to pdf format images or any media files that have a value of Reject in repair_issues.  

* If an image has repair issues, these would be addressed along with the rotation. 

* The rotation menu item is grayed out if there are no applicable media files selected in the thumbnail or metadata panes. 

* As a general practice regardless of whether rotation has been applied, any re-writes that happen with PIL should carry over EXIF data if it exists.  

* as usual, thumbnails should be regenerated after any rotation or repair. 


* Have the scanner look at all files in the media folder, not just ones that are admissable. FIles that are not admissable can be rendered as thumbnails, but with a not ready status and a repair issue would consist of "Reject". 

* Currently, a "_" delimiter is allowed in a media file name between the place slug and the doc_index.   We recently changed the regexp in the file name parser to recognize "-" in this position.  In a few weeks, after we have processed some legacy batches, we are going to require the "-".  What we need to do now is start using the "-" doc_index delimiter when assigning file names.  This may have effects on referencing files in the logic of the app.  So be careful. There is no need for complicated migration logic here, since the new release will only be launched against fresh batches with no pre-existing catalog


## Doc Index and Name Evolution — DONE

### One document number

`doc_index` (in the filename), `cdash_doc.folder_doc_sequence`, and the number
inside `batch_doc_id`/`batch_media_id` are **one value**. There used to be a
second, private counter in `FolderScanner` (`doc_seq`) that restarted at 0 on
every folder scan; identifiers were built from it while the rename used the
filename's `doc_index`, so any folder not numbered from 0001 exported
identifiers that did not describe its own files. That counter is gone.

Identifier composition is unchanged — `place_slug` and `doc_type` stay in:
- `batch_doc_id`   = `<batch_folder_id>-<id_slug>-<doc_index:04d>[-<doc_type>]`
- `batch_media_id` = `<batch_folder_id>-<id_slug>-<doc_index:04d>p<page:04d>[-<doc_type>]`

### Minting

`BatchDB.next_doc_index(item_set_id)` is the **only** allocator, shared by the
scanner and `AssignmentService`: `MAX(folder_doc_sequence) + 1` over the folder.
Indices are tabulated per folder and never re-used, and gaps are never filled.

No extra storage backs this: a full scan wipes `cdash_doc`, then rebuilds
`folder_doc_sequence` from the filenames on disk, so **the filenames are the
persistence**. Docs are inserted as the folder is walked, so a mint later in the
same scan already sees every index taken earlier in it. The scanner also
starts above the highest index any filename in the folder states
(`FolderScanner.max_named_index`), so a mint cannot take the index of a
canonical file that sorts later in the walk.

One accepted hole: an index minted for a file whose rename is suppressed
(because its place did not validate) reaches no filename, so a later scan may
hand that number elsewhere. Harmless — such a batch is not ready, so nothing
bearing that identifier can be exported.

Assign Metadata always mints a *fresh* index (it creates new documents), so
completing a run's doc type renumbers it. That is also what "Each page is its
own document" does, one fresh index per file.

### Capture-name evolution

Batches arrive named `<slug>-<capture_seq>[-<DT>][-OP<place_id>]`. `capture_seq`
is the camera's own counter: it orders files within a run and is otherwise
discarded — page numbers always restart at 1.

`FolderScanner._process_file` reads a stem as an indexed name first
(`parse_media_name`) and only then as a capture name (`parse_capture_name`), so
an already-indexed file can never be re-minted.

The grouping rule, keyed on `place_slug` in `self.capture_runs`:

| Capture file | Result |
|---|---|
| has `-OP<id>` | validates the place, **mints** a new `doc_index`, opens a run for that slug at page 1 (closing any earlier run for it) |
| no `-OP<id>`, run open for the slug | next **page** of that run — inherits its `doc_index`, `place_id` and `doc_type` |
| no `-OP<id>`, no open run | no document identity — registered untouched as "Name not in ready format" |

So repeating `-OP<id>` is how a filename says "new document, same place".

**Unnumbered names** (`<mnemonic>[-<DT>]-OP<id>`, e.g. `Mass_Ave-OP55`) are
capture names with `capture_seq=None`. Each is always its own document at page
1; it neither opens nor closes a run. With no number to anchor on, a two-letter
token counts as a doc type only if it is in `DOC_TYPES` (`Main-St-OP55` is a
street). A stem holding a damaged index token (`Mass_Ave-0027p-VE-OP55`) is
still refused, so a name that states an index is never given another.

- **Case 1** (`Mass_Ave-1-OP55` …): no doc type. Files are still indexed,
  registered, and renamed — to the doc-type-less form
  `Main_Place-0001p0001-OP55` — and flagged `Needs Doc Type`
  (`scanning.NEEDS_DOC_TYPE_NOTE`). Rescanning is idempotent.
- **Case 2** (`Mass_Ave-1-VE-OP55` …): the first file's doc type propagates to
  the whole run; those files are name-ready.

Files are walked in `naming.natural_key` order, not plain lexical order —
`Slug-10` must not overtake `Slug-9`, because runs are grouped in file order and
the rename that follows is not reversible. Canonical names are zero-padded and
sort identically either way.

### `name_ready`

`cdash_media.name_ready` (new column + migration) is the name-side counterpart
to `ready`: true only when the stem has a doc index, a page, a doc type and a
**validated** place. `ready` stays `accepted AND name_ready` — it additionally
requires format screening to pass. `filename_issues` remains problems-only
(empty means fine), consistent with `format_issues`; the positive label is
rendered by `gui/media_table.py`, which shows both flags via `status_colors`.

`assign_media_to_doc` sets `name_ready=1` and clears `filename_issues`:
assignment is the operation that finishes a name, so a file completed through
the GUI must not keep showing `Needs Doc Type` until the next scan.

# Improve PDF/A conformance screening — DONE

Implemented; the rule and the full case table live under "PDF/A profiles" in
Prescreener Acceptance Criteria above. Two changes from the original sketch,
both settled in discussion:

- **`4F` is declined, not admitted.** PDF/A-4f re-permits embedded files of
  arbitrary format — the same property that PDF/A-3 was being excluded for — so
  admitting it would have contradicted the reason for the exclusion.
- **`2A` is admitted.** It was on neither the admit nor the exclude list; it is
  a real profile, strictly stronger than 2B, so it belongs with the rest of
  part 2.

Also settled: a declined profile is rejected exactly like a non-PDF/A, and an
incomplete marker records what was found (`PDF/A-2?`) and is judged on the half
that is present rather than collapsing to `"PDF"`.

Verified against `CDB260727-Test_batch`: the batch's verdicts are **unchanged**
(7 admitted, 1 rejected for having no XMP) — every profile present is 1A, 1B or
2B — with the profile now named in `format`. This is a forward-looking guard,
not a fix for existing data.


September 8 2026

* There is a problem with the setting and re-use of the place_name property for CDASH Places.  The place Name is properly recorded by the validator.  I recently fixed the validator.py so that it records this value to the place_name property from the Omeka schema.  This property ony has a value sometimes, and that value does not include the house number or street name.  The place_item property -- which would be written to the output places.csv table -- is basically the entire place_slug for a properly named media file.  Currently the places CSV file makes the place_item and place_name the same value. 

* 

# `place_item` vs `place_name` — DONE (September 8 2026)

A CDASH place carries two distinct Omeka properties, and the digester used to
collapse them into one:

| Property | Example | Character |
|---|---|---|
| `cdash:placeItem` (290) | `105 Spring St - East End Union` | always present; house number + street (+ proper name). **The naming value.** |
| `cdash:placeName` (292) | `East End Union` | **often absent**; the proper/building name alone. Export only. |

`validator._extract_place_properties` read `cdash:placeItem` into a key named
`place_name` and never fetched `cdash:placeName` at all. That one value then ran
the whole stack — `cdash_place.place_name`, `ensure_place`'s return,
`id_slug = slugify(...)`, `doc_title` — and `_write_place_csv` wrote it to
**both** `placeItem` and `placeName`, so the two columns came out identical and a
round trip through Omeka copied property 290 into 292.

The two are now separate fields end to end: `place_item` (validator dict,
`Place` dataclass, `cdash_place`, `cdash_place_cache`, `PLACE_PROP_KEYS`) and
`place_name`.

- **`place_item` is the only naming value.** `ensure_place` returns it; the
  scanner slugifies it into `id_slug`, and `AssignmentService` into
  `place_slug`. `place_name` reaches no filename, identifier or doc title —
  `tests/test_scan.py::test_naming_ignores_place_name` pins this by scanning the
  same place twice, once with a `place_name` and once without, and asserting the
  filename, `batch_media_id`, `batch_doc_id` and `doc_title` are identical. If it
  ever fed a name, most places would name themselves with an empty string.
- **`place_name` is a pure export passthrough**, written to `place.csv`'s
  `placeName` column and blank when Omeka has none. `place.csv`'s header order
  and the `stage_create_place_mappings.json` bindings (col 3 → 290, col 4 → 292)
  were already right — they only looked wrong because both columns held the same
  value.

The `place.csv` / `place_fixed.csv` pair in `CDB260812-Test_batch_1.1_complete`
is the before/after: `place_fixed.csv` is the target output.

**Migration is column-only** (`_MIGRATIONS` in `db/database.py`): a DB written
before the split gains `place_item` as NULL and keeps the item string sitting in
`place_name`, so it exports a blank `placeItem` and a wrong `placeName` **until
the batch is rescanned**. Rescanning repopulates both from Omeka. New batches are
unaffected.

Note `place_item` (the item string) sits next to `place_item_id` (the Omeka item
ID) — similar names, different things.

# A document can contain only one PDF.

Currently we admit jpg images, tiff images and PDFs and all end up as media files that can become pages of documents.  This is a problem since PDF files already have multiple pages.  I would like to explore the possibilities for making a new rule for assigning media files to documents:

* If a Document includes a PDF as media, it can only contain one PDF file, and no additional media files of any type.  

This is going to affect the behavior of the Assign Metadata tool, and also the document tracking behavior in the folder scan function.

## Implemented (September 8 2026)

The rule as built: **a document holds either one PDF or any number of images,
never a mix.** A PDF is a paginated document already, so making it "page 3 of 5"
nests one pagination inside another.

Nothing consulted the file's type before this. `FolderScanner._process_file` had
`filepath.suffix` and `props["pdf_pages"]` in hand ~150 lines before the
new-doc-vs-append branch and used them only for the page count and the rename
extension; `AssignmentService` saw only `media_ids`, and `AssignDialog` only a
`count`.

`constants.is_pdf_filename()` is the single test — the **suffix**, not
`cdash_media.format`, which is a screening artefact (`"PDF/A-2B"`, `"PDF"`,
`"Unreadable"`, `None`). The 17 pre-existing ad-hoc `suffix == ".pdf"` checks in
`prescreener.py` / `repair_media.py` / `rotate.py` / `thumbnail_pane.py` were
left alone. The refusal text is `constants.PDF_SOLE_MEDIA_NOTE`, shared by both
enforcement points.

### Scanner (`services/scanning.py`)

- `doc_tracker` entries carry `has_pdf`. In the existing-document branch, a file
  is refused when `is_pdf or entry["has_pdf"]` — **symmetric on purpose**: it
  catches a PDF whose name claims an image's document *and* an image whose name
  claims a PDF's. The refused file is registered with `doc_item_id=None`,
  `ready=False` and the reason in `filename_issues`, exactly as the scanner
  already handles a `doc_index` conflicting with another place slug. (That
  neighbouring refusal omits the format columns and shows a blank Format cell;
  the new one includes them. The old one was left as-is.)
- **Capture runs**: a PDF still *inherits* `place_id`/`doc_type` from an open run
  — that is how it gets an identity when its own name omits `-OP<id>` — but
  never takes the run's `doc_index`, and never opens or closes a run. So the run
  survives the PDF and the images around it keep grouping:

  ```
  Main-1-OP55.tif -> doc 1 p1
  Main-2.pdf      -> doc 2, its own document
  Main-3.tif      -> doc 1 p2   (run still open)
  ```

### Assign Metadata

`AssignmentService.pdf_media_ids()` mirrors `RotateService.rotatable_media_ids`.
The illegal case is exactly `is_multi_page and len(media_ids) > 1 and
pdf_media_ids(...)` — a lone PDF with `is_multi_page=True` is legal (one
document, one PDF), and the single-page branch is always legal. Refused before
any document is inserted, like the folder-mismatch guard.

`AssignDialog(count, parent, has_pdf=...)` disables the multi-page radio, checks
the single-document one, and shows why, so the illegal choice is unreachable
rather than merely rejected. `main_window._assign_metadata` computes `has_pdf`
once when the dialog opens — not per selection change, so the cost that made
`_rotatable_ids` worth caching does not arise.

### `num_pages` — a real bug fixed alongside

A PDF's page count was read at screening and added to `cdash_doc.num_pages` by
`increment_doc_pages`, but `renumber_doc_pages` then **overwrote** `num_pages`
with the media-row count — so any PDF that went through Assign Metadata silently
reported `numPages = 1` in `document.csv` and `doc_pages = 1` in `media.csv`.
`pdf_pages` round-tripped through `cdash_file_cache` but was never stored on the
media row, so nothing could recover it.

`cdash_media` now has a `pdf_pages` column (+ migration), and
`renumber_doc_pages` sums `COALESCE(pdf_pages, 1)` across the document's media
rows instead of counting them. An image document is unaffected — its sum is a
sum of 1s — and the scan path and the assign path finally agree.

`tests/test_pdf_documents.py` covers both grouping paths, the symmetry, the
guard's non-overreach (a lone PDF, and a mixed selection assigned as separate
documents), and the `num_pages` regression; the dialog states are in
`test_gui_smoke.py`. Verified by mutation: neutering `is_pdf_filename` fails 6 of
them, and restoring the old `renumber_doc_pages` fails the page-count one.

# Lets make LZW compression optional 
I believe that the current behavior of the digester requires that tif files be compressed with LZW and that either the prescreener rejects files that are not LZW compressed, or maybe it just compresses them without any prompt. 

Lets make a plan to make LZW compression optional.  In a case where the file is being repaired for example removing the alpha channel, our default pil write will be to compress, or if a tiff file exceeds the size limit, we can try compressing it.  Otherwise, if a tif media file passes all other pre-screening criteria, the digester will not reject uncompressed tif files.  

Files that are compressed with some other method, will be rejected with a repair_issue, "Unsupported Compression"  In which case, the repair function will open the file and then save it with LZW compression. 

**DONE (September 8 2026).** Implemented as described, with two decisions taken
during planning: the admitted set is every *lossless* codec (uncompressed, LZW,
Deflate, PackBits), not just LZW and uncompressed; and an oversized TIFF that
already carries a codec stays an exclusive `Reject` — only an uncompressed one
gets the `Check MBs` second chance. `format` also gained the compression name.
The rule, the case table and the two consequences are documented under "TIFF
compression is optional" in Repair Issue Codes above.

# Mapping 2.7 coordinates & Remote Repo (branch `mapping-2.7`, December 2026)

The Omeka **Mapping** module moved from 1.6 to 2.7, and the item JSON changed
shape:

| Mapping | Key | Shape |
|---|---|---|
| 1.x (old prod) | `o-module-mapping:marker` | `{"o-module-mapping:lat": …, "o-module-mapping:lng": …}` |
| 2.x (stage) | `o-module-mapping:feature` | `{"o-module-mapping:geography-type": "Point", "o-module-mapping:geography-coordinates": [lng, lat]}` |

The coordinates are **GeoJSON, so `[lng, lat]`**: the opposite of how they
are usually said aloud.

`validator.feature_latlon` reads **2.x only**:

- The first `Point` feature wins.
- With no Point, it takes the **centroid of the first feature**, computed by
  pure-Python `_centroid` in planar lng/lat, which is fine at city scale:
  - Polygon: area-weighted (shoelace) centroid of the outer ring
  - LineString: length-weighted centroid
  - Multi*: vertex mean
  - zero-area or zero-length shapes: vertex mean
- No features, or malformed geometry, give `None`/`None`, and the place still
  validates.

An item with a `marker` and no `feature` raises `MappingVersionError`.
`validate_place` turns it into an `ERROR: … uses Omeka Mapping module 1.x …`
status. The old code silently exported blank coordinates against a 2.x server,
and this branch refuses to do the mirror-image thing against a 1.x one.

The CSV import side is unchanged. The 2.7 bulk-import mapping JSONs still use
`column-map-lat`/`column-map-lng`.

### Remote Repo (Omeka API root)

The API root is no longer hard-coded.

- **Digester > Remote Repo…** (`gui/dialogs.RemoteRepoDialog`) picks it, with
  Production/Stage presets (`constants.DEFAULT_API_BASE` /
  `STAGE_API_BASE`).
- **Test** runs `Digester.probe_remote` → `validator.probe`, which reports
  "Mapping 2.x" or warns on 1.x.
- `constants.normalize_api_base` accepts the site root or `/api`, with or
  without a trailing slash.
- The choice is persisted with `QSettings` (`gui/settings.py`, key
  `remote/api_base`) and is the default for every later batch until it is
  changed.
- On first use (nothing saved yet), Choose Batch Folder opens the dialog
  first. Cancelling it cancels the open.
- Core code stays Qt-free: `Digester(…, api_base=…)` and
  `Digester.set_api_base()` take a plain string.
- The console logs `Omeka API: <url>` when a batch opens and when the server
  changes.
- CLI: `python -m cdash_digester.validator --api <url> place <id>`.

**Changing servers with a batch open offers to purge the validation caches.**
`cdash_place_cache`/`cdash_folder_cache` are keyed only by Omeka ID, so rows
cached from the previous server would otherwise be reused with no network
call. This includes places cached with blank coordinates before this change.

# PDF to TIFFs (Media menu, December 2026)

`repair_media.pdf_to_tiffs` (via `services/pdf_to_tiffs.py`, Digester
`convert_pdfs_to_tiffs`/`pdf_convertible_media_ids`) replaces a PDF with one LZW
TIFF per page. It is optional and user-initiated, not driven by
`repair_issues`. It is enabled for any PDF **whose name is ready**
(`name_ready`), including Reject-flagged ones: converting a non-PDF/A PDF to
TIFF masters is the remedy for it, and name readiness is judged independently
of format screening.

**Extract or render, per page.** A page is *extracted* (decoded with
`fitz.Pixmap(doc, xref)`, at native resolution, never upsampled) only when it
is just one scanned image:
- exactly one image, covering ≥95% of the page
- no vector drawings
- no visible text (render mode 3, the usual OCR layer, is allowed)
- an upright, unflipped placement, and not a stencil mask

As a safety net, the extracted pixels are compared with a small render of the
same area, and the page is rendered instead if they disagree.

Every other page is *rendered* at **300 dpi of its own size**. `/Rotate` is
honoured on both paths, so landscape stays landscape.

**20 MP cap.** No output exceeds 20 MP: a rendered page's dpi is lowered just
enough to fit, and an extracted image is downsampled (LANCZOS). 11×17" at
300 dpi is 16.8 MP, so every page up to tabloid keeps 300 dpi. The TIFF dpi tag
records the effective resolution. A neutral RGB result is stored as `L`.

**Naming: a ready name is required.** A PDF stem `Slug-0027p0001-VE-OP55`
gives `Slug-0027p0001…p000N-VE-OP55.tif`. The PDF was its document's only
media, so those pages are free, and the rescan reads them back as the **same
document** (same `batch_doc_id`) with N pages, already name-ready.

A PDF without a ready name is refused, and left untouched. It must first get a
doc index, doc type and place through Assign Metadata, which works on a lone PDF
of any format. In the GUI the action stays disabled, with a tooltip saying so;
`pdf_to_tiffs` itself also refuses a stem lacking any of the tokens
(`_ready_pdf_name`), and the service checks `name_ready` (which adds place
validation).

This replaced a `-pg0001…` fallback for other stems. On a real batch it turned
`images_in_pdf-VE-OP43287.pdf` into `images_in_pdf-VE-OP43287-pg0001.tif`: the
page number came after `-OP<id>`, the tokens the name did carry were stranded,
and every page had to be finished by hand.

Other repairs (Flatten, Unsupported Compression, Check MBs, Rotate) do **not**
require a ready name: they rewrite pixels in place and never choose a filename,
and the next scan names the file as usual.

**Atomic.** All pages are written to `repaired/.p2t/` as `0001.tif`, … and
take their real names only when moved in. The scanner only reads a media
folder's top-level files, so it never sees them there. The PDF is then backed
up to `repaired/`, the TIFFs moved in and the PDF removed.

The staging names are short on purpose: Windows without long-path support
refuses paths over 260 characters. Staging under the final names one folder
deeper failed on a real batch (a 265-character staging path, for a final path
of 238).

Any failure before the move leaves the folder byte-identical: a target name
that already exists, an unreadable or encrypted PDF, or a page over
`MAX_FILE_MB`. A failure during the move is rolled back.

One `repair_reject.csv` row is written, with `Repaired: converted PDF to N
TIFF(s) (extracted k, rendered m, <dpi>)`. It counts as a repair.

**Measured on `CDB260909-Test_batch`.** All 8 PDFs converted, and every output
screens as accepted. Composed documents (text with inset photos) render; the
one true scan PDF (2552×3300 full-page images) was extracted page for page.
The 107 MB, 14-page PDF converted in about 4 s.

CLI: `python -m cdash_digester.repair_media <file.pdf> pdf_to_tiffs`.

# Image preview (December 2026)

`gui/preview_window.PreviewWindow` shows an image file at full size, read-only.
It opens on a thumbnail double-click, the media table's context menu, or
**Media > Preview** (Space). PDFs are skipped. Arrow keys step through the
folder in thumbnail order; wheel zooms; F fits; 1 is 100% (one image pixel per
*physical* screen pixel, whatever the Windows display scaling).

- **No file locks.** A file is read into memory in one go and closed before
  decoding. `_set_busy` pauses the window (`set_paused`), so nothing is read
  while a worker may be renaming files.
- **One decode at a time**, on a background thread; stale results are dropped.
- **Reduced levels** (1/2, 1/4, ...) are kept with the full image because Qt
  skips pixels when drawing a large image small.
- **Rescans give rows new `media_id`s**, so `refresh` finds the file again by
  inode (which survives a rename), then by path (a repair replaces the file).

# PDF Archival Info (December 2026)

**Media > PDF Archival Info…** (one PDF selected; also the table's context menu
and a double-click on a PDF thumbnail) shows a pop-up built by `pdf_report.py`
from Poppler's `pdfinfo`, `pdffonts`, `pdfimages` and `pdfdetach`.

- **Informational only**: it never affects ready status, and it is not PDF/A
  validation. The profile comes from the prescreener (`cdash_media.format`) and
  is worded "claims PDF/A-2B".
- A tool that fails, or font output that cannot be parsed, is reported as "could
  not be checked", never as a clean result.
- Low resolution is raised under "Points to check" only for images covering at
  least half the page (below 290 ppi: Poppler rounds, so 300 can read as 296).
  The summary's lowest ppi ignores images under 1 square inch.
- Each image is described with its bit depth (`describe_color`), such as "8-bit
  spot color (256 shades of one ink: Black)". Poppler does not give ink names,
  so `_ink_names` reads them with `fitz`, best effort.
- **Packaging**: the `.spec` copies Poppler from the build machine's PATH into
  the app's `poppler/` folder with its COPYING files (GPL). `pdf_report._tool`
  uses that copy when frozen, and PATH otherwise.

CLI: `python -m cdash_digester.pdf_report <file.pdf>`.

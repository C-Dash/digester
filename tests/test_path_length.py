"""Media files whose full path is too long for Windows.

A file over constants.PATH_LEN_LIMIT is registered not ready with the
`Path Length` filename issue, and the scan logs one batch-level error telling
the user to move the batch somewhere shallower. Real 250-character paths are
awkward to build in a temp dir, so the tests lower the limit instead.
"""

from pathlib import Path

import pytest

from cdash_digester import constants
from cdash_digester.constants import PATH_LENGTH_NOTE, path_too_long
from cdash_digester.digester import Digester
from conftest import FakeValidator, make_tiff, place_props


# ------------------------------------------------------------ path_too_long

def test_path_too_long_measures_against_limit(tmp_path, monkeypatch):
    p = tmp_path / "x.tif"
    n = len(str(p.absolute()))
    monkeypatch.setattr(constants, "PATH_LEN_LIMIT", n + 1)
    assert path_too_long(p) == 0                      # fits
    monkeypatch.setattr(constants, "PATH_LEN_LIMIT", n)
    assert path_too_long(p) == 0                      # exactly at the limit
    monkeypatch.setattr(constants, "PATH_LEN_LIMIT", n - 7)
    assert path_too_long(p) == 7                      # over


def test_default_limit_leaves_room_for_repaired_folder():
    assert constants.PATH_LEN_LIMIT == 259 - len("repaired\\")


# ------------------------------------------------------------------ scanner

SHORT = "Main-0001p0001-VE-OP55.tif"                      # already canonical
# Also canonical, for a place with a longer name: a scan never renames it.
LONG = "Main_with_a_much_longer_name-0002p0001-VE-OP56.tif"


def _batch(make_batch, files, name="CDB260430-Test_batch"):
    root = make_batch(name)
    folder = root / "media" / "F1-Main-OF101"
    folder.mkdir(parents=True)
    for f in files:
        make_tiff(folder / f, "RGB")
    logs = []
    d = Digester(root, log=lambda msg, level="info", *a, **k:
                 logs.append((level, msg)))
    d.load_or_initialize()
    d._validator = FakeValidator(folders={101: "Main"},
                                 places={55: place_props("Main"),
                                         56: place_props("Main with a much longer name")})
    return d, folder, logs


def _limit_between(monkeypatch, folder, short, long):
    """Set the limit so `short` fits and `long` does not."""
    limit = len(str((folder / short).absolute()))
    assert len(str((folder / long).absolute())) > limit
    monkeypatch.setattr(constants, "PATH_LEN_LIMIT", limit)
    return limit


def _media(d):
    return {m.filename: m for m in d.db.get_media_for_folder(101)}


def _batch_errors(logs):
    return [m for lvl, m in logs if lvl == "error" and "Move the batch" in m]


def test_long_current_path_is_flagged_not_screened(make_batch, monkeypatch):
    d, folder, logs = _batch(make_batch, [SHORT, LONG])
    limit = _limit_between(monkeypatch, folder, SHORT, LONG)
    d.scan_batch()

    media = _media(d)
    long_row = media[LONG]                        # not renamed
    assert long_row.ready is False
    assert long_row.name_ready is False
    assert PATH_LENGTH_NOTE in long_row.filename_issues
    assert not long_row.format                    # not screened
    assert "Reject" not in (long_row.repair_issues or "")
    assert long_row.doc_item_id is not None       # doc_index still claimed
    assert (folder / LONG).exists()

    short_row = media[SHORT]                      # unaffected
    assert short_row.ready is True
    assert not short_row.filename_issues

    errors = _batch_errors(logs)
    assert len(errors) == 1
    excess = len(str((folder / LONG).absolute())) - limit
    assert "1 file(s)" in errors[0] and f"{excess} characters" in errors[0]
    d.close()


def test_long_rename_target_keeps_old_name(make_batch, monkeypatch):
    # A capture name that would grow when canonicalised.
    capture = "Main-1-VE-OP55.tif"
    d, folder, logs = _batch(make_batch, [capture])
    d._validator.places[55] = place_props("Main Place With a Long Name")
    target = "Main_Place_With_a_Long_Name-0001p0001-VE-OP55.tif"
    _limit_between(monkeypatch, folder, capture, target)
    d.scan_batch()

    row = _media(d)[capture]
    assert (folder / capture).exists() and not (folder / target).exists()
    assert row.ready is False and row.name_ready is False
    assert PATH_LENGTH_NOTE in row.filename_issues
    assert len(_batch_errors(logs)) == 1
    d.close()


def test_no_batch_error_when_paths_fit(make_batch):
    d, _, logs = _batch(make_batch, [SHORT, LONG])
    d.scan_batch()
    assert _batch_errors(logs) == []
    assert all(PATH_LENGTH_NOTE not in (m.filename_issues or "")
               for m in _media(d).values())
    d.close()


def test_rescan_folder_reports_too(make_batch, monkeypatch):
    d, folder, logs = _batch(make_batch, [SHORT, LONG])
    d.scan_batch()
    _limit_between(monkeypatch, folder, SHORT, LONG)
    logs.clear()
    d.rescan_folder(101)
    assert len(_batch_errors(logs)) == 1
    assert PATH_LENGTH_NOTE in _media(d)[LONG].filename_issues
    d.close()

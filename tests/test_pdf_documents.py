"""A document holds either one PDF or any number of images, never a mix.

A PDF is a paginated document already, so making it "page 3 of 5" nests one
pagination inside another. These tests pin the rule on both grouping paths —
the folder scan and Assign Metadata — and pin the page count a PDF document
reports, which the assignment path used to reset to 1.

Every other scan/assignment test builds .tif files only; these use conftest's
make_pdf, which produces a real multi-page PDF.
"""

import pytest

from cdash_digester.constants import PDF_SOLE_MEDIA_NOTE
from cdash_digester.digester import Digester
from conftest import FakeValidator, make_pdf, make_tiff, place_props


def _scan(make_batch, files, batch="CDB260430-Test_batch",
          folder="F1-Main-OF101"):
    """Scan one folder holding the given files.

    `files` maps a filename to the number of PDF pages, or to None for a TIFF.
    Returns the open Digester; the caller closes it.
    """
    root = make_batch(batch)
    media = root / "media" / folder
    media.mkdir(parents=True)
    for name, pdf_pages in files.items():
        if pdf_pages is None:
            make_tiff(media / name, "RGB", compression="tiff_lzw")
        else:
            make_pdf(media / name, pages=pdf_pages, part="2", conformance="B")

    d = Digester(root, log=lambda *a, **k: None)
    d.load_or_initialize()
    d._validator = FakeValidator(folders={101: "Main St Folder"},
                                 places={55: place_props("Main Place")})
    d.scan_batch()
    return d


def _by_suffix(digester, suffix):
    return [r for r in digester.db.get_media_for_folder(101)
            if r.filename.lower().endswith(suffix)]


# ------------------------------------------------------------- capture runs

def test_pdf_gets_own_document_and_leaves_the_run_open(make_batch):
    """A PDF mid-run takes its own document, and the images on either side of
    it stay pages of one document — the run survives the PDF."""
    d = _scan(make_batch, {
        "Main-1-OP55.tif": None,
        "Main-2.pdf":      3,
        "Main-3.tif":      None,
    })

    tifs = _by_suffix(d, ".tif")
    pdfs = _by_suffix(d, ".pdf")

    # The two images are pages 1 and 2 of the same document...
    assert len({r.doc_item_id for r in tifs}) == 1
    assert sorted(r.page_num for r in tifs) == [1, 2]
    # ...and the PDF is alone in a different one.
    assert pdfs[0].doc_item_id not in {r.doc_item_id for r in tifs}
    assert pdfs[0].page_num == 1
    assert len(d.db.get_docs_for_folder(101)) == 2
    d.close()


def test_capture_pdf_with_own_place_id_also_stands_alone(make_batch):
    """A PDF that carries -OP<id> opens no run either: the images keep
    grouping into the document that was already open for the slug."""
    d = _scan(make_batch, {
        "Main-1-OP55.tif": None,
        "Main-2-OP55.pdf": 2,
        "Main-3.tif":      None,
    })

    tifs = _by_suffix(d, ".tif")
    pdfs = _by_suffix(d, ".pdf")

    assert len({r.doc_item_id for r in tifs}) == 1     # not captured by the PDF
    assert len({r.doc_item_id for r in pdfs}) == 1
    assert pdfs[0].doc_item_id not in {r.doc_item_id for r in tifs}
    d.close()


def test_two_capture_pdfs_are_two_documents(make_batch):
    d = _scan(make_batch, {"Main-1-OP55.pdf": 2, "Main-2-OP55.pdf": 5})
    docs = d.db.get_docs_for_folder(101)
    assert len(docs) == 2
    assert all(r.page_num == 1 for r in _by_suffix(d, ".pdf"))
    d.close()


# ------------------------------------------------ indexed names are refused

@pytest.mark.parametrize("files, refused_suffix", [
    # A PDF whose name claims a document an image already holds...
    ({"Main-0001p0001-VE-OP55.tif": None,
      "Main-0001p0002-VE-OP55.pdf": 4}, ".pdf"),
    # ...and the mirror case: an image claiming a PDF's document.
    ({"Main-0001p0001-VE-OP55.pdf": 4,
      "Main-0001p0002-VE-OP55.tif": None}, ".tif"),
])
def test_indexed_name_sharing_a_pdfs_document_is_refused(
        make_batch, files, refused_suffix):
    """The check is symmetric: whichever file arrives second is registered
    with no document and the reason in filename_issues, exactly as the scanner
    already handles a doc_index that conflicts with another place slug."""
    d = _scan(make_batch, files)

    rows = d.db.get_media_for_folder(101)
    refused = next(r for r in rows if r.filename.lower().endswith(refused_suffix))
    kept    = next(r for r in rows if r is not refused)

    assert refused.doc_item_id is None
    assert refused.ready is False
    assert PDF_SOLE_MEDIA_NOTE in refused.filename_issues
    # The refused row still reports what the file is.
    assert refused.format
    # The file that got there first is untouched.
    assert kept.doc_item_id is not None
    assert len(d.db.get_docs_for_folder(101)) == 1
    d.close()


# ------------------------------------------------------- Assign Metadata

def test_assign_refuses_multi_page_with_a_pdf(make_batch):
    d = _scan(make_batch, {"Main-1-OP55.tif": None, "Main-2-OP55.pdf": 3})
    ids = [r.media_id for r in d.db.get_media_for_folder(101)]
    docs_before = len(d.db.get_docs_for_folder(101))

    assert d.assign_media_to_doc(ids, 55, "RF", is_multi_page=True) is False
    # Refused before anything was inserted.
    assert len(d.db.get_docs_for_folder(101)) == docs_before
    d.close()


def test_assign_allows_a_lone_pdf_as_one_document(make_batch):
    """One PDF in a document is what the rule asks for, not a violation."""
    d = _scan(make_batch, {"Main-1-OP55.pdf": 3})
    ids = [r.media_id for r in d.db.get_media_for_folder(101)]

    assert d.assign_media_to_doc(ids, 55, "RF", is_multi_page=True) is True
    d.close()


def test_assign_allows_a_mixed_selection_as_separate_documents(make_batch):
    """is_multi_page=False gives every file its own document, so a PDF in the
    selection breaks nothing."""
    d = _scan(make_batch, {"Main-1-OP55.tif": None, "Main-2-OP55.pdf": 3})
    ids = [r.media_id for r in d.db.get_media_for_folder(101)]

    assert d.assign_media_to_doc(ids, 55, "VE", is_multi_page=False) is True
    docs = {r.doc_item_id for r in d.db.get_media_for_folder(101)}
    assert len(docs) == 2
    d.close()


def test_pdf_media_ids_selects_only_pdfs(make_batch):
    d = _scan(make_batch, {"Main-1-OP55.tif": None, "Main-2-OP55.pdf": 3})
    rows = d.db.get_media_for_folder(101)
    pdf_id = next(r.media_id for r in rows if r.filename.endswith(".pdf"))

    assert d.pdf_media_ids([r.media_id for r in rows]) == [pdf_id]
    d.close()


# ------------------------------------------------------------- num_pages

def test_pdf_document_reports_the_pdfs_own_page_count(make_batch):
    """The PDF's page count reaches cdash_doc.num_pages on the scan, and — the
    regression — survives an assignment. renumber_doc_pages used to overwrite
    num_pages with the media-row count, resetting a 12-page PDF to 1."""
    d = _scan(make_batch, {"Main-1-OP55.pdf": 12})
    row = d.db.get_media_for_folder(101)[0]
    assert row.pdf_pages == 12
    assert d.db.get_doc(row.doc_item_id).num_pages == 12

    assert d.assign_media_to_doc([row.media_id], 55, "RF",
                                 is_multi_page=True) is True
    assigned = d.db.get_media_for_folder(101)[0]
    assert d.db.get_doc(assigned.doc_item_id).num_pages == 12
    d.close()


def test_image_document_still_counts_media_rows(make_batch):
    """A document of images is unaffected: its page count is a sum of 1s."""
    d = _scan(make_batch, {"Main-1-OP55.tif": None, "Main-2.tif": None})
    rows = d.db.get_media_for_folder(101)
    assert d.db.get_doc(rows[0].doc_item_id).num_pages == 2

    assert d.assign_media_to_doc([r.media_id for r in rows], 55, "VE",
                                 is_multi_page=True) is True
    reloaded = d.db.get_media_for_folder(101)
    assert d.db.get_doc(reloaded[0].doc_item_id).num_pages == 2
    d.close()

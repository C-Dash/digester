"""PDF to TIFFs (repair_media.pdf_to_tiffs + PdfToTiffsService).

Fixture PDFs are built with PyMuPDF so each extract-vs-render rule is driven
by a real page, not a mock: a vector page must render, a single full-page
scan must come out at its own pixel size, and anything the raw image stream
would get wrong must fall back to rendering.
"""

import csv
import io

import fitz
import pytest
from PIL import Image, ImageDraw

from cdash_digester import prescreener
from cdash_digester.digester import Digester
from cdash_digester.repair_media import (
    PDF_TIFF_MAX_PIXELS, _pdf_tiff_names, pdf_to_tiffs,
)
from conftest import FakeValidator, make_tiff, place_props

LETTER = (612, 792)
READY = "Main-0001p0001-VE-OP55.pdf"   # a ready name: converts


def _scan_png(w, h, mode="L"):
    """A 'scan' with a dark block top-left, so orientation is checkable."""
    white = 255 if mode == "L" else (255, 255, 255)
    dark = 0 if mode == "L" else (180, 20, 20)
    im = Image.new(mode, (w, h), white)
    ImageDraw.Draw(im).rectangle((0, 0, w // 3, h // 8), fill=dark)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def _pdf(path, pages):
    """pages: list of callables page -> None, each given a fresh page.
    A callable may carry .size = (w, h) in points (default letter)."""
    doc = fitz.open()
    for build in pages:
        w, h = getattr(build, "size", LETTER)
        build(doc.new_page(width=w, height=h))
    doc.save(str(path))
    doc.close()
    return path


def _sized(fn, w, h):
    def build(page):
        fn(page)
    build.size = (w, h)
    return build


def _text_page(page):
    page.insert_text((72, 72), "Vector text")
    page.draw_rect(fitz.Rect(100, 100, 300, 300), color=(1, 0, 0))


def _scan_page(w=1836, h=2376, mode="L", ocr=True):
    # 1836x2376 has letter's aspect ratio, so the image fills the page.
    def build(page):
        page.insert_image(page.rect, stream=_scan_png(w, h, mode))
        if ocr:
            page.insert_text((72, 72), "invisible OCR", render_mode=3)
    return build


def _open(path):
    im = Image.open(path)
    im.load()
    return im


# ------------------------------------------------------------- pixel size

def test_vector_pages_render_at_300_dpi_in_their_own_orientation(tmp_path):
    pdf = _pdf(tmp_path / "Main-0027p0001-VE-OP55.pdf",
               [_text_page, _sized(_text_page, 792, 612)])
    ok, msg, paths = pdf_to_tiffs(pdf)
    assert ok, msg
    portrait, landscape = (_open(p) for p in paths)
    assert portrait.size == (2550, 3300)
    assert landscape.size == (3300, 2550)
    for im in (portrait, landscape):
        assert round(im.info["dpi"][0]) == 300
        assert im.info["compression"] == "tiff_lzw"
    assert "rendered 2" in msg


def test_tabloid_keeps_300_dpi_and_larger_sheets_are_capped(tmp_path):
    pdf = _pdf(tmp_path / READY, [_sized(_text_page, 11 * 72, 17 * 72),
                                    _sized(_text_page, 24 * 72, 36 * 72)])
    ok, msg, (tabloid, drawing) = pdf_to_tiffs(pdf)
    assert ok, msg
    assert _open(tabloid).size == (3300, 5100)
    big = _open(drawing)
    assert big.width * big.height <= PDF_TIFF_MAX_PIXELS
    assert big.width * big.height > 0.98 * PDF_TIFF_MAX_PIXELS
    assert round(big.info["dpi"][0]) < 300


# ------------------------------------------------------- extract vs render

def test_full_page_scan_is_extracted_at_native_resolution(tmp_path):
    pdf = _pdf(tmp_path / READY, [_scan_page()])
    ok, msg, (path,) = pdf_to_tiffs(pdf)
    assert ok, msg
    im = _open(path)
    assert im.size == (1836, 2376)          # not resampled to 2550x3300
    assert im.mode == "L"
    assert round(im.info["dpi"][0]) == 216  # 1836 px over 8.5 in
    assert "extracted 1" in msg


def test_extracted_scan_over_20mp_is_downsampled(tmp_path):
    pdf = _pdf(tmp_path / READY, [_scan_page(5100, 6600, ocr=False)])
    ok, msg, (path,) = pdf_to_tiffs(pdf)
    assert ok, msg
    im = _open(path)
    assert "extracted 1" in msg
    assert im.width * im.height <= PDF_TIFF_MAX_PIXELS
    assert abs(im.width / im.height - 5100 / 6600) < 0.01


def test_colour_scan_is_extracted_as_rgb(tmp_path):
    pdf = _pdf(tmp_path / READY, [_scan_page(mode="RGB")])
    ok, msg, (path,) = pdf_to_tiffs(pdf)
    assert ok and "extracted 1" in msg
    assert _open(path).mode == "RGB"


def test_rotated_scan_page_is_extracted_upright_as_displayed(tmp_path):
    def build(page):
        _scan_page()(page)
        page.set_rotation(90)
    pdf = _pdf(tmp_path / READY, [build])
    ok, msg, (path,) = pdf_to_tiffs(pdf)
    assert ok and "extracted 1" in msg
    im = _open(path)
    assert im.size == (2376, 1836)
    # /Rotate 90 is clockwise: the dark top-left block ends up top-right.
    assert im.getpixel((im.width - 5, 5)) < 64
    assert im.getpixel((5, 5)) > 192


def test_scan_with_a_drawing_on_top_is_rendered(tmp_path):
    def build(page):
        _scan_page()(page)
        page.draw_line((0, 0), (600, 700))
    ok, msg, (path,) = pdf_to_tiffs(_pdf(tmp_path / READY, [build]))
    assert ok and "rendered 1" in msg
    assert _open(path).size == (2550, 3300)


def test_scan_with_visible_text_is_rendered(tmp_path):
    def build(page):
        _scan_page(ocr=False)(page)
        page.insert_text((72, 72), "visible caption")
    ok, msg, _ = pdf_to_tiffs(_pdf(tmp_path / READY, [build]))
    assert ok and "rendered 1" in msg


def test_inverted_decode_array_is_extracted_as_displayed(tmp_path):
    """A /Decode [1 0] image displays inverted; the extracted TIFF must match
    the display, not the raw stream."""
    pdf = _pdf(tmp_path / READY, [_scan_page(ocr=False)])
    doc = fitz.open(str(pdf))
    xref = doc[0].get_images()[0][0]
    doc.xref_set_key(xref, "Decode", "[1 0]")
    doc.save(str(tmp_path / "Inv-0001p0001-VE-OP55.pdf"))
    doc.close()
    ok, msg, (path,) = pdf_to_tiffs(tmp_path / "Inv-0001p0001-VE-OP55.pdf")
    assert ok, msg
    im = _open(path)
    assert im.getpixel((5, 5)) > 192        # dark block displays white
    assert im.getpixel((im.width - 5, im.height - 5)) < 64


def test_extraction_that_disagrees_with_the_render_falls_back(
        tmp_path, monkeypatch):
    """The safety net: when the extracted pixels don't match a render of the
    same area, the page is rendered instead. Forced here by a threshold no
    comparison can meet."""
    from cdash_digester import repair_media
    monkeypatch.setattr(repair_media, "_PDF_TIFF_MAX_EXTRACT_DIFF", -1.0)
    ok, msg, (path,) = pdf_to_tiffs(_pdf(tmp_path / READY, [_scan_page()]))
    assert ok and "rendered 1" in msg
    assert _open(path).size == (2550, 3300)


def test_neutral_render_is_stored_as_grayscale(tmp_path):
    def build(page):
        page.insert_text((72, 72), "black text only")
    ok, _, (path,) = pdf_to_tiffs(_pdf(tmp_path / READY, [build]))
    assert _open(path).mode == "L"


# ------------------------------------------------------------------ naming

def test_canonical_stem_keeps_the_document_and_numbers_the_pages(tmp_path):
    names = _pdf_tiff_names(tmp_path / "Main_St-0027p0001-VE-OP55.pdf", 3)
    assert names == ["Main_St-0027p0001-VE-OP55.tif",
                     "Main_St-0027p0002-VE-OP55.tif",
                     "Main_St-0027p0003-VE-OP55.tif"]


@pytest.mark.parametrize("stem", [
    "images_in_pdf-VE-OP43287",     # the real case: tokens but no doc index
    "Main-0004p0001-OP55",          # indexed, but no doc type
    "Main-0004p0001-VE",            # indexed, but no place
    "Main-3-OP55",                  # capture name
    "scan",
])
def test_pdf_whose_name_is_not_ready_is_refused_untouched(tmp_path, stem):
    pdf = _pdf(tmp_path / f"{stem}.pdf", [_text_page, _text_page])
    before = _snapshot(tmp_path)
    ok, msg, paths = pdf_to_tiffs(pdf)
    assert not ok and "not ready" in msg and paths == []
    assert _snapshot(tmp_path) == before
    with pytest.raises(ValueError):
        _pdf_tiff_names(pdf, 2)


# --------------------------------------------------------- commit / refuse

def test_commit_moves_pdf_to_repaired_and_logs_one_row(tmp_path):
    folder = tmp_path / "F1-Main-OF101"
    folder.mkdir()
    catalog = tmp_path / "catalog"
    catalog.mkdir()
    pdf = _pdf(folder / "Main-0027p0001-VE-OP55.pdf", [_text_page, _text_page])
    ok, msg, paths = pdf_to_tiffs(pdf, catalog_path=catalog,
                                  repair_issues="Reject",
                                  format_issues="Non-archival PDF")
    assert ok, msg
    assert not pdf.exists()
    assert (folder / "repaired" / pdf.name).exists()
    assert [p.name for p in (folder / "repaired").iterdir()] == [pdf.name]
    assert sorted(p.name for p in folder.iterdir() if p.is_file()) == [
        p.name for p in paths]
    with open(catalog / "repair_reject.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1
    assert rows[0]["Filename"] == pdf.name
    assert rows[0]["Repair_Action"].startswith("Repaired: converted PDF to 2")
    assert rows[0]["Format_Issues"] == "Non-archival PDF"


def test_long_names_convert_when_only_the_final_paths_fit(tmp_path):
    # Regression: pages were staged under their final names one folder deeper,
    # so a final path that fit under Windows' 260-character limit could still
    # fail in staging ("No such file or directory").
    folder = tmp_path / "F5-Long_Folder-OF43083"
    folder.mkdir()
    stem_room = 250 - len(str(folder)) - len("-0072p0001-VE-OP43287.tif") - 1
    assert stem_room > 20, "tmp_path too long for this test"
    stem = ("S" * stem_room) + "-0072p0001-VE-OP43287"
    pdf = _pdf(folder / f"{stem}.pdf", [_text_page, _text_page])
    assert len(str(folder / "repaired" / ".pdf_to_tiffs_tmp" / f"{stem}.tif")) > 260
    ok, msg, paths = pdf_to_tiffs(pdf)
    assert ok, msg
    assert [p.name for p in paths] == [
        ("S" * stem_room) + "-0072p0001-VE-OP43287.tif",
        ("S" * stem_room) + "-0072p0002-VE-OP43287.tif"]
    assert [p.name for p in (folder / "repaired").iterdir()] == [pdf.name]


def test_every_output_passes_screening(tmp_path):
    pdf = _pdf(tmp_path / READY, [_text_page, _scan_page(),
                                    _scan_page(mode="RGB")])
    ok, _, paths = pdf_to_tiffs(pdf)
    assert ok
    for p in paths:
        accepted, props = prescreener.screen_file(p)
        assert accepted, (p.name, props.get("format_issues"))


def _snapshot(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes()
            for p in folder.rglob("*") if p.is_file()}


def test_existing_target_refuses_and_leaves_folder_untouched(tmp_path):
    pdf = _pdf(tmp_path / "Main-0027p0001-VE-OP55.pdf", [_text_page, _text_page])
    make_tiff(tmp_path / "Main-0027p0002-VE-OP55.tif")
    before = _snapshot(tmp_path)
    ok, msg, paths = pdf_to_tiffs(pdf)
    assert not ok and "already exist" in msg and paths == []
    assert _snapshot(tmp_path) == before


def test_unreadable_pdf_refuses_and_leaves_folder_untouched(tmp_path):
    bad = tmp_path / READY
    bad.write_bytes(b"not a pdf at all")
    before = _snapshot(tmp_path)
    ok, msg, _ = pdf_to_tiffs(bad)
    assert not ok and "Cannot open PDF" in msg
    assert _snapshot(tmp_path) == before


def test_non_pdf_is_refused(tmp_path):
    tif = make_tiff(tmp_path / "a.tif")
    ok, msg, _ = pdf_to_tiffs(tif)
    assert not ok and "PDF files only" in msg


# ------------------------------------------------------ service + rescan

def _open_batch(make_batch, build):
    root = make_batch("CDB260430-Test_batch")
    folder = root / "media" / "F1-Main-OF101"
    folder.mkdir(parents=True)
    build(folder)
    d = Digester(root, log=lambda *a, **k: None)
    d.load_or_initialize()
    d._validator = FakeValidator(folders={101: "Main St Folder"},
                                 places={55: place_props("Main Place")})
    d.scan_batch()
    return d, folder


def test_converted_reject_pdf_becomes_one_image_document(make_batch):
    d, _ = _open_batch(make_batch, lambda f: _pdf(
        f / "Main-0003p0001-VE-OP55.pdf", [_text_page, _text_page, _text_page]))
    (pdf_row,) = d.db.get_media_for_folder(101)
    assert pdf_row.repair_issues == "Reject"          # plain, non-PDF/A
    doc_before = d.db.get_doc(pdf_row.doc_item_id)

    assert d.pdf_convertible_media_ids([pdf_row.media_id]) == [pdf_row.media_id]
    d.convert_pdfs_to_tiffs([pdf_row.media_id])

    rows = d.db.get_media_for_folder(101)
    assert [r.filename for r in rows] == [
        f"Main_Place-0003p000{n}-VE-OP55.tif" for n in (1, 2, 3)]
    assert len({r.doc_item_id for r in rows}) == 1
    doc = d.db.get_doc(rows[0].doc_item_id)
    assert doc.num_pages == 3
    assert doc.batch_doc_id == doc_before.batch_doc_id
    assert all(r.ready and r.name_ready for r in rows)
    # The scan canonicalizes the folder name, so locate it from the DB.
    media_dir = (d.batch_path / rows[0].filepath).parent
    assert (media_dir / "repaired" / pdf_row.filename).exists()
    d.close()


def test_convertible_ids_are_only_pdfs(make_batch):
    def build(f):
        make_tiff(f / "Main-0001p0001-VE-OP55.tif", compression="tiff_lzw")
        _pdf(f / "Main-0002p0001-VE-OP55.pdf", [_text_page])
    d, _ = _open_batch(make_batch, build)
    rows = d.db.get_media_for_folder(101)
    pdf_id = next(r.media_id for r in rows if r.filename.endswith(".pdf"))
    assert d.pdf_convertible_media_ids([r.media_id for r in rows]) == [pdf_id]
    d.close()


def test_pdf_with_a_not_ready_name_is_not_convertible(make_batch):
    d, _ = _open_batch(make_batch, lambda f: _pdf(
        f / "images_in_pdf-VE-OP55.pdf", [_text_page, _text_page]))
    (row,) = d.db.get_media_for_folder(101)
    assert not row.name_ready
    assert d.pdf_convertible_media_ids([row.media_id]) == []
    d.convert_pdfs_to_tiffs([row.media_id])        # refused, not converted
    (after,) = d.db.get_media_for_folder(101)
    assert after.filename == row.filename
    assert (d.batch_path / after.filepath).exists()
    d.close()

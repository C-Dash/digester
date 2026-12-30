"""PDF Archival Info: parsing Poppler's output, the report, and the pop-up."""

import shutil

import fitz
import pytest
from PySide6.QtWidgets import QApplication

from cdash_digester import pdf_report
from cdash_digester.digester import Digester
from cdash_digester.gui.dialogs import PdfReportDialog
from cdash_digester.gui.main_window import MainWindow
from cdash_digester.pdf_report import (
    PdfImage, PdfReport, PopplerNotFound, build_report, describe_color,
    parse_fonts, parse_images, parse_inks,
)
from conftest import FakeValidator, make_pdf, make_tiff, place_props

needs_poppler = pytest.mark.skipif(
    not all(map(shutil.which, ("pdfinfo", "pdffonts", "pdfimages", "pdfdetach"))),
    reason="Poppler is not on PATH")

_FONTS = """\
name                                 type              encoding         emb sub uni object ID
------------------------------------ ----------------- ---------------- --- --- --- ---------
T1                                   Type 3            Custom           yes no  no       4  0
AAAAAA+A-Very-Long-Font-Name-That-Overflows-Its-Column CID Type 0C (OT) Identity-H yes yes yes 9  0
Arial Narrow                         TrueType          WinAnsi          no  no  no  [none]
"""

_IMAGES = """\
page   num  type   width height color comp bpc  enc interp  object ID x-ppi y-ppi size ratio
--------------------------------------------------------------------------------------------
   1     0 image    2550  3300  gray    1   1  ccitt  no         5  0   300   301  608B  43%
   1     1 smask    2550  3300  gray    1   8  image  no         6  0   300   300  281B  50%
   2     2 image     640   481  icc     3   8  jpeg   no   [inline]     98    99 83.3K 9.2%
"""


def test_parse_fonts():
    fonts = parse_fonts(_FONTS)
    assert [(f.type, f.embedded, f.unicode) for f in fonts] == [
        ("Type 3", True, False), ("CID Type 0C (OT)", True, True),
        ("TrueType", False, False)]
    assert fonts[1].name.endswith("Overflows-Its-Column")
    assert fonts[2].name == "Arial Narrow"


def test_parse_images_skips_masks_and_reads_inline_images():
    images = parse_images(_IMAGES)
    assert [(i.page, i.ppi, i.encoding) for i in images] == [
        (1, 300, "ccitt"), (2, 98, "jpeg")]
    assert [(i.channels, i.bits, i.xref) for i in images] == [(1, 1, 5), (3, 8, 0)]


@pytest.mark.parametrize("color, channels, bits, inks, expected", [
    ("gray", 1, 1, None, "1-bit black and white (no grays)"),
    ("gray", 1, 8, None, "8-bit grayscale (256 shades)"),
    ("rgb", 3, 8, None,
     "24-bit RGB color (3 channels × 8 bits), no ICC color profile"),
    ("icc", 3, 8, None,
     "24-bit color (3 channels × 8 bits), with an ICC color profile"),
    ("icc", 1, 8, None, "8-bit grayscale (256 shades), with an ICC color profile"),
    ("index", 1, 4, None, "4-bit indexed color (a palette of up to 16 colors)"),
    ("sep", 1, 8, ["Black"], "8-bit spot color (256 shades of one ink: Black)"),
    ("sep", 1, 1, None, "1-bit spot color (one ink, on or off)"),
    ("devn", 2, 8, ["Cyan", "Gold"], "spot colors (2 inks, 8 bits each: Cyan, Gold)"),
    ("gray", 0, 0, None, "grayscale"),
    ("-", 0, 0, None, "color of an unrecognized type"),
])
def test_describe_color(color, channels, bits, inks, expected):
    image = PdfImage(1, 10, 10, color, "image", 300, 300, channels, bits)
    assert describe_color(image, inks) == expected


@pytest.mark.parametrize("source, names", [
    ("[ /Separation /Black 7 0 R 10 0 R ]", ["Black"]),
    ("[/Separation/PANTONE#20185#20C/DeviceCMYK 9 0 R]", ["PANTONE 185 C"]),
    ("[ /DeviceN [ /Cyan /Gold ] /DeviceCMYK 9 0 R ]", ["Cyan", "Gold"]),
    ("/DeviceGray", []),
])
def test_parse_inks(source, names):
    assert parse_inks(source) == names


def _fake_run(outputs):
    def run(name, *args, **kw):
        out = outputs.get(name, "")
        return (None, ["it broke"]) if out is None else (out, [])
    return run


_INFO = ("Pages:           2\nEncrypted:       no\nJavaScript:      no\n"
         "Page    1 size:  612 x 792 pts (letter)\n"
         "Page    2 size:  612 x 792 pts (letter)\nFile size:       1048576 bytes\n")


def test_report_lists_unembedded_fonts(monkeypatch):
    monkeypatch.setattr(pdf_report, "_run", _fake_run(
        {"pdfinfo": _INFO, "pdffonts": _FONTS, "pdfimages": _IMAGES,
         "pdfdetach": "0 embedded files\n"}))
    report = build_report("x.pdf", "PDF/A-2B")
    assert "claims PDF/A-2B" in report.summary
    assert "1 of 3 fonts not embedded" in report.summary
    assert "lowest image resolution 98 ppi (page 2)" in report.summary
    (concern,) = report.concerns       # the small 98 ppi image is not one
    assert "Arial Narrow" in concern


@pytest.mark.parametrize("fonts", [None, "head\n----\nunrecognisable line\n"])
def test_a_failed_check_is_never_reported_as_clean(monkeypatch, fonts):
    monkeypatch.setattr(pdf_report, "_run", _fake_run(
        {"pdfinfo": _INFO, "pdffonts": fonts, "pdfimages": None,
         "pdfdetach": None}))
    report = build_report("x.pdf")
    assert not any("fonts" in s for s in report.summary)
    assert len(report.concerns) == 3
    assert all("could not be checked" in c for c in report.concerns)


def test_missing_poppler_explains_itself(monkeypatch, tmp_path):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(PopplerNotFound, match="Install Poppler"):
        build_report(tmp_path / "x.pdf")


# ------------------------------------------------------------ real Poppler

def _page_image(path, px):
    """A letter page filled by one px-wide image."""
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, px, px * 792 // 612))
    pix.clear_with(128)
    page.insert_image(page.rect, pixmap=pix)
    return doc


@needs_poppler
def test_low_resolution_full_page_scan_and_attachment(tmp_path):
    p = tmp_path / "Café scan.pdf"          # non-ASCII, with a space
    doc = _page_image(p, 850)               # 100 ppi
    doc.embfile_add("notes.txt", b"hi")
    doc.save(p)
    report = build_report(p, "PDF")
    text = report.to_text()
    assert "no PDF/A claim" in text and "below 300 ppi (lowest 100) on page 1" in text
    assert "1 attached file" in text and "notes.txt" in text
    assert "images only" in text


@needs_poppler
def test_300_ppi_scan_raises_nothing(tmp_path):
    p = tmp_path / "a.pdf"
    _page_image(p, 2550).save(p)
    assert build_report(p).concerns == []


@needs_poppler
def test_spot_color_image_names_its_ink(tmp_path):
    p = tmp_path / "a.pdf"
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    pix = fitz.Pixmap(fitz.csGRAY, fitz.IRect(0, 0, 2550, 3300))
    pix.clear_with(128)
    xref = page.insert_image(page.rect, pixmap=pix)
    doc.xref_set_key(xref, "ColorSpace",
                     "[/Separation/PANTONE#20185#20C/DeviceGray"
                     "<</FunctionType 2/Domain[0 1]/C0[1]/C1[0]/N 1>>]")
    doc.save(p)
    assert ("8-bit spot color (256 shades of one ink: PANTONE 185 C)"
            in build_report(p).to_text())


@needs_poppler
def test_unembedded_font_from_a_real_file(tmp_path):
    p = tmp_path / "a.pdf"
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "hello", fontname="helv")
    doc.save(p)
    assert "Helvetica" in build_report(p).concerns[0]


@needs_poppler
@pytest.mark.parametrize("password", [False, True])
def test_unreadable_files(tmp_path, password):
    p = tmp_path / "a.pdf"
    if password:
        doc = fitz.open()
        doc.new_page()
        doc.save(p, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="x", owner_pw="y")
    else:
        p.write_bytes(b"junk")
    report = build_report(p)
    assert report.summary == ["Poppler could not read this file"]
    assert report.concerns


# --------------------------------------------------------------------- GUI

def test_dialog_escapes_file_text_and_copies(qtbot):
    report = PdfReport("a.pdf", ["1 page"], [], [("Document", ["Title: <b>x</b>"])])
    dlg = PdfReportDialog(report)
    qtbot.addWidget(dlg)
    assert "<b>x</b>" in dlg._body.toPlainText()
    dlg._copy()
    assert QApplication.clipboard().text() == report.to_text()


@needs_poppler
def test_main_window_shows_the_report(qtbot, make_batch):
    root = make_batch("CDB260430-Test_batch")
    folder = root / "media" / "F1-Main-OF101"
    folder.mkdir(parents=True)
    make_pdf(folder / "Main-0001p0001-VE-OP55.pdf")
    make_tiff(folder / "Main-0002p0001-VE-OP55.tif")
    d = Digester(root, log=lambda *a, **k: None)
    d.load_or_initialize()
    d._validator = FakeValidator(folders={101: "Main"},
                                 places={55: place_props("Main")})
    d.scan_batch()
    win = MainWindow()
    qtbot.addWidget(win)
    win.digester, win.batch_root = d, d.batch_path
    win._on_folder_selected(d.get_folder(101))

    pdf = next(r.media_id for r in win._rows if r.filename.endswith(".pdf"))
    win.media_table.selectAll()
    assert not win._act_pdf_info.isEnabled()         # one PDF only
    win.media_table.clearSelection()
    win.media_table.selectRow(win.media_table._model.row_for_media_id(pdf))
    assert win._act_pdf_info.isEnabled()

    win._act_pdf_info.trigger()
    qtbot.waitUntil(lambda: bool(win.findChildren(PdfReportDialog)))
    qtbot.waitUntil(lambda: win._act_pdf_info.isEnabled())
    dlg = win.findChildren(PdfReportDialog)[0]
    assert "1 page" in dlg._report.summary
    dlg.close()
    win._worker.wait()
    d.close()

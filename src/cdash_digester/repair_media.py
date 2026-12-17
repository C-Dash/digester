"""
CDASH Repair Media Module
- Takes a media file path and a list of issues as arguments.
- If the repair succeeds, the original file is backed up to a "repaired"
  subfolder inside the file's own media folder, and the repaired image is
  saved back over the original filepath (overwriting it). If the repair is
  refused or reverted, the original file is left completely untouched —
  nothing is backed up or deleted.
- Any PIL re-save carries the source image's EXIF forward (general practice,
  not rotation-specific) so metadata isn't silently dropped by a repair.

Issues and Remedies
- flatten      -> drop the alpha/16-bit channel (RGBA/LA/I;16) to a clean mode
- compress_lzw -> re-save with LZW compression
- check_mbs    -> after flatten/compress_lzw, re-check size against the
                  prescreener's file-size limit; only commit the repair if
                  it now fits, otherwise leave the file untouched
- reject       -> not repairable; refused with a message pointing at the
                  separate Reject action (services/reject.py), which is the
                  only thing that moves/removes the file

Rotation (Media > Rotate CW / Rotate CCW, see rotate_file()) is a separate,
user-initiated action, not driven by repair_issues:
- JPEG: metadata-only — rewrite the EXIF Orientation tag via ExifTool, no
  pixel re-encode. JPEG orientation is broadly honored downstream (and this
  app's own thumbnail pane already reads it via ImageOps.exif_transpose()),
  and JPEGs never carry repairable repair_issues in this codebase, so there's
  never anything to combine with.
- TIFF: physically bake the rotation into pixels — TIFF orientation-tag
  support is too inconsistent downstream to rely on. Any pending pixel-level
  repair_issues (Flatten/Compress LZW/Check MBs) are folded into the same
  pass. Any existing orientation tag (native TIFF tag 274 or EXIF) is reset
  to 1 (Normal) afterward — TIFF orientation tags are never trusted, read or
  written, for anything other than clearing them.
"""

import argparse
import csv
import io
import math
import shutil
import sys
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

from PIL import Image

from . import prescreener
from .constants import (
    CHECK_MBS_TOKEN, COMPRESS_LZW_TOKEN, FLATTEN_TOKEN,
    MULTIFRAME_TIFF_TOKEN, REJECT_TOKEN, UNSUPPORTED_COMPRESSION_TOKEN,
    normalize_repair_issue,
)
from .models import REPAIR_ISSUE_SEP
from .naming import DOC_INDEX_DELIM, parse_media_name
from .exiftool_util import read_tags, write_orientation

# repair_reject.csv column headers and the Repair_Action values that carry
# meaning to readers of the log. The file is a shared log for repairs, repair
# refusals, rotations and reject moves, so counting rows is NOT the same as
# counting rejects — Digester._read_repair_reject_csv_counts() matches against
# these constants. Keep producers and consumers on them rather than on
# repeated string literals.
# Format_Issues is appended last on purpose. Digester's counts read this file
# with DictReader, so if a header migration ever failed, Repair_Action staying
# at its original position keeps the reject/repaired counts correct.
REPAIR_REJECT_COLUMNS = [
    "MediaFolder", "Filename", "Repair_Issues", "Repair_Action", "Format_Issues",
]
REPAIR_REJECT_ACTION_REJECTED = "Rejected"
REPAIR_REJECT_ACTION_REPAIRED_PREFIX = "Repaired: "

# JPEG rotation: composition tables for "current EXIF Orientation value, plus
# one more 90° turn -> new Orientation value". Empirically derived and
# round-trip verified against Pillow's own ImageOps.exif_transpose() table
# (see tests/test_repair_media.py) rather than worked out by hand — this
# composition is exactly the kind of thing that's easy to get subtly wrong,
# especially for the four mirrored states (2/4/5/7).
_ORIENTATION_ROTATE_CW  = {1: 6, 2: 7, 3: 8, 4: 5, 5: 2, 6: 3, 7: 4, 8: 1}
_ORIENTATION_ROTATE_CCW = {1: 8, 2: 5, 3: 6, 4: 7, 5: 4, 6: 1, 7: 2, 8: 3}

# TIFF EXIF carryover: purely descriptive IFD0 tags only, verified safe to
# copy into a freshly-written TIFF via tiffinfo=. Deliberately excludes
# structural/raster tags (StripOffsets, Compression, BitsPerSample, ...)
# that describe the *original* file's exact byte layout and would corrupt a
# newly-encoded file if copied over verbatim.
_SAFE_TIFF_METADATA_TAGS = {
    270,    # ImageDescription
    271,    # Make
    272,    # Model
    305,    # Software
    306,    # DateTime
    315,    # Artist
    33432,  # Copyright
}


# Canonical normalization lives in constants.py, beside the code vocabulary it
# has to agree with. Kept as a module name because this module's own tests and
# call sites already use it.
_normalize_issue = normalize_repair_issue


def parse_repair_issues(issues: str | Iterable[str] | None) -> List[str]:
    """Normalize repair issue codes **for matching**: lowercased, hyphens to
    underscores, deduped. Accepts a stored string or an iterable.

    This is what makes `"reject" in parse_repair_issues(row.repair_issues)`
    work regardless of how the code was spelled. It is deliberately lossy, so
    it is not the way to read a stored value back for display or re-storage —
    use models.split_repair_issues for that.
    """
    if not issues:
        return []
    if isinstance(issues, str):
        raw_issues = issues.split(REPAIR_ISSUE_SEP.strip())
    else:
        raw_issues = issues

    parsed: List[str] = []
    for issue in raw_issues:
        normalized = _normalize_issue(str(issue))
        if normalized and normalized not in parsed:
            parsed.append(normalized)
    return parsed


def _migrate_repair_reject_header(csv_path: Path):
    """Bring a log written by an older column set up to REPAIR_REJECT_COLUMNS.

    Batches carry their repair_reject.csv forward, so appending a new column
    would otherwise leave rows wider than the header they sit under. Rows are
    re-read by name and rewritten under the current header, with "" for
    columns that did not exist, so the mapping survives regardless of where
    the new column sits.
    """
    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames == REPAIR_REJECT_COLUMNS:
            return
        rows = list(reader)

    tmp = csv_path.with_suffix(".csv.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=REPAIR_REJECT_COLUMNS,
                           extrasaction="ignore")
        w.writeheader()
        for row in rows:
            w.writerow({c: (row.get(c) or "") for c in REPAIR_REJECT_COLUMNS})
    tmp.replace(csv_path)   # atomic, so a failure cannot truncate the log


def _append_repair_reject_csv(
    catalog_path: Path, filepath: Path, issues: List[str], action: str,
    format_issues: str = "",
) -> str:
    """Append one row to catalog/repair_reject.csv — the shared log for both
    repair attempts/refusals (repair_file) and reject moves (RejectService).

    format_issues is the media row's recorded format problems, carried through
    so the log says *why* a file needed attention, not just what was done to
    it. Callers without a DB row (the CLI) pass nothing.

    Returns a warning string on failure.
    """
    if catalog_path is None:
        return ""
    try:
        csv_path = catalog_path / "repair_reject.csv"
        write_header = not csv_path.exists()
        if not write_header:
            _migrate_repair_reject_header(csv_path)
        with open(csv_path, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if write_header:
                w.writerow(REPAIR_REJECT_COLUMNS)
            w.writerow([
                filepath.parent.name,
                filepath.name,
                "|".join(issues),
                action,
                format_issues or "",
            ])
        return ""
    except Exception as exc:
        return f" [repair_reject.csv write failed: {exc}]"


def _get_exif_orientation(filepath: Path):
    """Return numeric EXIF Orientation via ExifTool, or None on failure.

    ExifTool's flat -json output only group-prefixes a tag (e.g.
    "EXIF:Orientation") when it needs to disambiguate a same-named tag from
    another group (e.g. XMP) in that particular file — otherwise it reports
    the bare tag name. Both forms have to be checked.
    """
    tags = read_tags(filepath)
    return tags.get("EXIF:Orientation", tags.get("Orientation"))


def repair_file(
    filepath: Path,
    issues: List[str],
    catalog_path: Path = None,
    format_issues: str = "",
) -> Tuple[bool, str]:
    """Apply repairs to filepath for the given issue codes.

    The original is backed up to <filepath.parent>/repaired/ and the repaired
    image written back over filepath, but only once every check has passed —
    a Reject-flagged file or a Check MBs repair that's still oversized after
    compression leaves the original completely untouched. If catalog_path is
    provided, appends an entry to catalog_path/repair_reject.csv either way.
    Returns (success, message).
    """
    issues = parse_repair_issues(issues)
    if not issues:
        return True, "No issues to repair"

    if REJECT_TOKEN in issues or MULTIFRAME_TIFF_TOKEN in issues:
        msg = ("Cannot repair — file is flagged Reject. Use the Reject "
               "action to move it out of the batch.")
        return False, msg + _append_repair_reject_csv(catalog_path, filepath, issues, msg,
                                                  format_issues)

    return _apply_pixel_repairs_and_commit(filepath, issues, catalog_path,
                                          format_issues=format_issues)


def _apply_pixel_repairs_and_commit(
    filepath: Path,
    issues: List[str],
    catalog_path: Path,
    rotate_degrees: Optional[int] = None,
    format_issues: str = "",
) -> Tuple[bool, str]:
    """Shared pixel pipeline for repair_file() and rotate_file()'s TIFF path:
    open, apply flatten/compress_lzw/check_mbs for whatever issues are
    present, optionally rotate, then commit (backup + save) — or, for a
    Check MBs repair that's still oversized, leave the file untouched.
    ``issues`` is assumed already parsed/normalized and Reject-free.
    """
    try:
        raw_img = Image.open(filepath)
        raw_img.load()
        img = raw_img.copy()
        # JPEG carries EXIF forward via exif=; TIFF must NOT use exif= on
        # save — passing a TIFF-sourced getexif()/tag_v2 back in via exif=
        # corrupts the written file (reproduced against Pillow 12.2). TIFF
        # instead gets a small allowlist of purely descriptive IFD0 tags
        # (Make/Model/DateTime/etc.) via tiffinfo=, deliberately excluding
        # structural/raster tags (StripOffsets, Compression, ...) that only
        # make sense for the exact byte layout of the original file.
        source_exif = raw_img.getexif()
        source_tiffinfo = {
            tag: value for tag, value in getattr(raw_img, "tag_v2", {}).items()
            if tag in _SAFE_TIFF_METADATA_TAGS
        }
        raw_img.close()
    except Exception as exc:
        msg = f"Cannot open image: {exc}"
        return False, msg + _append_repair_reject_csv(catalog_path, filepath, issues, msg,
                                                  format_issues)

    applied = []

    # 1. Flatten -> drop the alpha/16-bit channel to a clean mode
    if FLATTEN_TOKEN in issues:
        if img.mode == "RGBA":
            background = Image.new("RGB", img.size, (255, 255, 255))
            background.paste(img, mask=img.split()[3])
            img = background
            applied.append("rgba->rgb")
        elif img.mode == "LA":
            background = Image.new("L", img.size, 255)
            background.paste(img.convert("L"), mask=img.split()[1])
            img = background
            applied.append("la->l")
        elif img.mode == "I;16":
            # PIL requires an intermediate "I" (32-bit int) step to correctly
            # scale 16-bit values down to the 0-255 range.
            img = img.convert("I").convert("L")
            applied.append("i;16->l")

    # 2. unsupported_compression -> LZW applied on save (no pixel transform
    # needed; the TIFF save paths below always write LZW). compress_lzw is the
    # retired spelling of the same repair, still matched so a value stored by
    # an older version still repairs.
    if (UNSUPPORTED_COMPRESSION_TOKEN in issues
            or COMPRESS_LZW_TOKEN in issues):
        applied.append("lzw compression applied")

    # 3. Rotation (TIFF only, requested by rotate_file() — not repair_file())
    if rotate_degrees is not None:
        img = img.rotate(rotate_degrees, expand=True)
        applied.append(f"rotated {rotate_degrees} degrees")

    suffix = filepath.suffix.lower()
    tiff_save_kwargs = {"tiffinfo": source_tiffinfo} if source_tiffinfo else {}
    other_save_kwargs = {"exif": source_exif}

    # 4. check_mbs -> render to a buffer first and re-check size before
    # committing anything. Check MBs is TIFF-only: the prescreener raises it
    # only for an oversized *uncompressed* TIFF. The suffix is re-checked here
    # anyway, because this branch writes format="TIFF" — a stray check_mbs on
    # a JPEG would otherwise rewrite it as a TIFF under its .jpg name.
    buf = None
    if CHECK_MBS_TOKEN in issues and suffix in (".tif", ".tiff"):
        buf = io.BytesIO()
        try:
            img.save(buf, format="TIFF", compression="tiff_lzw", **tiff_save_kwargs)
        except Exception as exc:
            msg = f"Cannot save repaired image: {exc}"
            return False, msg + _append_repair_reject_csv(catalog_path, filepath, issues, msg,
                                                  format_issues)
        size_mb = buf.tell() / (1024 * 1024)
        if size_mb > prescreener.MAX_FILE_MB:
            msg = (
                f"Still {size_mb:.1f} MB after compression "
                f"(limit {prescreener.MAX_FILE_MB} MB) — cannot repair; "
                f"use the Reject action."
            )
            return False, msg + _append_repair_reject_csv(catalog_path, filepath, issues, msg,
                                                  format_issues)
        applied.append(
            f"size now {size_mb:.1f} MB, within {prescreener.MAX_FILE_MB} MB limit"
        )

    # Only now commit: back up the original, then write the repaired image.
    orig_dir = filepath.parent / "repaired"
    orig_dir.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copy2(str(filepath), str(orig_dir / filepath.name))
    except Exception as exc:
        return False, f"Cannot back up original: {exc}"

    try:
        if buf is not None:
            with open(filepath, "wb") as f:
                f.write(buf.getvalue())
        elif suffix in (".tif", ".tiff"):
            img.save(str(filepath), compression="tiff_lzw", **tiff_save_kwargs)
        else:
            img.save(str(filepath), **other_save_kwargs)
    except Exception as exc:
        msg = f"Cannot save repaired image: {exc}"
        return False, msg + _append_repair_reject_csv(catalog_path, filepath, issues, msg,
                                                  format_issues)

    if rotate_degrees is not None:
        # TIFF orientation tags are never trusted — always reset to Normal
        # after baking a rotation into pixels, regardless of what the source
        # had (including whatever the exif= carryover above preserved).
        write_orientation(filepath, 1)

    msg = REPAIR_REJECT_ACTION_REPAIRED_PREFIX + "|".join(applied)
    return True, msg + _append_repair_reject_csv(catalog_path, filepath, issues, msg,
                                                  format_issues)


def rotate_file(
    filepath: Path,
    direction: str,
    issues: str | Iterable[str] | None = None,
    catalog_path: Path = None,
    format_issues: str = "",
) -> Tuple[bool, str]:
    """Rotate filepath 90 degrees. direction is "cw" or "ccw".

    JPEG: metadata-only EXIF Orientation rewrite, no pixel re-encode.
    TIFF: pixels physically rotated (any pending flatten/compress_lzw/
    check_mbs issues are folded into the same pass), orientation tag reset
    to 1 (Normal) afterward.
    Reject-flagged files and PDFs are refused, left completely untouched.
    Returns (success, message).
    """
    issues = parse_repair_issues(issues)
    suffix = filepath.suffix.lower()

    if REJECT_TOKEN in issues or MULTIFRAME_TIFF_TOKEN in issues:
        msg = ("Cannot rotate — file is flagged Reject. Use the Reject "
               "action to move it out of the batch.")
        return False, msg + _append_repair_reject_csv(catalog_path, filepath, issues, msg,
                                                  format_issues)

    if suffix == ".pdf":
        msg = "Rotation does not apply to PDF files"
        return False, msg + _append_repair_reject_csv(catalog_path, filepath, issues, msg,
                                                  format_issues)

    if suffix in (".jpg", ".jpeg"):
        table = _ORIENTATION_ROTATE_CW if direction == "cw" else _ORIENTATION_ROTATE_CCW
        current = _get_exif_orientation(filepath) or 1
        new_value = table.get(current, table[1])
        if not write_orientation(filepath, new_value):
            msg = "Cannot write EXIF Orientation tag (is ExifTool on PATH?)"
            return False, msg + _append_repair_reject_csv(catalog_path, filepath, issues, msg,
                                                  format_issues)
        msg = f"Rotated: orientation {current} -> {new_value}"
        return True, msg + _append_repair_reject_csv(catalog_path, filepath, issues, msg,
                                                  format_issues)

    if suffix in (".tif", ".tiff"):
        degrees = -90 if direction == "cw" else 90
        return _apply_pixel_repairs_and_commit(
            filepath, issues, catalog_path, rotate_degrees=degrees,
            format_issues=format_issues,
        )

    msg = "Rotation only applies to JPEG and TIFF files"
    return False, msg + _append_repair_reject_csv(catalog_path, filepath, issues, msg,
                                                  format_issues)


# ---------------------------------------------------------------------------
# PDF to TIFFs (Media > PDF to TIFFs)
# ---------------------------------------------------------------------------
# Optional, user-initiated: replaces a PDF with one TIFF per page, which the
# next rescan reads as a single image document of N pages. Allowed on any
# readable PDF — including a Reject-flagged non-PDF/A one, for which this is
# the remedy.
#
# Pixel size: a page that is a single scanned image is *extracted* at its
# native resolution (never upsampled); any other page is *rendered* at 300 dpi
# of its own size. Either way the output is capped at 20 MP — 11x17" at
# 300 dpi is 16.8 MP, so only sheets larger than that lose resolution.

PDF_TIFF_DPI = 300
PDF_TIFF_MAX_PIXELS = 20_000_000

# The extracted image must cover this much of the page to count as "the page".
_PDF_TIFF_MIN_COVERAGE = 0.95
# Mean absolute difference (0-255, grayscale) allowed between an extracted
# image and a small render of the same area. Catches what the PDF does to an
# image at display time that decoding the raw stream does not reproduce
# (Decode-array inversion, stencil masks, colour transforms, placement).
_PDF_TIFF_MAX_EXTRACT_DIFF = 24.0
_PDF_TIFF_CHECK_WIDTH = 160            # px, width of the comparison render

# Kept short, and pages are staged as 0001.tif, … rather than under their
# final names: the staging path is the longest one this function writes, and
# Windows without long-path support refuses anything over 260 characters.
# Staging under the final names added the folder's length to the name's and
# failed on real batches whose final paths fit comfortably.
_PDF_TIFF_STAGING = ".p2t"


PDF_NAME_NOT_READY_NOTE = (
    "PDF name is not ready — give it a document index, doc type and place "
    "with Assign Metadata before converting it to TIFFs")


def _ready_pdf_name(pdf_path: Path):
    """The parsed stem if it carries every naming token, else None.

    The file-level half of name_ready: doc index, page, doc type and place ID
    are all present. Whether the place validated is the DB's business
    (PdfToTiffsService checks name_ready); this function stays DB-free.
    """
    parsed = parse_media_name(pdf_path.stem)
    if not parsed or not parsed["doc_type"] or parsed["place_id"] is None:
        return None
    return parsed


def _pdf_tiff_names(pdf_path: Path, n_pages: int) -> List[str]:
    """Output filenames for each page, in page order.

    Only a ready PDF name is converted (see _ready_pdf_name), so every output
    keeps the PDF's doc index, doc type and place, varying only the page
    number. The rescan reads the TIFFs as the same document with pages 1..N —
    the PDF was the document's only media, so those page numbers are free.

    A not-ready name used to get a "-pg<n>" suffix; that stranded the tokens
    the name did carry (images_in_pdf-VE-OP43287-pg0001) and left every page
    to be finished by hand, so it is refused instead.
    """
    parsed = _ready_pdf_name(pdf_path)
    if parsed is None:
        raise ValueError(PDF_NAME_NOT_READY_NOTE)
    return [f"{parsed['place_slug']}{DOC_INDEX_DELIM}"
            f"{parsed['doc_index']:04d}p{n:04d}"
            f"-{parsed['doc_type']}-OP{parsed['place_id']}.tif"
            for n in range(1, n_pages + 1)]


def _render_dpi(width_pt: float, height_pt: float) -> float:
    """300 dpi of the page's own size, lowered only as needed to fit 20 MP."""
    area_in2 = (width_pt / 72.0) * (height_pt / 72.0)
    if area_in2 <= 0:
        return float(PDF_TIFF_DPI)
    cap = math.sqrt(PDF_TIFF_MAX_PIXELS / area_in2) * 0.999   # rounding margin
    return min(float(PDF_TIFF_DPI), cap)


def _cap_pixels(img: "Image.Image") -> "Image.Image":
    w, h = img.size
    if w * h <= PDF_TIFF_MAX_PIXELS:
        return img
    f = math.sqrt(PDF_TIFF_MAX_PIXELS / (w * h)) * 0.999
    return img.resize((max(1, int(w * f)), max(1, int(h * f))),
                      Image.LANCZOS)


def _pixmap_to_pil(pix) -> "Image.Image":
    """A MuPDF pixmap as a PIL image in L or RGB, alpha dropped."""
    import fitz
    if pix.alpha:
        pix = fitz.Pixmap(pix, 0)
    if pix.n not in (1, 3):
        pix = fitz.Pixmap(fitz.csRGB, pix)
    mode = "L" if pix.n == 1 else "RGB"
    return Image.frombytes(mode, (pix.width, pix.height), pix.samples)


def _neutral_to_gray(img: "Image.Image") -> "Image.Image":
    """RGB whose three channels are identical is stored as L (a third the size)."""
    if img.mode != "RGB":
        return img
    from PIL import ImageChops
    r, g, b = img.split()
    if (ImageChops.difference(r, g).getbbox() is None
            and ImageChops.difference(g, b).getbbox() is None):
        return r
    return img


def _mean_abs_diff(a: "Image.Image", b: "Image.Image") -> float:
    from PIL import ImageChops, ImageStat
    a = a.convert("L")
    b = b.convert("L").resize(a.size, Image.BILINEAR)
    return ImageStat.Stat(ImageChops.difference(a, b)).mean[0]


def _try_extract(doc, page) -> Optional[Tuple["Image.Image", float]]:
    """(image, dpi) if the page is one upright full-page image, else None."""
    import fitz
    infos = page.get_image_info(xrefs=True)
    if len(infos) != 1 or not infos[0].get("xref"):
        return None
    info = infos[0]
    xref = info["xref"]

    # Coverage — bbox is in unrotated space; area is rotation-invariant.
    bbox = fitz.Rect(info["bbox"])
    page_area = abs(page.rect)
    if page_area <= 0 or abs(bbox & page.cropbox) / page_area < _PDF_TIFF_MIN_COVERAGE:
        return None
    # Anything drawn on top, or any visible text (render mode 3 = invisible,
    # the usual OCR layer), would be lost by taking the image alone.
    if page.get_drawings():
        return None
    if any(span.get("type") != 3 for span in page.get_texttrace()):
        return None
    # Only an upright, unflipped placement; anything else is rendered.
    a, b, c, d, _e, _f = info["transform"]
    if abs(b) > 1e-6 or abs(c) > 1e-6 or a <= 0 or d <= 0:
        return None
    # A stencil mask paints a fill colour through the image; not a picture.
    if doc.xref_get_key(xref, "ImageMask")[1] == "true":
        return None

    try:
        img = _pixmap_to_pil(fitz.Pixmap(doc, xref))
    except Exception:
        return None
    if page.rotation:
        img = img.rotate(-page.rotation, expand=True)   # /Rotate is clockwise

    # Safety net: the extracted pixels must look like what the PDF displays.
    clip = bbox * page.rotation_matrix
    scale = _PDF_TIFF_CHECK_WIDTH / max(clip.width, 1)
    check = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=clip,
                            alpha=False)
    if _mean_abs_diff(_pixmap_to_pil(check), img) > _PDF_TIFF_MAX_EXTRACT_DIFF:
        return None

    img = _cap_pixels(img)
    dpi = img.width / (clip.width / 72.0)
    return img, dpi


def _page_to_image(doc, page) -> Tuple["Image.Image", float, bool]:
    """(image, dpi, extracted) for one page."""
    import fitz
    got = _try_extract(doc, page)
    if got is not None:
        img, dpi = got
        return _neutral_to_gray(img), dpi, True
    dpi = _render_dpi(page.rect.width, page.rect.height)
    zoom = dpi / 72.0
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
    img = _cap_pixels(_pixmap_to_pil(pix))
    return _neutral_to_gray(img), dpi, False


def pdf_to_tiffs(
    filepath: Path,
    catalog_path: Path = None,
    repair_issues: str | Iterable[str] | None = None,
    format_issues: str = "",
) -> Tuple[bool, str, List[Path]]:
    """Replace a PDF with one LZW TIFF per page.

    All pages are written to a staging folder first; only when every page has
    succeeded is the PDF backed up to repaired/, the TIFFs moved into the
    media folder and the PDF removed. Any failure leaves the folder exactly
    as it was. Returns (success, message, new_tiff_paths).
    """
    import fitz
    from .pdf_util import drain_pdf_messages

    issues = parse_repair_issues(repair_issues)

    def _fail(msg):
        return (False, msg + _append_repair_reject_csv(
            catalog_path, filepath, issues, msg, format_issues), [])

    if filepath.suffix.lower() != ".pdf":
        return _fail("PDF to TIFFs applies to PDF files only")
    if _ready_pdf_name(filepath) is None:
        return _fail(PDF_NAME_NOT_READY_NOTE)

    try:
        doc = fitz.open(str(filepath))
    except Exception as exc:
        drain_pdf_messages()
        return _fail(f"Cannot open PDF: {exc}")

    folder = filepath.parent
    repaired_dir = folder / "repaired"
    staging = repaired_dir / _PDF_TIFF_STAGING
    try:
        if doc.needs_pass:
            return _fail("Cannot convert an encrypted PDF")
        if doc.page_count == 0:
            return _fail("PDF has no pages")

        names = _pdf_tiff_names(filepath, doc.page_count)
        clashes = [n for n in names if (folder / n).exists()]
        if clashes:
            return _fail("Cannot convert — target file(s) already exist: "
                         + ", ".join(clashes[:3])
                         + (" …" if len(clashes) > 3 else ""))

        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)

        extracted = rendered = 0
        dpis = []
        for i, name in enumerate(names):
            page = doc.load_page(i)
            img, dpi, was_extracted = _page_to_image(doc, page)
            extracted += was_extracted
            rendered += not was_extracted
            dpis.append(dpi)
            out = staging / _staged_name(i)
            img.save(
                str(out), compression="tiff_lzw",
                dpi=(round(dpi, 2), round(dpi, 2)),
                tiffinfo={
                    270: f"Page {i + 1} of {len(names)} from {filepath.name}",
                    305: f"CDASH Digester {_app_version()}",
                },
            )
            size_mb = out.stat().st_size / (1024 * 1024)
            if size_mb > prescreener.MAX_FILE_MB:
                raise ValueError(
                    f"page {i + 1} is {size_mb:.1f} MB, over the "
                    f"{prescreener.MAX_FILE_MB:.0f} MB limit")
    except Exception as exc:
        shutil.rmtree(staging, ignore_errors=True)
        return _fail(f"Cannot convert PDF: {exc}")
    finally:
        doc.close()
        defects = drain_pdf_messages()

    # Commit: back up the PDF, move the pages in, remove the PDF.
    moved: List[Path] = []
    try:
        shutil.copy2(str(filepath), str(repaired_dir / filepath.name))
        for i, name in enumerate(names):
            target = folder / name
            shutil.move(str(staging / _staged_name(i)), str(target))
            moved.append(target)
        filepath.unlink()
    except Exception as exc:
        for p in moved:
            p.unlink(missing_ok=True)
        shutil.rmtree(staging, ignore_errors=True)
        return _fail(f"Cannot commit conversion: {exc}")
    shutil.rmtree(staging, ignore_errors=True)

    lo, hi = min(dpis), max(dpis)
    dpi_text = f"{lo:.0f} dpi" if round(lo) == round(hi) else f"{lo:.0f}–{hi:.0f} dpi"
    msg = (f"{REPAIR_REJECT_ACTION_REPAIRED_PREFIX}converted PDF to "
           f"{len(names)} TIFF(s) (extracted {extracted}, rendered {rendered}, "
           f"{dpi_text})")
    if defects:
        msg += " [PDF structure: " + "; ".join(defects) + "]"
    return True, msg + _append_repair_reject_csv(
        catalog_path, filepath, issues, msg, format_issues), moved


def _staged_name(index: int) -> str:
    return f"{index + 1:04d}.tif"


def _app_version() -> str:
    from . import __version__
    return __version__


def main():
    # python -m cdash_digester.repair_media ".\CDB260430-Test_batch\media\F6-Mass_Ave_Quincy_Central_Sqs_Views_Both_Sides-OF43111\Mass_Ave_0027p0001-VE-OP43296.tif" flatten compress_lzw

    parser = argparse.ArgumentParser(
        description="Repair a media file by applying fixes for known issues."
    )
    parser.add_argument("filepath", help="Path to the media file to repair")
    parser.add_argument(
        "issues", nargs="+",
        help="Issue codes to fix (e.g. flatten compress_lzw), or "
             "pdf_to_tiffs alone to convert a PDF to one TIFF per page"
    )
    args = parser.parse_args()

    filepath = Path(args.filepath)
    if not filepath.exists():
        print(f"Error: file not found: {filepath}", file=sys.stderr)
        sys.exit(1)

    if [i.lower() for i in args.issues] == ["pdf_to_tiffs"]:
        # python -m cdash_digester.repair_media <file.pdf> pdf_to_tiffs
        success, message, paths = pdf_to_tiffs(filepath)
        print(message)
        for p in paths:
            print(f"  {p.name}")
        sys.exit(0 if success else 1)

    success, message = repair_file(filepath, args.issues)
    print(message)
    if not success:
        sys.exit(1)


if __name__ == "__main__":
    main()

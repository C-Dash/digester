"""
CDASH Media Prescreener Module

Checks each media file against acceptance criteria. Returns True (accepted)
or False (rejected). screen_file() is stateless — the scan pipeline
(services/scanning.py) handles persisting results and moving rejected files.

Accepted formats
----------------
- JPEG  : 24-bit RGB
- TIFF  : 24-bit RGB or 8-bit grayscale, in any lossless compression —
          uncompressed, LZW, Deflate or PackBits. Compression is not required:
          an uncompressed TIFF is a perfectly good archival master and is
          accepted as-is. Only a lossy or exotic codec is an issue.
- PDF   : PDF/A, but only the profiles in PDFA_ADMITTED — 1a, 1b, 2a, 2b, 2u
          and 4. Read from the XMP marker: both the part (pdfaid:part) and the
          conformance level, so 1b and 3b can be told apart. PDF/A-3 (any
          level) and PDF/A-4f are declined because they permit embedded files
          of arbitrary format; PDF/A-4e because it permits 3D/RichMedia.

Rejection criteria
------------------
- File size > 100 MB (JPEG/TIFF) or > 200 MB (PDF) — unless it's an
  uncompressed TIFF, which is flagged "Check MBs" instead of rejected
- Width × Height > 108 megapixels
- Wrong colour mode
- Unreadable / corrupt file
- Multi-frame TIFF
- PDF with no PDF/A XMP marker, or one claiming a profile outside
  PDFA_ADMITTED (e.g. PDF/A-3b, PDF/A-4f), or claiming a profile that does not
  exist (e.g. PDF/A-1u). This reads the file's *claim*; it is not conformance
  validation, which would need something like veraPDF.
- Any other file type found in a media folder (the scanner registers every
  file, not just the three accepted suffixes) — always
  format_issues = "Format not supported", even if PIL can open it (e.g. a
  PNG); PIL is still given a chance to identify format = the PIL mode for
  display purposes

Repairable issues (see repair_media.py)
----------------------------------------
- "Unsupported Compression" — TIFF in a lossy or exotic codec (JPEG-in-TIFF,
  CCITT, …); repair re-saves it with LZW
- "Flatten" — TIFF in RGBA, LA, or I;16 (16-bit grayscale) mode
- "Check MBs" — oversized uncompressed TIFF, may fit once compressed

Every rejection path sets repair_issues to the exclusive "Reject" code —
including unreadable/corrupt files (unstat-able, won't open, won't decode)
and not-admissible files with no repair path (unsupported suffix,
multi-frame TIFF, oversized, over the megapixel limit, wrong JPEG mode,
32-bit float TIFF, non-PDF/A) — so nothing screened out is ever left
without an actionable Reject flag. When PIL/fitz can't identify a file at
all, format falls back to a filetype (magic-byte) guess (e.g. "ZIP", "MP4");
format="Unreadable" only when that guess also fails.
"""

import argparse
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple

import filetype
from PIL import Image
from PIL.ExifTags import TAGS
from PIL.TiffImagePlugin import COMPRESSION_INFO
import fitz  # pymupdf

from .constants import (
    REPAIR_CHECK_MBS, REPAIR_FLATTEN, REPAIR_REJECT,
    REPAIR_UNSUPPORTED_COMPRESSION,
)
from .exiftool_util import read_tags
# Importing pdf_util is also what silences MuPDF's console output — see there.
from .pdf_util import describe_pdf_defects

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Acceptance limits — public: these are the screening policy, and
# repair_media re-checks MAX_FILE_MB after compressing an oversized TIFF.
MAX_FILE_MB = 100.0
MAX_PDF_MB = 200.0
MAX_MEGAPIXELS = 108_000_000   # 108 MP

# TIFF compression, tag 259. Lossless passes; lossy or exotic is re-saved as
# LZW by repair_media. Compression is not required — an uncompressed TIFF is a
# valid archival master, and the tag is absent (None) in some writers' output,
# which means the same thing as 1.
_TIFF_UNCOMPRESSED = 1
_TIFF_LZW = 5
_TIFF_ADMITTED_COMPRESSION = frozenset({
    _TIFF_UNCOMPRESSED,
    _TIFF_LZW,
    8,      # Adobe Deflate
    32946,  # Deflate / ZIP
    32773,  # PackBits
})
# Archivist-facing names, for the codecs likely to actually turn up. Anything
# else falls back to Pillow's own table rather than a second copy of it
# maintained here, so an exotic codec still names itself.
_TIFF_COMPRESSION_LABELS = {
    None: "uncompressed",
    _TIFF_UNCOMPRESSED: "uncompressed",
    _TIFF_LZW: "LZW",
    8: "Deflate",
    32946: "Deflate",
    32773: "PackBits",
    6: "JPEG",
    7: "JPEG",
    2: "CCITT",
    3: "Group 3 fax",
    4: "Group 4 fax",
    34712: "JPEG 2000",
}

_ACCEPTED_SUFFIXES = {".jpg", ".jpeg", ".tif", ".tiff", ".pdf"}


def _tiff_compression_label(value) -> str:
    """Name tag 259 for display, falling back to Pillow's table so an
    unrecognised codec still names itself rather than showing a bare number."""
    if value in _TIFF_COMPRESSION_LABELS:
        return _TIFF_COMPRESSION_LABELS[value]
    return COMPRESSION_INFO.get(value, f"compression {value}")

# PDF/A conformance level, in either element (<x:conformance>B</x:conformance>)
# or attribute (conformance="B") form, whatever namespace prefix the file uses.
# Levels A/B/U/E/F cover PDF/A-1 through -4.
_PDFA_CONFORMANCE_RE = re.compile(
    r'(?::conformance>\s*([ABUEF])\s*<|conformance\s*=\s*"([ABUEF])")',
    re.IGNORECASE,
)

# PDF/A part (the "2" in PDF/A-2B), same two serialization forms. Reading this
# is what lets the screener tell 1B from 3B: the conformance letter alone is
# identical for both, and only one of them is admissible.
# Requiring a digit is also what stops the <pdfaProperty:name>part</...>
# boilerplate inside an embedded PDF/A extension-schema description from
# matching — some real files in the batch carry one.
_PDFA_PART_RE = re.compile(
    r'(?::part>\s*(\d)\s*<|part\s*=\s*"(\d)")',
    re.IGNORECASE,
)

# The XMP namespace that marks a PDF/A claim at all.
_PDFA_NS = "aiim.org/pdfa/ns/id/"

# Accepted PDF/A profiles — screening policy, so public alongside the size and
# pixel limits above.
#
# The rule is "no arbitrary embedded files, no 3D":
#   * PDF/A-3 (any level) permits embedded files of ARBITRARY format, so a
#     conforming PDF/A-3 is a container that can carry non-archival payloads.
#   * PDF/A-4f re-permits exactly that for PDF 2.0, so it is excluded for the
#     same reason — it is not admissible just because its part number is
#     higher than 3's.
#   * PDF/A-4e permits 3D and RichMedia annotations.
# PDF/A-4's base profile has no conformance letter, hence the bare "4".
# Levels that do not exist (1U, 4B, …) are absent, so a file claiming one is
# rejected as a malformed claim rather than silently treated as its part.
PDFA_ADMITTED = frozenset({"1A", "1B", "2A", "2B", "2U", "4"})

# Parts with at least one admitted level, derived so it cannot drift from the
# set above. Used to judge an incomplete claim: a file declaring part 3 and no
# level is already ruled out, while part 2 and no level is not.
_PDFA_ADMITTED_PARTS = frozenset(p[0] for p in PDFA_ADMITTED)

# Every profile the standards actually define, used only to tell "this is a
# real profile we decline" from "this claim is not a profile at all".
_PDFA_DEFINED = frozenset({
    "1A", "1B",
    "2A", "2B", "2U",
    "3A", "3B", "3U",
    "4", "4E", "4F",
})

# PIL modes that need no repair for each image type.
# Any mode outside this set is added to props["repair_issues"].
_CLEAN_MODES = {
    ".jpg":  {"RGB"},
    ".jpeg": {"RGB"},
    ".tif":  {"RGB", "L", "1"},
    ".tiff": {"RGB", "L", "1"},
}


_MODE_DESCRIPTIONS = {
    "1": "b&w 1-bit",
    "L": "grayscale 8-bit",
    "LA": "grayscale 8-bit + alpha",
    "P": "color-map 8-bit ",
    "RGB": "RGB 24-bit",
    "RGBA": "RGBA 24-bit + alpha",
    "CMYK": "CMYK 36-bit ink",
    "YCbCr": "color video 24-bit",
    "LAB": "LAB 24-bit",
    "HSV": "HSV 24-bit",
    "I": "32-bit signed integer",
    "I;16": "16-bit integer",
    "F": "32-bit floating point",
}


# ---------------------------------------------------------------------------
# Low-level file screening
# ---------------------------------------------------------------------------

def _ctime_date(filepath: Path) -> str:
    """Filesystem creation date as YYYY-MM-DD — the capture-date fallback used
    whenever no EXIF/PDF date is available."""
    return datetime.fromtimestamp(filepath.stat().st_ctime).strftime("%Y-%m-%d")


def _set_filesystem_date(props: dict, filepath: Path):
    """Fill capture_date from the filesystem, marking the source."""
    props["capture_date"] = _ctime_date(filepath)
    props["date_source"] = "filesystem"


def _filetype_fallback(filepath: Path) -> str:
    """Best-effort format guess via magic bytes when PIL/fitz can't identify
    the file. Returns the short extension (e.g. "ZIP", "MP4") or
    "Unreadable" if filetype can't identify it either."""
    try:
        kind = filetype.guess(str(filepath))
        if kind is not None:
            return kind.extension.upper()
    except Exception:
        pass
    return "Unreadable"


def _pdfa_profile(xmp: str) -> Tuple[Optional[str], Optional[str]]:
    """Resolve the PDF/A profile claimed by an XMP packet.

    Returns (profile, note). `profile` is the canonical code — "2B", "4",
    or a partial form using "?" for the half that is missing ("2?", "?B") —
    or None when the packet makes no PDF/A claim at all. `note` explains an
    incomplete claim, and is None when the claim is complete.

    Reading the part is the whole point: <conformance>B</conformance> is
    identical for PDF/A-1b and PDF/A-3b, and only one of those is admissible.

    PDF/A-4's base profile genuinely has no conformance letter, so part 4 with
    no letter is complete ("4"), not partial. Every other part needs one.
    """
    if _PDFA_NS not in xmp:
        return None, None

    part_m = _PDFA_PART_RE.search(xmp)
    conf_m = _PDFA_CONFORMANCE_RE.search(xmp)
    part = (part_m.group(1) or part_m.group(2)) if part_m else None
    conf = (conf_m.group(1) or conf_m.group(2)).upper() if conf_m else None

    if part and conf:
        return f"{part}{conf}", None
    if part == "4":
        return "4", None
    if part:
        return f"{part}?", (
            f"PDF/A marker incomplete: part {part} with no conformance level"
        )
    if conf:
        return f"?{conf}", (
            f"PDF/A marker incomplete: conformance level {conf} with no part"
        )
    # The namespace is declared but neither value is present — a PDF/A claim
    # with nothing in it, which is no better than having no claim.
    return None, None


def _check_pdfa_profile(filepath: Path) -> Tuple[bool, list, str, list]:
    """Return (ok, issues, flavor, defects) for a PDF's PDF/A claim.

    `issues` is always folded into format_issues by the caller, so an admitted
    file can still report something (an incomplete marker); `Reject` is added
    only when ok is False. The previous shape returned a single message that
    the caller appended *only* on failure, which could not express that.

    flavor is the full profile — "PDF/A-2B", "PDF/A-4", "PDF/A-2?" — so the
    catalog records which profile was claimed rather than a bare "PDF/A".
    "PDF" when there is no claim, "Unreadable" if the file can't be opened.

    This reads the *claim* in the XMP packet. It is not conformance validation
    (that needs something like veraPDF); a file can declare PDF/A-2B and not be
    one. What it does guarantee is that a file claiming an inadmissible profile
    no longer slips through as a generic "PDF/A".

    `defects` carries anything MuPDF complained about while reading the file
    (see pdf_util). These do not make the file unreadable — MuPDF recovers —
    so they are recorded rather than rejected, and are relevant here because a
    malformed structure tree is exactly what disqualifies an otherwise
    well-formed PDF from tagged (PDF/A-1a) conformance.
    """
    try:
        doc = fitz.open(str(filepath))
        xmp = doc.get_xml_metadata() or ""
        doc.close()
        defects = describe_pdf_defects()

        profile, note = _pdfa_profile(xmp)
        if profile is None:
            return False, ["Non-archival PDF"], "PDF", defects

        flavor = f"PDF/A-{profile}"
        issues = [note] if note else []

        if "?" in profile:
            # An incomplete claim is judged on the half that is present.
            # "3?" is already ruled out; "2?" is not; "?B" could be any part,
            # so it is admitted on the note alone rather than assumed to be
            # the one excluded part.
            part = profile[0]
            admitted = part == "?" or part in _PDFA_ADMITTED_PARTS
        else:
            admitted = profile in PDFA_ADMITTED

        if admitted:
            return True, issues, flavor, defects

        # A real profile we decline, versus a claim that is not a profile at
        # all (1U, part 5). Both are rejected; saying which keeps the archivist
        # from hunting for a policy that was never the problem.
        if profile in _PDFA_DEFINED or "?" in profile:
            issues.append(f"{flavor} is not an accepted PDF/A profile")
        else:
            issues.append(f"{flavor} is not a recognised PDF/A profile")
        return False, issues, flavor, defects
    except Exception as exc:
        # The buffer is global and cumulative, so it must be cleared even on
        # the failure path or the next file inherits these messages.
        describe_pdf_defects()
        return False, [f"PDF error: {exc}"], _filetype_fallback(filepath), []


def screen_file(filepath: Path) -> Tuple[bool, dict]:
    """Screen a single media file.

    Returns
    -------
    (status, props)
        status : True (accepted) | False (rejected)
        props  : dict with keys file_size_mb, pixel_width, pixel_height,
                 format, capture_date, format_issues
    """
    props = {
        "file_size_mb":  None,
        "pixel_width":   None,
        "pixel_height":  None,
        "format":        None,
        "capture_date":  None,
        "date_source":   None,
        "format_issues": [],
        "repair_issues": [],
        "pdf_pages":     None,
    }

    suffix = filepath.suffix.lower()

    if suffix not in _ACCEPTED_SUFFIXES:
        # Not one of the three accepted formats — always Reject, and always
        # "Format not supported" regardless of whether PIL can open it (a
        # PNG is readable but still not a supported format). PIL is still
        # given a chance to identify the mode for display purposes.
        try:
            props["file_size_mb"] = filepath.stat().st_size / (1024 * 1024)
            _set_filesystem_date(props, filepath)
        except OSError:
            pass
        try:
            img = Image.open(filepath)
            img.load()
            props["format"] = _MODE_DESCRIPTIONS.get(img.mode, img.mode)
            props["pixel_width"], props["pixel_height"] = img.size
        except Exception:
            # Not an image PIL understands — fall back to a lightweight
            # magic-byte sniff so format still gets a short description
            # (e.g. "ZIP", "MP4") instead of staying blank.
            fmt = _filetype_fallback(filepath)
            if fmt != "Unreadable":
                props["format"] = fmt
        props["format_issues"].append("Format not supported")
        props["repair_issues"] = [REPAIR_REJECT]
        return False, props

    # For TIFFs: read the compression before the size check, because the size
    # check needs to know whether the file is uncompressed. PIL.open is lazy
    # here — only the header is read, no pixel decode.
    img = None
    tiff_compression = None
    if suffix in (".tif", ".tiff"):
        try:
            img = Image.open(filepath)
            tag_v2 = getattr(img, "tag_v2", {})
            tiff_compression = tag_v2.get(259)
            if tiff_compression not in _TIFF_ADMITTED_COMPRESSION:
                props["repair_issues"].append(REPAIR_UNSUPPORTED_COMPRESSION)
        except Exception:
            img = None  # open failure is surfaced in the main image path below

    # File-size check. An oversized *uncompressed* TIFF isn't hard-rejected —
    # it may still come in under the limit once LZW-compressed, so it's
    # flagged Check MBs and screening continues. Everything else oversized is
    # an exclusive Reject, including a TIFF that already carries a codec:
    # re-encoding compressed data to LZW does not make it smaller.
    try:
        mb = filepath.stat().st_size / (1024 * 1024)
        props["file_size_mb"] = mb
        max_mb = MAX_PDF_MB if suffix == ".pdf" else MAX_FILE_MB
        if mb > max_mb:
            if (suffix in (".tif", ".tiff")
                    and tiff_compression in (None, _TIFF_UNCOMPRESSED)):
                props["repair_issues"].append(REPAIR_CHECK_MBS)
                props["format_issues"].append(
                    f"{mb:.1f} MB — exceeds {max_mb} MB limit (uncompressed)"
                )
            else:
                props["format_issues"].append(
                    f"File too large: {mb:.1f} MB (limit {max_mb} MB)"
                )
                props["repair_issues"] = [REPAIR_REJECT]
                return False, props
    except OSError as exc:
        props["format_issues"].append(f"Cannot read file: {exc}")
        props["format"] = _filetype_fallback(filepath)
        props["repair_issues"] = [REPAIR_REJECT]
        return False, props

    # PDF path
    if suffix == ".pdf":
        ok, pdfa_issues, flavor, defects = _check_pdfa_profile(filepath)
        props["format"]  = flavor
        # Always recorded: an admitted file can still have something to say
        # (an incomplete marker). Only the verdict gates the Reject flag.
        props["format_issues"].extend(pdfa_issues)
        if not ok:
            props["repair_issues"].append(REPAIR_REJECT)
        # Extract creation date and page count from PDF metadata.
        try:
            doc = fitz.open(str(filepath))
            raw = (doc.metadata or {}).get("creationDate", "") or ""
            props["pdf_pages"] = doc.page_count
            # MuPDF only reports a problem when it has to read the structure
            # the problem lives in, so screening has to provoke it. Measured
            # against the real test batch, each stage finds things the earlier
            # ones do not:
            #   open        — file-level damage (xref, startxref)
            #   load_page   — bad page tree / damaged page object
            #   get_pixmap  — everything that only shows up in rasterising,
            #                 including "No common ancestor in structure tree"
            #                 (a broken tagged-structure tree, which MuPDF then
            #                 ignores: "assume tree is missing")
            # Without the last stage such a file screened as perfectly clean
            # and the complaint first appeared as an unattributed
            # "MuPDF error:" line on the console when its thumbnail drew.
            for page_index in range(doc.page_count):
                doc.load_page(page_index)
            # Page 1 only, and at a small scale: the pixmap is thrown away, we
            # want the side effect. ~10-20 ms per file, paid once because
            # screening results are cached in cdash_file_cache. Rasterising
            # every page would be ~10 ms each — too much for a long document,
            # and page 1 is what the thumbnail renders anyway.
            if doc.page_count:
                doc.load_page(0).get_pixmap(matrix=fitz.Matrix(0.15, 0.15))
            doc.close()
            # Defects are collected from both passes and merged below.
            defects += describe_pdf_defects()
            if raw.startswith("D:") and len(raw) >= 10:
                digits = raw[2:10]   # YYYYMMDD
                props["capture_date"] = f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
                props["date_source"]  = "pdf"
        except Exception:
            defects += describe_pdf_defects()

        # MuPDF's own complaints about the file, recorded whether or not the
        # PDF/A check passed: a conforming PDF can still have a defective
        # structure tree, and that is worth carrying into the catalog. Both
        # passes read the same file, so the same complaint can arrive twice.
        for defect in defects:
            if defect not in props["format_issues"]:
                props["format_issues"].append(defect)
        if props["capture_date"] is None:
            _set_filesystem_date(props, filepath)
        return ok, props

    # Image path (JPEG / TIFF)
    # Open lazily — mode/size/n_frames/tag_v2 are readable without decoding
    # pixels. Full decode (img.load) is deferred to after all fast checks so
    # files that fail early never pay the decode cost.
    # For TIFFs img may already be open from the early compression check above.
    try:
        if img is None:
            img = Image.open(filepath)
    except Exception as exc:
        props["format_issues"].append(f"Cannot open image: {exc}")
        props["format"] = _filetype_fallback(filepath)
        props["repair_issues"] = [REPAIR_REJECT]
        return False, props

    props["format"] = _MODE_DESCRIPTIONS.get(img.mode, img.mode)
    if suffix in (".tif", ".tiff"):
        # Name the compression too. Uncompressed and LZW are both accepted and
        # are otherwise indistinguishable here — the mode description is the
        # same for either — so without this the GUI cannot tell them apart.
        props["format"] += f" {_tiff_compression_label(tiff_compression)}"
    if img.mode not in _CLEAN_MODES.get(suffix, set()):
        if suffix in (".tif", ".tiff") and img.mode in ("RGBA", "LA", "I;16"):
            props["repair_issues"].append(REPAIR_FLATTEN)
        else:
            props["repair_issues"].append(img.mode.lower())
    w, h = img.size
    props["pixel_width"]  = w
    props["pixel_height"] = h

    # Megapixel check
    if w * h > MAX_MEGAPIXELS:
        props["format_issues"].append(
            f"Exceeds 108 MP: {w * h / 1_000_000:.1f} MP ({w}×{h})"
        )
        props["repair_issues"] = [REPAIR_REJECT]
        return False, props

    # EXIF capture date via ExifTool (called once; et_tags reused below)
    et_tags = read_tags(filepath)
    raw = et_tags.get("EXIF:DateTimeOriginal") or et_tags.get("EXIF:ModifyDate")
    if raw:
        props["capture_date"] = str(raw)[:10].replace(":", "-")
        props["date_source"]  = "exif"
    if props["capture_date"] is None:
        _set_filesystem_date(props, filepath)

    # Format-specific checks
    if suffix in (".jpg", ".jpeg"):
        if img.mode != "RGB":
            props["repair_issues"] = [REPAIR_REJECT]
            return False, props

    elif suffix in (".tif", ".tiff"):
        if getattr(img, 'n_frames', 1) > 1:
            props["repair_issues"] = [REPAIR_REJECT]
            props["format_issues"].append("Multi-frame TIFF is not accepted")
            return False, props

        # 32-bit float is non-repairable — return immediately.
        if img.mode == "F":
            props["format_issues"].append("32-bit float TIFFs are not accepted")
            props["repair_issues"] = [REPAIR_REJECT]
            return False, props

        # The human-readable half of the compression check; the code itself was
        # added to repair_issues before the size check. Lossless codecs say
        # nothing here — they are accepted as they are.
        if tiff_compression not in _TIFF_ADMITTED_COMPRESSION:
            props["format_issues"].append(
                f"TIFF compression not accepted: "
                f"{_tiff_compression_label(tiff_compression)} "
                f"— will be re-saved as LZW"
            )

        if props["repair_issues"]:
            return False, props

    # All checks passed — force full decode now to catch corrupt files.
    try:
        img.load()
    except Exception as exc:
        props["format_issues"].append(f"Cannot decode image: {exc}")
        props["format"] = _filetype_fallback(filepath)
        props["repair_issues"] = [REPAIR_REJECT]
        return False, props

    return True, props


# ---------------------------------------------------------------------------
# CLI entry point
# To run:
# python -m cdash_digester.prescreener "CDB260430-Test_batch\media\F6-Mass_Ave_Quincy_Central_Sqs_Views_Both_Sides-OF43111\Massachusetts_Ave-Mass_Ave_Quincy_Square_to_Central_Square_0027p0001-VE-OP43296.tif"
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Prescreen a media file and report its properties, EXIF data, and PIL format attributes."
    )
    parser.add_argument("filepath", help="Path to the media file to inspect")
    args = parser.parse_args()

    filepath = Path(args.filepath)
    if not filepath.exists():
        print(f"Error: file not found: {filepath}", file=sys.stderr)
        sys.exit(1)

    sep = "=" * 60
    print(f"\n{sep}")
    print(f"File : {filepath.name}")
    print(f"Path : {filepath}")
    print(sep)

    # --- Prescreener result ---
    status, props = screen_file(filepath)
    print(f"\n--- Prescreener Result ---")
    print(f"  {'status':<16}: {'ACCEPTED' if status else 'REJECTED'}")
    for key, val in props.items():
        print(f"  {key:<16}: {val}")

    suffix = filepath.suffix.lower()

    # --- PIL attributes (images only) ---
    if suffix in (".jpg", ".jpeg", ".tif", ".tiff"):
        try:
            img = Image.open(filepath)
            img.load()

            print(f"\n--- PIL Format Attributes ---")
            print(f"  {'format':<16}: {img.format}")
            print(f"  {'mode':<16}: {img.mode}")
            print(f"  {'size':<16}: {img.size[0]} x {img.size[1]}")

            if img.info:
                print(f"\n  img.info:")
                for k, v in img.info.items():
                    print(f"    {str(k):<20}: {v!r}")

            tag_v2 = getattr(img, "tag_v2", None)
            if tag_v2:
                print(f"\n  TIFF tag_v2:")
                for tag_id, val in sorted(tag_v2.items()):
                    name = TAGS.get(tag_id, f"tag_{tag_id}")
                    print(f"    [{tag_id:5d}] {name:<30}: {val!r}")

            # --- ExifTool tags ---
            print(f"\n--- ExifTool Tags ---")
            try:
                et_tags = read_tags(filepath)
                if et_tags:
                    max_key = max((len(k) for k in et_tags if k != "SourceFile"), default=30)
                    for key, val in sorted(et_tags.items()):
                        if key != "SourceFile":
                            print(f"  {key:<{max_key}}  :  {val!r}")
                else:
                    print("  (no data — is ExifTool on PATH?)")
            except Exception as exc:
                print(f"  ExifTool error: {exc}")

        except Exception as exc:
            print(f"\nCannot open image with PIL: {exc}")

    # --- PDF attributes ---
    elif suffix == ".pdf":
        try:
            doc = fitz.open(str(filepath))
            print(f"\n--- PDF Attributes ---")
            print(f"  {'page_count':<16}: {doc.page_count}")
            meta = doc.metadata or {}
            if meta:
                print(f"\n  metadata:")
                for k, v in meta.items():
                    print(f"    {k:<20}: {v!r}")
            xmp = doc.get_xml_metadata() or ""
            if xmp:
                print(f"\n  XMP (first 800 chars):")
                for line in xmp[:800].splitlines():
                    print(f"    {line}")
            doc.close()
            # This is the inspector, so MuPDF's complaints are the point —
            # printed deliberately and labelled, rather than appearing as raw
            # "MuPDF error:" lines from the C library at an unpredictable spot
            # in the output.
            defects = describe_pdf_defects()
            if defects:
                print(f"\n  structural complaints from MuPDF:")
                for d in defects:
                    print(f"    {d}")
        except Exception as exc:
            describe_pdf_defects()
            print(f"\nCannot open PDF: {exc}")

    print()


if __name__ == "__main__":
    main()

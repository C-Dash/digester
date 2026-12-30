"""Archival-quality report for one PDF, from the Poppler command-line tools.

Runs pdfinfo, pdffonts, pdfimages and pdfdetach (all read-only) and turns their
output into a PdfReport for the GUI to show. The report is informational: it
never affects a file's ready status, and it is NOT PDF/A validation. Poppler
does not check conformance, so the report says what a file *claims*.

The packaged app carries its own Poppler in ``poppler/`` (see the .spec file);
a development checkout uses the one on PATH. Subprocess handling follows
exiftool_util: no shell, no stdin, no console flash, and a timeout.
"""

import dataclasses
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import List, Optional, Tuple

import fitz  # pymupdf

from .pdf_util import drain_pdf_messages

_CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

# The usual minimum for archival scans of documents. Poppler's own figures are
# rounded, so a 300 ppi scan can come out as 296.
TARGET_PPI = 300
_PPI_TOLERANCE = 10
_FULL_PAGE = 0.5            # share of the page an image covers to be "large"
_MIN_AREA = 1.0             # sq in; smaller images (logos, rules) are ignored
_MAX_LISTED = 60            # images itemised before "… and N more"

_ENCODINGS = {"image": "lossless", "jpeg": "JPEG", "jpx": "JPEG 2000",
              "jp2": "JPEG 2000", "jbig2": "JBIG2", "ccitt": "CCITT fax"}


class PopplerNotFound(Exception):
    """The Poppler tools are neither bundled nor on PATH."""

    def __init__(self):
        super().__init__(
            "The Poppler tools (pdfinfo, pdffonts, pdfimages, pdfdetach) were "
            "not found. Install Poppler and add its bin folder to the PATH.")


@dataclasses.dataclass(frozen=True)
class PdfFont:
    name: str
    type: str
    embedded: bool
    subset: bool
    unicode: bool


@dataclasses.dataclass(frozen=True)
class PdfImage:
    page: int
    width: int
    height: int
    color: str
    encoding: str
    x_ppi: int
    y_ppi: int
    channels: int = 0       # 0 = Poppler did not say
    bits: int = 0           # per channel; 0 = Poppler did not say
    xref: int = 0           # PDF object number; 0 for an inline image

    @property
    def ppi(self) -> int:
        return min(self.x_ppi, self.y_ppi)

    @property
    def inches(self) -> Tuple[float, float]:
        return self.width / self.x_ppi, self.height / self.y_ppi

    @property
    def area(self) -> float:
        w, h = self.inches
        return w * h


@dataclasses.dataclass
class PdfReport:
    filename: str
    summary: List[str] = dataclasses.field(default_factory=list)
    concerns: List[str] = dataclasses.field(default_factory=list)
    sections: List[Tuple[str, List[str]]] = dataclasses.field(default_factory=list)

    def to_text(self) -> str:
        parts = [self.filename, "  ·  ".join(self.summary)]
        for heading, lines in [("Points to check", self.concerns or ["None found."]),
                               *self.sections]:
            parts += ["", heading, *(f"  {line}" for line in lines)]
        parts += ["", NOT_VALIDATION]
        return "\n".join(parts)


NOT_VALIDATION = ("This reports what the file contains and claims. It does not "
                  "validate PDF/A conformance.")


# ---------------------------------------------------------------------------
# Running the tools
# ---------------------------------------------------------------------------

def _tool(name: str) -> str:
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        exe = Path(bundle) / "poppler" / f"{name}.exe"
        if exe.exists():
            return str(exe)
    found = shutil.which(name)
    if not found:
        raise PopplerNotFound()
    return found


def _run(name: str, *args, timeout: int = 60) -> Tuple[Optional[str], List[str]]:
    """(stdout, stderr lines). stdout is None if the tool failed."""
    cmd = [_tool(name), *map(str, args)]
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                              creationflags=_CREATE_NO_WINDOW, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, [f"{name} took longer than {timeout} seconds"]
    except OSError as exc:
        return None, [f"{name} could not be run: {exc}"]
    errors = [line.strip() for line in
              proc.stderr.decode("utf-8", "replace").splitlines() if line.strip()]
    if proc.returncode != 0:
        return None, errors or [f"{name} failed (code {proc.returncode})"]
    return proc.stdout.decode("utf-8", "replace"), errors


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_PAGE_SIZE_RE = re.compile(
    r"^Page(?:\s+(\d+))? size:\s+([\d.]+) x ([\d.]+) pts", re.MULTILINE)

# The name column overflows for long names and types contain spaces, so the
# columns are read by content rather than by position.
_FONT_RE = re.compile(
    r"^(?P<name>.*?)\s+"
    r"(?P<type>(?:CID )?(?:Type 1C|Type 0C|Type 0|Type 1|Type 3|TrueType)"
    r"(?: \(OT\))?|unknown)\s+"
    r"(?P<enc>.*?)\s*(?P<emb>yes|no)\s+(?P<sub>yes|no)\s+(?P<uni>yes|no)\s+"
    r"(?:\d+\s+\d+|\[none\])\s*$")


def parse_info(text: str) -> dict:
    info = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep and not key.startswith("Page "):
            info[key.strip()] = value.strip()
    return info


def parse_page_sizes(text: str) -> dict:
    """page number → (width, height) in inches."""
    return {int(page or 1): (float(w) / 72, float(h) / 72)
            for page, w, h in _PAGE_SIZE_RE.findall(text)}


def parse_fonts(text: str) -> List[PdfFont]:
    fonts = []
    for line in text.splitlines()[2:]:
        m = _FONT_RE.match(line)
        if m:
            fonts.append(PdfFont(m["name"].strip() or "[unnamed]", m["type"],
                                 m["emb"] == "yes", m["sub"] == "yes",
                                 m["uni"] == "yes"))
    return fonts


def _int(token: str) -> int:
    return int(token) if token.isdigit() else 0


def parse_images(text: str) -> List[PdfImage]:
    """Pictures only: masks (transparency, stencils) are not page content."""
    images = []
    for line in text.splitlines()[2:]:
        t = line.split()
        if len(t) < 14 or t[2] != "image":
            continue
        try:
            image = PdfImage(int(t[0]), int(t[3]), int(t[4]), t[5], t[8],
                             int(t[-4]), int(t[-3]), _int(t[6]), _int(t[7]),
                             _int(t[-6]))
        except ValueError:
            continue
        if image.x_ppi > 0 and image.y_ppi > 0:
            images.append(image)
    return images


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _pages(numbers) -> str:
    """'page 3' / 'pages 1-4, 7'."""
    nums = sorted(set(numbers))
    runs = []
    for n in nums:
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    text = ", ".join(f"{a}" if a == b else f"{a}-{b}" for a, b in runs)
    return f"page{'s' if len(nums) != 1 else ''} {text}"


_INK_RE = re.compile(r"/Separation\s*/([^\s/\[\]()<>{}%]+)")
_INKS_RE = re.compile(r"/DeviceN\s*\[([^\]]*)\]")


def parse_inks(colorspace: str) -> List[str]:
    """Ink names in a Separation or DeviceN color space, as PDF source."""
    m = _INK_RE.search(colorspace)
    if m:
        names = [m[1]]
    else:
        m = _INKS_RE.search(colorspace)
        names = re.findall(r"/([^\s/]+)", m[1]) if m else []
    # PDF names spell special characters as #xx: PANTONE#20185#20C.
    return [re.sub(rb"#([0-9A-Fa-f]{2})", lambda h: bytes([int(h[1], 16)]),
                   n.encode("utf-8")).decode("utf-8", "replace") for n in names]


def _ink_names(filepath, images) -> dict:
    """xref → ink names, for the spot-color images. Poppler does not list
    them. Best effort: an image whose names can't be read is left out."""
    xrefs = {i.xref for i in images if i.color in ("sep", "devn") and i.xref}
    inks = {}
    if not xrefs:
        return inks
    try:
        with fitz.open(filepath) as doc:
            for xref in xrefs:
                try:
                    kind, value = doc.xref_get_key(xref, "ColorSpace")
                    if kind == "xref":
                        value = doc.xref_object(int(value.split()[0]))
                    inks[xref] = parse_inks(value)
                except (RuntimeError, ValueError):
                    continue
    except (RuntimeError, ValueError, OSError):
        pass
    finally:
        drain_pdf_messages()
    return inks


def describe_color(image: PdfImage, inks: Optional[List[str]] = None) -> str:
    """Bit depth and color type in plain words: '8-bit grayscale (256 shades)'."""
    color, bits, n = image.color, image.bits, image.channels
    names = ", ".join(inks or [])
    depth = f"{bits}-bit " if bits else ""
    levels = f"{2 ** bits:,}" if bits else ""

    if color == "sep":
        if bits == 1:
            what = "one ink, on or off"
        else:
            what = f"{levels} shades of one ink" if bits else "one ink"
        return f"{depth}spot color ({what}{': ' + names if names else ''})"
    if color == "devn":
        what = f"{n} ink{'' if n == 1 else 's'}" if n else "one or more inks"
        each = f", {bits} bits each" if bits else ""
        return f"spot colors ({what}{each}{': ' + names if names else ''})"
    if color == "index":
        what = f"a palette of up to {levels} colors" if bits else "uses a palette"
        return f"{depth}indexed color ({what})"

    profile = {"icc": ", with an ICC color profile",
               "rgb": ", no ICC color profile",
               "cmyk": ", no ICC color profile"}.get(color, "")
    if color == "gray" or (color == "icc" and n == 1):
        if bits == 1:
            return f"1-bit black and white (no grays){profile}"
        shades = f" ({levels} shades)" if bits else ""
        return f"{depth}grayscale{shades}{profile}"
    name = {"rgb": "RGB color", "cmyk": "CMYK color", "lab": "Lab color",
            "icc": "CMYK color" if n == 4 else "color"}.get(color)
    if name is None:
        name = "color of an unrecognized type"
    if bits and n:
        plural = "" if bits == 1 else "s"
        return (f"{bits * n}-bit {name} ({n} channel{'' if n == 1 else 's'} × "
                f"{bits} bit{plural}){profile}")
    return f"{name}{profile}"


def _claim(fmt: Optional[str]) -> str:
    if fmt and fmt.startswith("PDF/A"):
        return f"claims {fmt}"
    if fmt == "PDF":
        return "no PDF/A claim"
    return "PDF/A claim unknown"


def build_report(filepath: Path, fmt: Optional[str] = None,
                 screening_notes: Optional[List[str]] = None) -> PdfReport:
    """Report on filepath. fmt and screening_notes are the prescreener's
    findings (cdash_media.format / format_issues), which already hold the
    PDF/A profile. Raises PopplerNotFound if the tools are missing."""
    filepath = Path(filepath)
    report = PdfReport(filepath.name)
    concerns = report.concerns
    concerns += screening_notes or []

    text, errors = _run("pdfinfo", "-enc", "UTF-8", "-isodates",
                        "-f", 1, "-l", -1, filepath)
    if text is None:
        report.summary.append("Poppler could not read this file")
        concerns += errors
        return report
    info, sizes = parse_info(text), parse_page_sizes(text)

    pages = info.get("Pages", "?")
    report.summary += [f"{pages} page{'' if pages == '1' else 's'}", _claim(fmt)]
    encrypted = info.get("Encrypted", "no")
    if encrypted != "no":
        concerns.append(f"The file is encrypted: {encrypted}")
    if info.get("JavaScript", "no") != "no":
        concerns.append("The file contains JavaScript.")

    document = [f"{key}: {info[key]}" for key in (
        "Title", "Author", "Creator", "Producer", "CreationDate", "ModDate",
        "PDF version", "Encrypted", "JavaScript", "Form", "Tagged")
        if info.get(key)]
    distinct = Counter(f"{w:.1f} × {h:.1f} in" for w, h in sizes.values())
    document += [f"Page size: {size} ({n} page{'' if n == 1 else 's'})"
                 for size, n in distinct.most_common(5)]
    if info.get("File size", "").split()[:1]:
        document.append(
            f"File size: {int(info['File size'].split()[0]) / 1_048_576:.1f} MB")
    report.sections.append(("Document", document))

    fonts = _add_fonts(report, filepath)
    images = _add_images(report, filepath, sizes)
    if fonts == [] and images:
        report.sections[0][1].append(
            "Text: none. The pages are images only, so the text cannot be "
            "searched.")
    _add_attachments(report, filepath)

    if errors:
        concerns.append(f"Poppler reported {len(errors)} problem(s) reading "
                        f"the file, such as: {errors[0]}")
    return report


def _add_fonts(report, filepath) -> Optional[List[PdfFont]]:
    text, errors = _run("pdffonts", filepath)
    if text is None:
        report.sections.append(("Fonts", ["Could not be read."]))
        report.concerns.append(f"Fonts could not be checked: {errors[0]}")
        return None
    fonts = parse_fonts(text)
    if not fonts:
        # A line the parser missed must not pass for "no fonts".
        if len(text.splitlines()) > 2:
            report.sections.append(("Fonts", ["Could not be read."]))
            report.concerns.append("Fonts could not be checked.")
            return None
        report.sections.append(("Fonts", ["None"]))
        return fonts
    missing = [f for f in fonts if not f.embedded]
    if missing:
        report.summary.append(f"{len(missing)} of {len(fonts)} fonts not embedded")
        report.concerns.append(
            "Fonts not embedded, so text may look different on another "
            "computer: " + ", ".join(sorted({f.name for f in missing})))
    else:
        report.summary.append("all fonts embedded")
    lines = []
    for f in fonts:
        notes = ["embedded" + (" (subset)" if f.subset else "")
                 if f.embedded else "NOT EMBEDDED"]
        if not f.unicode:
            notes.append("no Unicode map: its text may not search correctly")
        lines.append(f"{f.name}: {f.type}, {', '.join(notes)}")
    report.sections.append(("Fonts", lines))
    return fonts


def _add_images(report, filepath, sizes) -> Optional[List[PdfImage]]:
    text, errors = _run("pdfimages", "-list", filepath)
    if text is None:
        report.sections.append(("Images", ["Could not be read."]))
        report.concerns.append(f"Images could not be checked: {errors[0]}")
        return None
    images = parse_images(text)
    if not images:
        report.sections.append(("Images", ["None"]))
        return images

    sizable = [i for i in images if i.area >= _MIN_AREA]
    if sizable:
        low = min(sizable, key=lambda i: i.ppi)
        report.summary.append(
            f"lowest image resolution {low.ppi} ppi (page {low.page})")

    def is_large(i):
        w, h = sizes.get(i.page, (0, 0))
        return w * h > 0 and i.area >= _FULL_PAGE * w * h

    poor = [i for i in sizable
            if is_large(i) and i.ppi < TARGET_PPI - _PPI_TOLERANCE]
    if poor:
        report.concerns.append(
            f"Images covering at least half the page are below {TARGET_PPI} "
            f"ppi (lowest {min(i.ppi for i in poor)}) on "
            f"{_pages(i.page for i in poor)}.")

    inks = _ink_names(filepath, images)

    def describe(i):
        return (f"{describe_color(i, inks.get(i.xref))}, "
                f"{_ENCODINGS.get(i.encoding, i.encoding)}")

    kinds = Counter(describe(i) for i in images)
    lines = [f"{n} × {kind}" for kind, n in kinds.most_common()]
    for i in images[:_MAX_LISTED]:
        w, h = i.inches
        lines.append(
            f"Page {i.page}: {i.width} × {i.height} px, {i.ppi} ppi, "
            f"{w:.1f} × {h:.1f} in, {describe(i)}")
    if len(images) > _MAX_LISTED:
        lines.append(f"… and {len(images) - _MAX_LISTED} more")
    report.sections.append(("Images", lines))
    return images


def _add_attachments(report, filepath):
    text, errors = _run("pdfdetach", "-list", filepath)
    if text is None:
        report.concerns.append(f"Attached files could not be checked: {errors[0]}")
        return
    m = re.match(r"(\d+) embedded file", text)
    count = int(m[1]) if m else 0
    if count:
        names = [line.partition(":")[2].strip() for line in text.splitlines()[1:]]
        report.sections.append(("Attached files", names))
        report.concerns.append(f"The PDF has {count} attached file(s).")


def main():
    if len(sys.argv) != 2:
        print("Usage: python -m cdash_digester.pdf_report <file.pdf>")
        raise SystemExit(2)
    from .prescreener import screen_file
    path = Path(sys.argv[1])
    _ok, props = screen_file(path)
    sys.stdout.reconfigure(encoding="utf-8")
    print(build_report(path, props.get("format"),
                       props.get("format_issues")).to_text())


if __name__ == "__main__":
    main()

"""
CDASH domain constants.

A leaf module: it imports nothing from this package, so every layer — db/,
services/, gui/ — can depend on it freely. These used to live in
cdash_objects.py alongside BatchDB, which meant db/repositories.py imported
*upwards* into the persistence facade's own module and the resulting cycle had
to be broken with a function-local import.
"""

from pathlib import Path

# Separator used to join cdash_media.filename_issues into one column.
FILENAME_ISSUE_SEP = ", "

PDF_SUFFIX = ".pdf"

# A PDF is already a paginated document, so nesting it inside one — as page 3
# of 5 — describes it wrongly. Raised by the scanner (a filename that claims a
# document already holding another file) and by AssignmentService.
PDF_SOLE_MEDIA_NOTE = "A PDF must be the only media file in its document."


def is_pdf_filename(name: str) -> bool:
    """True if this filename is a PDF.

    The suffix, not cdash_media.format: format is a screening artefact
    ("PDF/A-2B", plain "PDF", "Unreadable", None when the file could not be
    identified at all), while the suffix is always present and is what every
    other type test in the app switches on.
    """
    return Path(name).suffix.lower() == PDF_SUFFIX

# ----------------------------------------------------------- path length
# A media file whose full path is too long for Windows is flagged not ready
# with this filename issue. The cause is where the batch sits on disk, not the
# file, so the scanner also tells the user to move the batch.
PATH_LENGTH_NOTE = "Path Length"
WINDOWS_MAX_PATH = 259          # MAX_PATH (260) less the terminating NUL
# Repair backs a file up into repaired/ beside it, so a file must leave room
# for that extra folder or its first repair fails.
PATH_HEADROOM = len("repaired") + 1
PATH_LEN_LIMIT = WINDOWS_MAX_PATH - PATH_HEADROOM      # 250


def path_too_long(path) -> int:
    """Characters by which path's absolute form exceeds PATH_LEN_LIMIT.

    0 if it fits. Enforced whether or not Windows long-path support is on:
    a batch moves between machines, and other tools (Explorer, zip, the
    Omeka upload) keep the limit.
    """
    return max(0, len(str(Path(path).absolute())) - PATH_LEN_LIMIT)


# The name-side note for a document that is indexed and placed but not yet
# typed. Lives here rather than in services/scanning.py, which raises it,
# because db/repositories.py has to recognise and retract it when Assign
# Metadata supplies the missing type — and db/ must not import from services/.
NEEDS_DOC_TYPE_NOTE = "Needs Doc Type"

# Document type code → human description. Fixed vocabulary; the GUI's Assign
# Metadata dialog renders this in order.
DOC_TYPES: dict[str, str] = {
    "VE": "Exterior View",
    "VI": "Interior View",
    "RF": "Research Form",
    "AI": "Architectural Inventory Form",
    "VP": "Plan View",
    "CD": "Correspondence",
    "RN": "Research Notes",
    "HS": "Historic American Buildings Survey",
    "CS": "Contact Sheet",
    "AM": "Published Material",
    "SM": "Supplemental Material",
    "VD": "Detail View",
    "EP": "Ephemera",
    "DM": "Demolition Memo",
    "UC": "Uncategorized",
}

# ---------------------------------------------------------------------------
# Repair issue vocabulary
# ---------------------------------------------------------------------------
# The canonical spelling of each code, as written to cdash_media.repair_issues
# and shown in the GUI. These live here, in the leaf both sides can import,
# because prescreener.py *raises* these codes and repair_media.py *matches*
# them — and repair_media already imports prescreener (for MAX_FILE_MB), so
# the vocabulary cannot live in either without a cycle.
#
# They were bare string literals at both ends, and the two ends disagreed:
# the prescreener raised "Compress LZW" / "Check MBs", while repair_media
# tested for "compress_lzw" / "check_mbs". normalize_repair_issue() only
# translated hyphens, not spaces, so neither branch ever ran. LZW still got
# applied — the TIFF save path applies it unconditionally — but the "Check MBs"
# size re-check, whose whole job is to REFUSE a file that is still oversized
# after compression, was dead code, and every such file was committed and
# reported as repaired. Naming the codes once, and deriving the match token
# from the same string by the same function, is what stops that recurring.
REPAIR_REJECT = "Reject"
REPAIR_FLATTEN = "Flatten"
REPAIR_CHECK_MBS = "Check MBs"
# A TIFF whose codec is neither lossless nor absent — re-saved as LZW by
# repair_media. Uncompressed, LZW, Deflate and PackBits all pass screening
# untouched; compression is no longer required of an otherwise clean file.
REPAIR_UNSUPPORTED_COMPRESSION = "Unsupported Compression"
# No longer raised by the prescreener (a multi-frame TIFF is "Reject" now, and
# an uncompressed TIFF is simply accepted), but still matched, so a value
# stored by an older version keeps its meaning.
REPAIR_MULTIFRAME_TIFF = "multiframe-tiff"
REPAIR_COMPRESS_LZW = "Compress LZW"


def normalize_repair_issue(issue: str) -> str:
    """Canonical match token for a repair code: lowercase, separators unified.

    Comparison form only — lossy, and never what gets displayed or stored.
    Whitespace and hyphens both fold to "_", so "Compress LZW", "compress-lzw"
    and "compress_lzw" are one code.
    """
    return "_".join(str(issue).strip().lower().replace("-", " ").split())


# Match tokens, derived rather than written out, so a code and the token used
# to test for it cannot drift apart.
REJECT_TOKEN = normalize_repair_issue(REPAIR_REJECT)
FLATTEN_TOKEN = normalize_repair_issue(REPAIR_FLATTEN)
CHECK_MBS_TOKEN = normalize_repair_issue(REPAIR_CHECK_MBS)
UNSUPPORTED_COMPRESSION_TOKEN = normalize_repair_issue(
    REPAIR_UNSUPPORTED_COMPRESSION)
MULTIFRAME_TIFF_TOKEN = normalize_repair_issue(REPAIR_MULTIFRAME_TIFF)
COMPRESS_LZW_TOKEN = normalize_repair_issue(REPAIR_COMPRESS_LZW)


# Separator between the place and the document type in a document title.
# A plain hyphen-minus, deliberately: an em dash had crept into the scanner's
# copy of this format string while both assignment paths used "-", so the same
# document was titled differently depending on which one created it.
DOC_TITLE_SEP = " - "


def format_doc_title(place: str, doc_type_code: str) -> str:
    """Build a document title: "<place> - <document type description>".

    The single definition of the format. It was inlined at three call sites,
    which is how the separators drifted apart in the first place. An
    unrecognised 2-letter code shows itself; an absent one reads
    "Uncategorized".
    """
    description = DOC_TYPES.get(doc_type_code, doc_type_code or "Uncategorized")
    return f"{place}{DOC_TITLE_SEP}{description}"


# Place property keys shared by the validator output, the cdash_place working
# table, and the cdash_place_cache table.
PLACE_PROP_KEYS = (
    "place_item", "place_name",
    "place_type", "house_num", "street_name", "street_sort",
    "neighborhood", "chc_dist", "item_set_ids", "lat", "lon",
)


# Omeka S API roots. The user's choice is persisted by the GUI (Digester >
# Remote Repo…); these are the presets and the fallback.
DEFAULT_API_BASE = "https://cdash.cambridgema.gov/api"
STAGE_API_BASE = "https://chcomekastage.azurewebsites.net/api"


def normalize_api_base(url) -> str:
    """Canonical API root: no trailing slash, always ending in ``/api``.

    Accepts the site root (``https://host``) or the API root, with or without
    a trailing slash. Empty/None gives DEFAULT_API_BASE.
    """
    url = (url or "").strip().rstrip("/")
    if not url:
        return DEFAULT_API_BASE
    if not url.endswith("/api"):
        url += "/api"
    return url

"""PdfToTiffsService — replace selected PDFs with one TIFF per page.

Same shape as RotateService. Optional and user-initiated (Media > PDF to
TIFFs), not driven by repair_issues, and deliberately allowed on Reject-flagged
PDFs: converting a non-PDF/A PDF to TIFF masters is the remedy for it. See
repair_media.pdf_to_tiffs for the extract-vs-render and naming rules.
"""

from typing import List

from ..constants import is_pdf_filename
from ..repair_media import pdf_to_tiffs


class PdfToTiffsService:
    def __init__(self, session, scan):
        self._session = session
        self._scan = scan

    def convertible_media_ids(self, media_ids: List[int]) -> List[int]:
        """The PDFs among media_ids. Reject-flagged PDFs are included."""
        db = self._session.db
        if not db:
            return []
        out = []
        for media_id in media_ids:
            row = db.get_media(media_id)
            if row and is_pdf_filename(row.filename):
                out.append(media_id)
        return out

    def convert_media_files(self, media_ids: List[int]):
        """Convert each selected PDF to TIFFs, then rescan affected folders.

        The rescan rebuilds the folder's documents from the new filenames, so a
        canonically named PDF becomes one image document of N pages under the
        same doc index.
        """
        session = self._session
        if not session.db:
            session.log("No open batch.", "error")
            return

        converted = failed = skipped = 0
        affected_folders: set = set()

        for media_id in media_ids:
            row = session.db.get_media(media_id)
            if not row:
                skipped += 1
                session.log(f"Media ID {media_id} not found.", "warning")
                continue
            if not is_pdf_filename(row.filename):
                skipped += 1
                session.log(f"Skipping {row.filename}: not a PDF.", "info")
                continue

            filepath = session.batch_path / row.filepath
            if not filepath.exists():
                failed += 1
                session.log(f"Cannot convert {row.filename}: file not found.",
                            "error")
                continue

            session.log(f"Converting {row.filename} to TIFFs…", "info")
            success, message, _paths = pdf_to_tiffs(
                filepath,
                catalog_path=session.catalog_path,
                repair_issues=row.repair_issues,
                format_issues=row.format_issues or "",
            )
            if success:
                converted += 1
                affected_folders.add(row.item_set_id)
                session.log(f"  {message}", "success")
            else:
                failed += 1
                session.log(f"  {message}", "error")

        session.log(
            f"PDF to TIFFs complete: {converted} converted, {failed} failed, "
            f"{skipped} skipped.",
            "info",
        )
        session.collect_and_store_counts()

        for item_set_id in affected_folders:
            self._scan.rescan_folder(item_set_id)

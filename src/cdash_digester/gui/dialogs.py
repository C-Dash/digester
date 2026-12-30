"""
Modal dialogs

Self-contained QDialog subclasses with no coupling to MainWindow: they collect
input (or show information) and expose the result as properties.
"""

from html import escape
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QDialogButtonBox, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QRadioButton,
    QTextEdit, QVBoxLayout,
)

from .. import __build_date__, __version__
from ..pdf_report import NOT_VALIDATION
from ..constants import (
    DEFAULT_API_BASE, DOC_TYPES, STAGE_API_BASE, normalize_api_base,
)


class AssignDialog(QDialog):
    """Collect place ID, document type, and page-grouping choice."""

    def __init__(self, count: int, parent=None, has_pdf: bool = False):
        super().__init__(parent)
        self.setWindowTitle("Assign Metadata")
        self.setMinimumWidth(380)

        layout = QFormLayout(self)

        header = QLabel(f"{count} media file{'s' if count != 1 else ''} selected")
        header.setStyleSheet("font-weight: bold;")
        layout.addRow(header)

        self._place_edit = QLineEdit()
        self._place_edit.setPlaceholderText("No Change")
        layout.addRow("Place ID:", self._place_edit)

        self._type_combo = QComboBox()
        self._type_combo.addItem("— No Change —", None)
        for code, desc in DOC_TYPES.items():
            self._type_combo.addItem(f"{code} — {desc}", code)
        layout.addRow("Document Type:", self._type_combo)

        layout.addRow(QLabel("Grouping:"))
        self._multi  = QRadioButton("All files are pages of one document")
        self._single = QRadioButton("Each file is a separate single-page document")
        layout.addRow("", self._multi)
        # A PDF is a paginated document already, so it can never be one page
        # among several. With one in the selection the multi-page choice is not
        # merely refused by AssignmentService — it is unreachable here, and
        # says why rather than leaving a dead control.
        if has_pdf and count > 1:
            self._multi.setEnabled(False)
            self._single.setChecked(True)
            why = QLabel("Selection contains a PDF — a PDF is always its "
                         "own document.")
            why.setWordWrap(True)
            why.setStyleSheet("color: #777;")
            layout.addRow("", why)
        else:
            self._multi.setChecked(True)
        layout.addRow("", self._single)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    @property
    def place_is_no_change(self) -> bool:
        return self._place_edit.text().strip() == ""

    @property
    def place_id(self) -> Optional[int]:
        try:
            return int(self._place_edit.text().strip())
        except ValueError:
            return None

    @property
    def doc_type_code(self) -> str:
        return self._type_combo.currentData()

    @property
    def is_multi_page(self) -> bool:
        return self._multi.isChecked()


class AboutDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("About CDASH Presort Digester")
        self.setMinimumWidth(300)
        layout = QVBoxLayout(self)
        title = QLabel("<b>CDASH Presort Digester</b>")
        layout.addWidget(title)
        layout.addWidget(QLabel(f"Version: {__version__}"))
        layout.addWidget(QLabel(f"Build date: {__build_date__}"))
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class PdfReportDialog(QDialog):
    """Shows a pdf_report.PdfReport. Not modal, so two can be compared."""

    def __init__(self, report, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle(f"PDF Archival Info — {report.filename}")
        self.resize(720, 600)
        self._report = report

        layout = QVBoxLayout(self)
        name = QLabel(report.filename)
        name.setStyleSheet("font-weight: bold;")
        summary = QLabel("  ·  ".join(report.summary))
        for label in (name, summary):
            label.setTextFormat(Qt.PlainText)    # both come from the file
            label.setWordWrap(True)
            layout.addWidget(label)

        self._body = QTextEdit()
        self._body.setReadOnly(True)
        self._body.setHtml(self._html(report))
        layout.addWidget(self._body, 1)

        note = QLabel(NOT_VALIDATION)
        note.setWordWrap(True)
        note.setStyleSheet("color: #777;")
        layout.addWidget(note)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        copy = buttons.addButton("Copy", QDialogButtonBox.ActionRole)
        copy.clicked.connect(self._copy)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @staticmethod
    def _html(report) -> str:
        def section(heading, lines, color=None):
            style = f' style="color:{color}"' if color else ""
            items = "<br>".join(escape(line) for line in lines)
            return f"<h4>{escape(heading)}</h4><p{style}>{items}</p>"

        parts = [section("Points to check", report.concerns, "#b00020")
                 if report.concerns
                 else section("Points to check", ["None found."])]
        parts += [section(h, lines) for h, lines in report.sections]
        return "".join(parts)

    def _copy(self):
        QApplication.clipboard().setText(self._report.to_text())


class RemoteRepoDialog(QDialog):
    """Choose the Omeka S API root the validator queries.

    The URL is editable; Production and Stage are offered as presets. Test
    probes the server and reports its Mapping module version. Accepting with a
    failed (or Mapping 1.x) probe asks for confirmation but is allowed, since
    a server may be only temporarily unreachable. ``probe_fn(url) -> (ok,
    message)`` is supplied by the caller (Digester.probe_remote), and the
    caller persists ``api_base`` — this dialog touches neither network nor
    settings itself.
    """

    PRESETS = (DEFAULT_API_BASE, STAGE_API_BASE)

    def __init__(self, probe_fn, current: Optional[str] = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Remote Repo")
        self.setMinimumWidth(520)
        self._probe = probe_fn
        self._probe_ok: Optional[bool] = None   # None = not tested yet
        self._probe_msg = ""

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(
            "Omeka S API root used to validate folders and places.\n"
            "Saved as the default for future batches."))

        self._url = QComboBox()
        self._url.setEditable(True)
        self._url.addItems(self.PRESETS)    # Production, Stage
        self._url.setEditText(normalize_api_base(current))
        self._url.editTextChanged.connect(self._on_edited)

        row = QHBoxLayout()
        row.addWidget(self._url, 1)
        test = QPushButton("Test")
        test.clicked.connect(self._run_probe)
        row.addWidget(test)
        layout.addLayout(row)

        self._result = QLabel("")
        self._result.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self._result)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @property
    def api_base(self) -> str:
        return normalize_api_base(self._url.currentText())

    def _on_edited(self, _text):
        self._probe_ok = None
        self._result.setText("")

    def _run_probe(self) -> bool:
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            ok, msg = self._probe(self.api_base)
        finally:
            QApplication.restoreOverrideCursor()
        self._probe_ok, self._probe_msg = ok, msg
        colour = "#1a7f37" if ok else "#b42318"
        self._result.setText(f'<span style="color:{colour}">{msg}</span>')
        return ok

    def _on_accept(self):
        ok = self._probe_ok if self._probe_ok is not None else self._run_probe()
        if not ok:
            resp = QMessageBox.question(
                self, "Remote Repo",
                f"{self.api_base} did not pass the check:\n\n"
                f"{self._probe_msg}\n\n"
                "Use it anyway?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if resp != QMessageBox.Yes:
                return
        self.accept()

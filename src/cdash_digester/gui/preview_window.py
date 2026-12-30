"""
Preview Window

A read-only, full-resolution viewer for the image files of the selected folder.
It stays open beside the main window and follows folder changes and rescans.

Files are read into memory in one go and closed before decoding, so the viewer
holds no lock that would stop the digester renaming or moving a file. Decoding
runs on a background thread, one image at a time; only the image on screen is
kept. While the main window runs an operation (``set_paused``), no file is read.

PDFs are not shown: they have their own pop-up.
"""

import io
import queue
import threading
from pathlib import Path

from PIL import Image, ImageOps

from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QImage, QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import (
    QGraphicsItem, QGraphicsScene, QGraphicsView, QHBoxLayout, QLabel,
    QPushButton, QStackedWidget, QVBoxLayout, QWidget,
)

from ..constants import is_pdf_filename
from ..models import split_format_issues

_MAX_ZOOM = 16.0
_ZOOM_STEP = 1.25
_POLL_MS = 15               # how often a finished load is looked for
_SMALLEST_LEVEL = 1024      # stop halving once the long side is this small


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def _to_8bit(img: Image.Image) -> Image.Image:
    """An L or RGB copy for display. Transparency is shown over white."""
    if img.mode in ("L", "RGB"):
        return img
    if img.mode == "1":
        return img.convert("L")
    if img.mode.startswith("I;16"):
        # convert("L") clips 16-bit values to 255 instead of scaling them.
        return img.convert("I").point(lambda v: v * (1 / 256)).convert("L")
    if img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info:
        rgba = img.convert("RGBA")
        base = Image.new("RGB", rgba.size, "white")
        base.paste(rgba, mask=rgba.getchannel("A"))
        return base
    return img.convert("RGB")


def _to_qimage(img: Image.Image) -> tuple:
    """(QImage, its pixel buffer). QImage does not copy or own the buffer, so
    the two must be kept together."""
    data = img.tobytes()
    gray = img.mode == "L"
    qimage = QImage(data, img.width, img.height,
                    img.width * (1 if gray else 3),
                    QImage.Format_Grayscale8 if gray else QImage.Format_RGB888)
    return qimage, data


def load_levels(filepath: Path) -> list:
    """Decode an image upright at full size, then at 1/2, 1/4, … of it.

    Drawing a large image much smaller than its size makes Qt skip pixels,
    which leaves thin lines and text ragged; the view draws from the nearest
    larger level instead. The extra levels add a third to the memory used.
    """
    data = io.BytesIO(filepath.read_bytes())
    with Image.open(data) as img:
        img = _to_8bit(ImageOps.exif_transpose(img))
        levels = [_to_qimage(img)]
        while max(img.size) > _SMALLEST_LEVEL:
            img = img.reduce(2)
            levels.append(_to_qimage(img))
    return levels


def _signature(path: Path):
    """Identifies a file's identity and content, or None if it is gone.
    The inode (file index on NTFS) survives a rename."""
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def _load_into(results: queue.SimpleQueue, request: int, path: Path):
    """Background thread: load path and put the outcome in results."""
    levels, error = None, ""
    try:
        levels = load_levels(path)
    except Exception as exc:
        error = str(exc) or type(exc).__name__
    results.put((request, levels, error))


# ---------------------------------------------------------------------------
# View
# ---------------------------------------------------------------------------

class _ImageItem(QGraphicsItem):
    def __init__(self, levels: list):
        super().__init__()
        self._levels = levels
        self.setFlag(QGraphicsItem.ItemUsesExtendedStyleOption)

    def boundingRect(self):
        full = self._levels[0][0]
        return QRectF(0, 0, full.width(), full.height())

    def paint(self, painter, option, widget=None):
        bounds = self.boundingRect()
        scale = painter.deviceTransform().m11()      # device px per image px
        needed = bounds.width() * scale
        image = self._levels[0][0]
        for level, _data in self._levels[1:]:
            if level.width() < needed:
                break
            image = level
        target = option.exposedRect.intersected(bounds)
        sx, sy = image.width() / bounds.width(), image.height() / bounds.height()
        source = QRectF(target.x() * sx, target.y() * sy,
                        target.width() * sx, target.height() * sy)
        # Above 100% show real pixels, not interpolated ones.
        painter.setRenderHint(QPainter.SmoothPixmapTransform, scale < 1)
        painter.drawImage(target, image, source)


class _ImageView(QGraphicsView):
    """Fit / zoom / pan. zoom is screen pixels per image pixel, so 1.0 is
    true 100% whatever the Windows display scaling."""

    zoom_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self))
        self.setBackgroundBrush(Qt.darkGray)
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.NoAnchor)    # see _apply
        self.setFocusPolicy(Qt.NoFocus)      # keys belong to the window
        self._item = None
        self.fitted = True

    @property
    def zoom(self) -> float:
        return self.transform().m11() * self.devicePixelRatioF()

    def show_levels(self, levels):
        self.clear()
        self._item = _ImageItem(levels)
        self.scene().addItem(self._item)
        self.scene().setSceneRect(self._item.boundingRect())
        self.fit()

    def clear(self):
        self.scene().clear()
        self._item = None

    def _fit_zoom(self) -> float:
        r = self._item.boundingRect()
        # maximumViewportSize: the size without scroll bars, so their coming
        # and going cannot change the answer.
        size = self.maximumViewportSize()
        return (min(size.width() / r.width(), size.height() / r.height())
                * self.devicePixelRatioF())

    def fit(self):
        """Whole image in the window; a small image is not enlarged."""
        if self._item is None:
            return
        self._apply(min(self._fit_zoom(), 1.0))
        self.fitted = True

    def set_zoom(self, zoom: float, at=None):
        """Zoom about a viewport point, by default the window's centre."""
        if self._item is None:
            return
        low = min(self._fit_zoom(), 1.0)
        if zoom <= low:
            self.fit()
            return
        self._apply(min(zoom, _MAX_ZOOM), at)
        self.fitted = False

    def _apply(self, zoom: float, at=None):
        # Keeps the image point under `at` where it is. Qt's own anchors lose
        # it when zooming in from a view that had nothing to scroll.
        middle = self.viewport().rect().center()
        at = at or middle
        point = self.mapToScene(at)
        factor = zoom / self.zoom
        self.scale(factor, factor)
        self.centerOn(point + self.mapToScene(middle) - self.mapToScene(at))
        self.zoom_changed.emit()

    def wheelEvent(self, event):
        self.set_zoom(self.zoom * _ZOOM_STEP ** (event.angleDelta().y() / 120),
                      event.position().toPoint())
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if self.fitted:
            self.set_zoom(1.0, event.position().toPoint())
        else:
            self.fit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.fitted:
            self.fit()


# ---------------------------------------------------------------------------
# Window
# ---------------------------------------------------------------------------

class PreviewWindow(QWidget):

    def __init__(self, parent=None):
        super().__init__(parent, Qt.Window)
        self.setWindowTitle("Preview")
        self.resize(1000, 800)

        self._rows: list = []
        self._root = Path()
        self._index = -1
        self._shown_sig = None      # signature of the file on screen/loading
        self._request = 0           # newest request; older results are dropped
        self._loading = False
        self._pending = False       # load the current row when possible
        self._paused = False

        self.view = _ImageView()
        self.message = QLabel(alignment=Qt.AlignCenter)
        self.message.setWordWrap(True)
        self._stack = QStackedWidget()
        self._stack.addWidget(self.view)
        self._stack.addWidget(self.message)

        self.info = QLabel()
        self.issues = QLabel()
        self.issues.setStyleSheet("color: #b00020;")
        for label in (self.info, self.issues):
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)

        buttons = QHBoxLayout()
        self._prev = self._button("◀ Previous", lambda: self.step(-1), buttons)
        self._next = self._button("Next ▶", lambda: self.step(1), buttons)
        buttons.addStretch(1)
        self._button("Fit", self.view.fit, buttons)
        self._button("100%", lambda: self.view.set_zoom(1.0), buttons)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.addWidget(self._stack, 1)
        layout.addWidget(self.info)
        layout.addWidget(self.issues)
        layout.addLayout(buttons)

        for keys, slot in (
            (("Left", "PgUp"), lambda: self.step(-1)),
            (("Right", "PgDown"), lambda: self.step(1)),
            (("+", "="), lambda: self.view.set_zoom(self.view.zoom * _ZOOM_STEP)),
            (("-",), lambda: self.view.set_zoom(self.view.zoom / _ZOOM_STEP)),
            (("F", "0"), self.view.fit),
            (("1",), lambda: self.view.set_zoom(1.0)),
            (("Esc", "Space"), self.close),
        ):
            for key in keys:
                QShortcut(QKeySequence(key), self, activated=slot)

        self.view.zoom_changed.connect(self._update_info)

        # The loading thread only ever touches this queue. Emitting a signal
        # from it can crash the process if the window is destroyed meanwhile.
        self._results = queue.SimpleQueue()     # (request, levels or None, error)
        self._poll = QTimer(self, interval=_POLL_MS)
        self._poll.timeout.connect(self._collect)

    @staticmethod
    def _button(text, slot, layout):
        button = QPushButton(text)
        button.setFocusPolicy(Qt.NoFocus)    # or Space would press it
        button.clicked.connect(lambda: slot())
        layout.addWidget(button)
        return button

    # ------------------------------------------------------------ public API

    @property
    def current_row(self):
        return self._rows[self._index] if 0 <= self._index < len(self._rows) else None

    def show_media(self, rows, batch_root: Path, media_id: int):
        """Open (or bring forward) the window on one file of a folder."""
        self._set_rows(rows, batch_root)
        self._index = next((i for i, r in enumerate(self._rows)
                            if r.media_id == media_id), -1)
        self.show()
        self.raise_()
        self.activateWindow()
        self._show_current()

    def refresh(self, rows, batch_root: Path):
        """The main window reloaded its folder: keep showing the same file.

        A rescan gives every row a new media_id and may rename files, so the
        file is found again by its identity on disk, then by its path (a repair
        replaces the file under the same name). If it is gone, stay at the same
        position; in another folder, start at the first image.
        """
        if not self.isVisible():
            return
        old, old_path, old_index = self.current_row, self._path(), self._index
        inode = self._shown_sig[0] if self._shown_sig else None
        self._set_rows(rows, batch_root)

        paths = [self._root / (r.filepath or "") for r in self._rows]
        inodes = [(_signature(p) or (None,))[0] for p in paths]
        if inode is not None and inode in inodes:
            self._index = inodes.index(inode)
        elif old_path in paths:
            self._index = paths.index(old_path)
        elif (old and self._rows
              and self._rows[0].item_set_id == old.item_set_id):
            self._index = min(old_index, len(self._rows) - 1)
        else:
            self._index = 0 if self._rows else -1
        self._show_current()

    def set_paused(self, paused: bool):
        """Hold off reading files while an operation may be renaming them."""
        self._paused = paused
        if not paused:
            self._start_pending()

    def step(self, delta: int):
        index = self._index + delta
        if 0 <= index < len(self._rows):
            self._index = index
            self._show_current()

    # -------------------------------------------------------------- internals

    def _set_rows(self, rows, batch_root):
        self._rows = [r for r in rows if not is_pdf_filename(r.filename)]
        self._root = Path(batch_root)

    def _path(self):
        row = self.current_row
        return self._root / (row.filepath or "") if row else None

    def _show_message(self, text: str):
        self.message.setText(text)
        self._stack.setCurrentWidget(self.message)

    def _show_current(self):
        self._update_info()
        path = self._path()
        if path is None:
            self._forget()
            self._show_message("No images in this folder.")
            return
        sig = _signature(path)
        if sig is not None and sig == self._shown_sig:
            return                      # unchanged: keep the zoom and position
        self._forget()
        self._shown_sig = sig
        self._pending = True
        self._show_message("Loading…")
        self._start_pending()

    def _forget(self):
        """Drop the image and disown any load in progress."""
        self._request += 1
        self._pending = False
        self._shown_sig = None
        self.view.clear()

    def _start_pending(self):
        # One decode at a time: holding an arrow key must not stack up several
        # 108 MP images in memory. _on_loaded starts the next.
        if not self._pending or self._loading or self._paused:
            return
        self._pending = False
        self._loading = True
        # Read the signature now: a rename or repair may have run since.
        self._shown_sig = _signature(self._path())
        threading.Thread(target=_load_into, daemon=True,
                         args=(self._results, self._request, self._path())).start()
        self._poll.start()

    def _collect(self):
        try:
            result = self._results.get_nowait()
        except queue.Empty:
            return
        self._poll.stop()
        self._on_loaded(*result)

    def _on_loaded(self, request: int, levels, error: str):
        self._loading = False
        if request == self._request:
            if levels is None:
                self._show_message(f"This file cannot be shown.\n\n{error}")
            else:
                self._stack.setCurrentWidget(self.view)
                self.view.show_levels(levels)
            self._update_info()
        self._start_pending()

    def _update_info(self):
        row = self.current_row
        self._prev.setEnabled(self._index > 0)
        self._next.setEnabled(0 <= self._index < len(self._rows) - 1)
        if row is None:
            self.setWindowTitle("Preview")
            self.info.clear()
            self.issues.clear()
            return
        self.setWindowTitle(f"Preview — {row.filename}")
        parts = [row.filename]
        if row.pixel_width and row.pixel_height:
            parts.append(f"{row.pixel_width} × {row.pixel_height}")
        if row.format:
            parts.append(row.format)
        if self._stack.currentWidget() is self.view:
            parts.append(f"{self.view.zoom:.0%}")
        parts.append(f"{self._index + 1} of {len(self._rows)}")
        self.info.setText("   ·   ".join(parts))

        reasons = [row.filename_issues, row.repair_issues,
                   *split_format_issues(row.format_issues)]
        text = "; ".join(r for r in reasons if r)
        self.issues.setText("" if row.ready else f"Not ready: {text}" if text
                            else "Not ready")
        self.issues.setVisible(not row.ready)

    def closeEvent(self, event):
        self._forget()                  # release the image's memory
        super().closeEvent(event)

"""Full-size preview: decoding, zoom, stepping, and following a rescan."""

import threading

import pytest
from PIL import Image
from PySide6.QtCore import QObject, QPoint, Qt

from cdash_digester.gui.main_window import MainWindow
from cdash_digester.gui.preview_window import PreviewWindow, load_levels
from cdash_digester.gui.thumbnail_pane import ThumbnailPane
from cdash_digester.models import MediaWithDoc


def _row(media_id, filename, **kw):
    return MediaWithDoc.from_row({
        "media_id": media_id, "item_set_id": 101, "filename": filename,
        "filepath": filename, "ready": True, **kw})


def _save(path, color, size=(300, 200), **kw):
    Image.new("RGB", size, color).save(path, **kw)


@pytest.fixture
def win(qtbot):
    w = PreviewWindow()
    qtbot.addWidget(w)
    return w


def _color(win):
    c = win.view._item._levels[0][0].pixelColor(5, 5)
    return c.red(), c.green(), c.blue()


def _wait(qtbot, win):
    qtbot.waitUntil(lambda: win.view._item is not None)


# ---------------------------------------------------------------- decoding

@pytest.mark.parametrize("mode,color,expected", [
    ("RGB", (10, 20, 30), (10, 20, 30)),
    ("L", 77, (77, 77, 77)),
    ("1", 1, (255, 255, 255)),
    ("RGBA", (0, 0, 0, 0), (255, 255, 255)),        # transparent over white
    ("CMYK", (0, 0, 0, 0), (255, 255, 255)),
])
def test_modes_are_shown_as_8bit(tmp_path, mode, color, expected):
    p = tmp_path / "a.tif"
    Image.new(mode, (7, 5), color).save(p)
    ((image, _),) = load_levels(p)
    assert (image.width(), image.height()) == (7, 5)
    c = image.pixelColor(3, 3)
    assert (c.red(), c.green(), c.blue()) == expected


def test_16bit_gray_is_scaled_not_clipped(tmp_path):
    p = tmp_path / "a.tif"
    Image.frombytes("I;16", (7, 5), b"\x00\x80" * 35).save(p)
    ((image, _),) = load_levels(p)
    assert image.pixelColor(3, 3).red() == 128


def test_exif_orientation_is_applied(tmp_path):
    p = tmp_path / "a.jpg"
    exif = Image.Exif()
    exif[274] = 6
    _save(p, "red", size=(30, 20), exif=exif)
    ((image, _),) = load_levels(p)
    assert (image.width(), image.height()) == (20, 30)


def test_large_images_get_reduced_levels(tmp_path):
    p = tmp_path / "a.tif"
    _save(p, "red", size=(3000, 1500))
    assert [q.width() for q, _ in load_levels(p)] == [3000, 1500, 750]


# ------------------------------------------------------------- the window

def test_step_skips_pdfs_and_stops_at_the_ends(qtbot, win, tmp_path):
    _save(tmp_path / "a.tif", (255, 0, 0))
    _save(tmp_path / "c.tif", (0, 0, 255))
    rows = [_row(1, "a.tif"), _row(2, "b.pdf"), _row(3, "c.tif")]
    win.show_media(rows, tmp_path, 1)
    _wait(qtbot, win)
    assert _color(win) == (255, 0, 0)
    win.step(-1)
    assert win.current_row.media_id == 1
    win.step(1)
    _wait(qtbot, win)
    assert win.current_row.media_id == 3 and _color(win) == (0, 0, 255)
    win.step(1)
    assert win.current_row.media_id == 3


def test_fast_stepping_ends_on_the_last_image(qtbot, win, tmp_path):
    rows = []
    for i in range(6):
        _save(tmp_path / f"{i}.tif", (i * 40, 0, 0))
        rows.append(_row(i, f"{i}.tif"))
    win.show_media(rows, tmp_path, 0)
    for _ in range(5):
        win.step(1)
    _wait(qtbot, win)
    qtbot.waitUntil(lambda: not win._loading)
    assert _color(win) == (200, 0, 0)


def test_zoom_100_percent_and_fit(qtbot, win, tmp_path):
    _save(tmp_path / "a.tif", "red", size=(4000, 3000))
    win.show_media([_row(1, "a.tif")], tmp_path, 1)
    _wait(qtbot, win)
    assert win.view.fitted and win.view.zoom < 1
    fitted = win.view.zoom
    win.view.set_zoom(1.0)
    assert win.view.zoom == pytest.approx(1.0) and "100%" in win.info.text()
    centre = win.view.mapToScene(win.view.viewport().rect().center())
    assert abs(centre.x() - 2000) < 10 and abs(centre.y() - 1500) < 10
    at = QPoint(200, 150)                # zooming at a point keeps it there
    before = win.view.mapToScene(at)
    win.view.set_zoom(2.0, at)
    after = win.view.mapToScene(at)
    assert abs(after.x() - before.x()) < 5 and abs(after.y() - before.y()) < 5
    win.view.set_zoom(0.0001)
    assert win.view.fitted and win.view.zoom == pytest.approx(fitted)
    win.view.grab()                      # exercises paint()


def test_unreadable_file_says_so(qtbot, win, tmp_path):
    (tmp_path / "a.tif").write_bytes(b"not an image")
    row = _row(1, "a.tif", ready=False, filename_issues="Needs Doc Type")
    win.show_media([row], tmp_path, 1)
    qtbot.waitUntil(lambda: "cannot be shown" in win.message.text())
    assert "Needs Doc Type" in win.issues.text()


def test_file_is_not_locked_while_shown(qtbot, win, tmp_path):
    _save(tmp_path / "a.tif", "red")
    win.show_media([_row(1, "a.tif")], tmp_path, 1)
    _wait(qtbot, win)
    (tmp_path / "a.tif").rename(tmp_path / "b.tif")


def test_refresh_follows_a_renamed_file_and_keeps_the_zoom(qtbot, win, tmp_path):
    _save(tmp_path / "a.tif", (255, 0, 0), size=(3000, 3000))
    _save(tmp_path / "b.tif", (0, 0, 255))
    win.show_media([_row(1, "a.tif"), _row(2, "b.tif")], tmp_path, 1)
    _wait(qtbot, win)
    win.view.set_zoom(1.0)
    (tmp_path / "a.tif").rename(tmp_path / "z.tif")
    win.refresh([_row(8, "b.tif"), _row(9, "z.tif")], tmp_path)
    assert win.current_row.media_id == 9
    assert win.view.zoom == pytest.approx(1.0)


def test_refresh_reloads_a_changed_file_once_unpaused(qtbot, win, tmp_path):
    _save(tmp_path / "a.tif", (255, 0, 0))
    win.show_media([_row(1, "a.tif")], tmp_path, 1)
    _wait(qtbot, win)
    win.set_paused(True)
    _save(tmp_path / "a.tif", (0, 255, 0), size=(200, 300))
    win.refresh([_row(5, "a.tif")], tmp_path)
    assert win._loading is False         # nothing is read while paused
    win.set_paused(False)
    _wait(qtbot, win)
    assert _color(win) == (0, 255, 0)


def test_refresh_when_the_file_is_gone(qtbot, win, tmp_path):
    _save(tmp_path / "a.tif", (255, 0, 0))
    _save(tmp_path / "b.tif", (0, 0, 255))
    win.show_media([_row(1, "a.tif"), _row(2, "b.tif")], tmp_path, 1)
    _wait(qtbot, win)
    (tmp_path / "a.tif").unlink()
    win.refresh([_row(3, "b.tif")], tmp_path)
    assert win.current_row.media_id == 3
    win.refresh([], tmp_path)
    assert "No images" in win.message.text()


def test_closing_releases_the_image(qtbot, win, tmp_path):
    _save(tmp_path / "a.tif", "red")
    win.show_media([_row(1, "a.tif")], tmp_path, 1)
    _wait(qtbot, win)
    win.close()
    assert win.view._item is None


# ------------------------------------------------------------ main window

def test_double_click_on_a_thumbnail_asks_to_open_it(qtbot, tmp_path):
    pane = ThumbnailPane()
    qtbot.addWidget(pane)
    pane.load_media([_row(7, "a.tif")], tmp_path)
    with qtbot.waitSignal(pane.open_requested) as sig:
        qtbot.mouseDClick(pane._widgets[7], Qt.LeftButton)
    assert sig.args == [7]


def test_preview_action_follows_the_selection(qtbot, tmp_path):
    win = MainWindow()
    qtbot.addWidget(win)
    _save(tmp_path / "a.tif", "red")
    win.batch_root = tmp_path
    win._rows = [_row(1, "a.tif"), _row(2, "b.pdf")]
    win._all_pdf_ids = {2}
    win.media_table.load_media(win._rows)

    win.media_table.selectRow(1)
    assert not win._act_preview.isEnabled()      # a PDF
    win.media_table.selectRow(0)
    assert win._act_preview.isEnabled()
    win._act_preview.trigger()
    assert win.preview.isVisible()
    assert win.preview.current_row.media_id == 1
    _wait(qtbot, win.preview)


def test_loading_thread_never_holds_the_window(qtbot, tmp_path, monkeypatch):
    """Emitting a signal from the thread crashed the process when the window
    was destroyed at that moment. Too rare to reproduce here, so check that
    the thread is given nothing belonging to Qt."""
    p = tmp_path / "a.tif"
    _save(p, "red")
    started = []

    class Recorder(threading.Thread):
        def __init__(self, target, args, **kw):
            started.append((target, args))
            super().__init__(target=target, args=args, **kw)

    monkeypatch.setattr(threading, "Thread", Recorder)
    win = PreviewWindow()
    qtbot.addWidget(win)
    win.show_media([_row(1, "a.tif")], tmp_path, 1)
    qtbot.waitUntil(lambda: not win._loading)
    ((target, args),) = started
    assert not hasattr(target, "__self__")
    assert not any(isinstance(a, QObject) for a in args)

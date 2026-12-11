import math
import os
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPointF, QSettings, Qt
from PySide6.QtGui import QFocusEvent, QKeyEvent, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from pypdf import PdfWriter

from glyph_desktop.annotations import (
    Ellipse,
    ELLIPSE_COLOR,
    ELLIPSE_WIDTH,
    RECTANGLE_COLOR,
    RECTANGLE_WIDTH,
)
from glyph_desktop.document_state import DocumentState
from glyph_desktop.reader import Document, Reader
from glyph_desktop.settings import Settings
from glyph_desktop.theme import ThemeManager
from glyph_desktop.window import MainWindow
from test_links import write_link_pdf


def write_blank_pdf(path, pages=3):
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    with path.open("wb") as output:
        writer.write(output)


def _is_ellipse_red(color):
    return color.red() > 160 and color.red() > color.green() * 1.3


class EllipseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "blank.pdf"
        write_blank_pdf(self.path)
        self.document = Document()
        self.reader = Reader(self.document)
        self.reader.resize(900, 700)
        self.reader.show()
        self.assertIsNone(self.document.open(self.path))
        self.document.set_zoom("Manual", 0.5)
        self.app.processEvents()
        self.view = self.reader.page_view
        self.annotations = self.reader.annotations

    def tearDown(self):
        self.document.close()
        self.reader.close()
        self.reader.deleteLater()
        self.document.deleteLater()
        self.app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.temp.cleanup()

    def viewport_point(self, page, x, y):
        return self.view.pdf_to_viewport(page, QPointF(x, y)).toPoint()

    def drag(self, page, start, end):
        start_pos = self.viewport_point(page, *start)
        end_pos = self.viewport_point(page, *end)
        QTest.mousePress(self.view.viewport(), Qt.MouseButton.LeftButton, pos=start_pos)
        event = QMouseEvent(QEvent.Type.MouseMove, QPointF(end_pos),
                            Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton,
                            Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(self.view.viewport(), event)
        QTest.mouseRelease(self.view.viewport(), Qt.MouseButton.LeftButton, pos=end_pos)
        self.app.processEvents()

    def activate_ellipse(self):
        if not self.view.ellipse_mode:
            self.reader.ellipse_action.trigger()
        self.assertTrue(self.view.ellipse_mode)

    def test_model_normalizes_and_rejects_invalid_geometry(self):
        elliptical = self.annotations.add_ellipse(0, (240, 180, 100, 100))
        circular = self.annotations.add_ellipse(0, (300, 200, 380, 280))
        self.assertIsInstance(elliptical, Ellipse)
        self.assertEqual(elliptical.kind, "ellipse")
        self.assertEqual(elliptical.page, 0)
        self.assertEqual(elliptical.generation, self.document.generation)
        self.assertEqual(elliptical.rect, (100.0, 100.0, 240.0, 180.0))
        self.assertEqual(circular.rect, (300.0, 200.0, 380.0, 280.0))
        self.assertNotEqual(elliptical.id, circular.id)
        self.assertEqual(ELLIPSE_COLOR, RECTANGLE_COLOR)
        self.assertEqual(ELLIPSE_WIDTH, RECTANGLE_WIDTH)
        with self.assertRaises(FrozenInstanceError):
            elliptical.rect = (1, 1, 2, 2)

        invalid = (
            (1, 1, 1, 2), (1, 1, 2, 1),
            (float("nan"), 1, 2, 2), (1, float("inf"), 2, 2),
            (1, 1, float("-inf"), 2), (1, 1, 10**10000, 2),
            ("1", 1, 2, 2), (True, 1, 2, 2),
            (1, 1, 900, 2), (-1, 1, 2, 2),
            (1, 1, 2, 850), (1, -0.5, 2, 2),
        )
        for rect in invalid:
            with self.subTest(rect=rect):
                self.assertIsNone(self.annotations.add_ellipse(0, rect))
        self.assertIsNone(self.annotations.add_ellipse(True, (1, 1, 2, 2)))
        self.assertIsNone(self.annotations.add_ellipse(-1, (1, 1, 2, 2)))
        self.assertIsNone(self.annotations.add_ellipse(10, (1, 1, 2, 2)))

    def test_drag_directions_and_degenerate_gestures_create_nothing(self):
        self.activate_ellipse()
        for start, end in (
            ((100, 100), (180, 160)),
            ((180, 100), (100, 160)),
            ((100, 160), (180, 100)),
            ((180, 160), (100, 100)),
        ):
            with self.subTest(start=start, end=end):
                before = len(self.annotations.items)
                self.drag(0, start, end)
                self.assertEqual(len(self.annotations.items), before + 1)
                self.assertEqual(self.annotations.items[-1].kind, "ellipse")
                self.assertEqual(self.annotations.items[-1].rect,
                                 (100.0, 100.0, 180.0, 160.0))

        count = len(self.annotations.items)
        click = self.viewport_point(0, 250, 250)
        QTest.mouseClick(self.view.viewport(), Qt.MouseButton.LeftButton, pos=click)
        self.assertEqual(len(self.annotations.items), count)

        # Degenerate zero-height and zero-width drags exceed startDragDistance yet create nothing.
        self.drag(0, (100, 220), (260, 220))
        self.drag(0, (220, 100), (220, 260))
        self.assertEqual(len(self.annotations.items), count)

    def test_preview_paints_unfilled_ellipse_and_escape_cancels(self):
        self.activate_ellipse()
        start = self.viewport_point(0, 100, 100)
        end = self.viewport_point(0, 300, 260)
        QTest.mousePress(self.view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QApplication.sendEvent(self.view.viewport(), QMouseEvent(
            QEvent.Type.MouseMove, QPointF(end), Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
        self.app.processEvents()
        self.assertTrue(self.view.ellipse_drawing)
        self.assertEqual(self.annotations.items, ())

        image = self.view.viewport().grab().toImage()
        top_mid = self.viewport_point(0, 200, 100)
        center = self.viewport_point(0, 200, 180)
        corner = self.viewport_point(0, 100, 100)

        outline_hits = sum(
            1
            for y in range(max(0, top_mid.y() - 4), min(image.height(), top_mid.y() + 5))
            for x in range(max(0, top_mid.x() - 12), min(image.width(), top_mid.x() + 13))
            if _is_ellipse_red(image.pixelColor(x, y))
        )
        self.assertGreater(outline_hits, 0)
        self.assertFalse(_is_ellipse_red(image.pixelColor(center.x(), center.y())))
        self.assertFalse(_is_ellipse_red(image.pixelColor(corner.x(), corner.y())))

        QTest.keyClick(self.view.viewport(), Qt.Key.Key_Escape)
        self.assertFalse(self.view.ellipse_drawing)
        self.assertTrue(self.view.ellipse_mode)
        self.assertEqual(self.annotations.items, ())
        self.assertFalse(self.annotations.can_undo)

        # Second Escape exits ellipse mode cleanly.
        QTest.keyClick(self.view.viewport(), Qt.Key.Key_Escape)
        self.assertFalse(self.view.ellipse_mode)
        self.assertFalse(self.reader.ellipse_action.isChecked())

    def test_ellipse_escape_latch_and_undo_cancel_live_preview(self):
        self.activate_ellipse()
        start = self.viewport_point(0, 110, 120)
        end = self.viewport_point(0, 250, 220)
        QTest.mousePress(self.view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QApplication.sendEvent(self.view.viewport(), QMouseEvent(
            QEvent.Type.MouseMove, QPointF(end), Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
        self.assertTrue(self.view.ellipse_drawing)

        press = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape,
                          Qt.KeyboardModifier.NoModifier)
        repeat = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape,
                           Qt.KeyboardModifier.NoModifier, "", True, 2)
        self.assertTrue(self.view.handle_ellipse_escape(press))
        self.assertTrue(self.view.handle_ellipse_escape(repeat))
        self.assertFalse(self.view.ellipse_drawing)
        self.assertTrue(self.view.ellipse_mode)

        release = QKeyEvent(QEvent.Type.KeyRelease, Qt.Key.Key_Escape,
                            Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(self.view, release)
        self.assertFalse(self.view._escape_latch)

        # Undo while drawing discards the unfinished preview without touching history.
        QTest.mousePress(self.view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QApplication.sendEvent(self.view.viewport(), QMouseEvent(
            QEvent.Type.MouseMove, QPointF(end), Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
        self.assertTrue(self.view.ellipse_drawing)
        self.assertFalse(self.reader.undo_annotation())
        self.assertFalse(self.view.ellipse_drawing)
        self.assertEqual(self.annotations.items, ())

    def test_focus_loss_and_document_change_cancel_preview(self):
        self.activate_ellipse()
        start = self.viewport_point(0, 110, 120)
        end = self.viewport_point(0, 250, 220)
        QTest.mousePress(self.view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QApplication.sendEvent(self.view.viewport(), QMouseEvent(
            QEvent.Type.MouseMove, QPointF(end), Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
        QApplication.sendEvent(self.view, QFocusEvent(QEvent.Type.FocusOut))
        self.assertFalse(self.view.ellipse_drawing)

        QTest.mouseRelease(self.view.viewport(), Qt.MouseButton.LeftButton, pos=end)
        self.assertEqual(self.annotations.items, ())

        self.activate_ellipse()
        QTest.mousePress(self.view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QApplication.sendEvent(self.view.viewport(), QMouseEvent(
            QEvent.Type.MouseMove, QPointF(end), Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
        self.assertTrue(self.view.ellipse_drawing)
        self.assertIsNone(self.document.open(self.path))
        self.app.processEvents()
        self.assertFalse(self.view.ellipse_drawing)
        self.assertFalse(self.view.ellipse_mode)
        QTest.mouseRelease(self.view.viewport(), Qt.MouseButton.LeftButton, pos=end)
        self.assertEqual(self.annotations.items, ())

    def test_page_edges_are_clamped_to_origin_page(self):
        self.activate_ellipse()
        self.drag(0, (20, 30), (-60, -50))
        self.assertEqual(self.annotations.items[-1].rect, (0.0, 0.0, 20.0, 30.0))

        self.drag(0, (590, 760), (700, 880))
        self.assertEqual(self.annotations.items[-1].rect, (590.0, 760.0, 612.0, 792.0))

    def test_ellipse_outline_hit_detection_handles_circular_elongated_and_small(self):
        # Circular ellipse: center (150, 150), radius 50.
        circle = self.annotations.add_ellipse(0, (100, 100, 200, 200))
        self.assertIs(self.annotations.at(0, QPointF(150, 100), ellipse_tolerance=0), circle)
        self.assertIs(self.annotations.at(0, QPointF(200, 150), ellipse_tolerance=0), circle)
        diag_x = 150 + 50 * math.cos(math.pi / 4)
        diag_y = 150 + 50 * math.sin(math.pi / 4)
        self.assertIs(self.annotations.at(0, QPointF(diag_x, diag_y), ellipse_tolerance=0), circle)
        # Unfilled interior and bounding-box corner must NOT hit.
        self.assertIsNone(self.annotations.at(0, QPointF(150, 150), ellipse_tolerance=4))
        self.assertIsNone(self.annotations.at(0, QPointF(100, 100), ellipse_tolerance=4))
        self.assertIsNone(self.annotations.at(0, QPointF(200, 200), ellipse_tolerance=4))

        # Horizontally elongated ellipse: center (300, 315), semi-axes (150, 15).
        wide = self.annotations.add_ellipse(0, (150, 300, 450, 330))
        self.assertIs(self.annotations.at(0, QPointF(300, 300), ellipse_tolerance=0), wide)
        self.assertIs(self.annotations.at(0, QPointF(450, 315), ellipse_tolerance=0), wide)
        self.assertIs(self.annotations.at(0, QPointF(449, 315), ellipse_tolerance=0), wide)
        self.assertIsNone(self.annotations.at(0, QPointF(300, 315), ellipse_tolerance=4))
        # Major-axis point inside the evolute well clear of both top/bottom edges.
        self.assertIsNone(self.annotations.at(0, QPointF(400, 315), ellipse_tolerance=4))
        # Bounding-box corner of elongated ellipse must NOT hit.
        self.assertIsNone(self.annotations.at(0, QPointF(150, 300), ellipse_tolerance=4))
        self.assertIsNone(self.annotations.at(0, QPointF(450, 330), ellipse_tolerance=4))

        # Vertically elongated ellipse: center (65, 550), semi-axes (15, 140).
        tall = self.annotations.add_ellipse(0, (50, 410, 80, 690))
        self.assertIs(self.annotations.at(0, QPointF(65, 410), ellipse_tolerance=0), tall)
        self.assertIs(self.annotations.at(0, QPointF(80, 550), ellipse_tolerance=0), tall)
        self.assertIsNone(self.annotations.at(0, QPointF(65, 550), ellipse_tolerance=4))
        self.assertIsNone(self.annotations.at(0, QPointF(50, 410), ellipse_tolerance=4))

        # Small valid ellipses: selectable near outline without numerical issues.
        small = self.annotations.add_ellipse(0, (500, 500, 506, 506))
        self.assertIs(self.annotations.at(0, QPointF(503, 500), ellipse_tolerance=0), small)
        self.assertIsNone(self.annotations.at(0, QPointF(503, 503), ellipse_tolerance=0))
        self.assertIsNone(self.annotations.at(0, QPointF(520, 503), ellipse_tolerance=4))

        tiny = self.annotations.add_ellipse(0, (540, 500, 541, 501))
        self.assertIs(self.annotations.at(0, QPointF(540.5, 500), ellipse_tolerance=0), tiny)
        self.assertIsNone(self.annotations.at(0, QPointF(555, 500.5), ellipse_tolerance=4))

    def test_ellipse_selection_movement_clamping_delete_and_history(self):
        # Elongated ellipse to verify outline-only UI selection and non-deforming movement.
        item = self.annotations.add_ellipse(0, (100, 100, 340, 160))
        width = item.rect[2] - item.rect[0]
        height = item.rect[3] - item.rect[1]

        # Clicking center or bounding-box corner does NOT select.
        QTest.mouseClick(self.view.viewport(), Qt.MouseButton.LeftButton,
                         pos=self.viewport_point(0, 220, 130))
        self.assertIsNone(self.annotations.selected_id)
        QTest.mouseClick(self.view.viewport(), Qt.MouseButton.LeftButton,
                         pos=self.viewport_point(0, 100, 100))
        self.assertIsNone(self.annotations.selected_id)

        # Clicking near top outline selects.
        outline = self.viewport_point(0, 220, 100)
        QTest.mouseClick(self.view.viewport(), Qt.MouseButton.LeftButton, pos=outline)
        self.assertEqual(self.annotations.selected_id, item.id)

        # Dragging moves rigidly without deforming and preserves id.
        moved_to = self.viewport_point(0, 260, 140)
        QTest.mousePress(self.view.viewport(), Qt.MouseButton.LeftButton, pos=outline)
        QApplication.sendEvent(self.view.viewport(), QMouseEvent(
            QEvent.Type.MouseMove, QPointF(moved_to), Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
        QTest.mouseRelease(self.view.viewport(), Qt.MouseButton.LeftButton, pos=moved_to)
        moved = self.annotations.get(item.id)
        self.assertEqual(moved.id, item.id)
        self.assertEqual(moved.rect, (140.0, 140.0, 380.0, 200.0))
        self.assertAlmostEqual(moved.rect[2] - moved.rect[0], width, places=6)
        self.assertAlmostEqual(moved.rect[3] - moved.rect[1], height, places=6)

        # Movement clamping against right/bottom page boundaries preserves exact dimensions.
        clamped = self.annotations.move(moved, 500.0, 900.0)
        self.assertIsNotNone(clamped)
        self.assertEqual(clamped.rect, (612.0 - width, 792.0 - height, 612.0, 792.0))
        self.assertAlmostEqual(clamped.rect[2] - clamped.rect[0], width, places=6)
        self.assertAlmostEqual(clamped.rect[3] - clamped.rect[1], height, places=6)

        # Undo / redo movement.
        self.assertTrue(self.reader.undo_annotation())
        self.assertEqual(self.annotations.get(item.id).rect, moved.rect)
        self.assertTrue(self.reader.undo_annotation())
        self.assertEqual(self.annotations.get(item.id).rect, item.rect)
        self.assertTrue(self.reader.redo_annotation())
        self.assertEqual(self.annotations.get(item.id).rect, moved.rect)

        # Delete via Delete key and undo/redo deletion.
        self.annotations.select(item.id, self.document.generation)
        QTest.keyClick(self.view, Qt.Key.Key_Delete)
        self.assertEqual(self.annotations.items, ())
        self.assertTrue(self.annotations.undo())
        self.assertEqual(self.annotations.items, (moved,))
        self.assertTrue(self.annotations.redo())
        self.assertEqual(self.annotations.items, ())

    def test_ellipse_geometry_survives_zoom_scroll_and_resize(self):
        self.reader.navigate_to_page(2)
        self.app.processEvents()
        self.document.set_zoom("Manual", 0.75)
        self.app.processEvents()
        self.activate_ellipse()
        start = self.viewport_point(2, 100, 120)
        QTest.mousePress(self.view.viewport(), Qt.MouseButton.LeftButton, pos=start)

        scroll = self.view.verticalScrollBar()
        scroll.setValue(min(scroll.maximum(), scroll.value() + 35))
        self.document.set_zoom("Manual", 1.0)
        self.app.processEvents()
        end = self.viewport_point(2, 260, 220)
        QApplication.sendEvent(self.view.viewport(), QMouseEvent(
            QEvent.Type.MouseMove, QPointF(end), Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
        QTest.mouseRelease(self.view.viewport(), Qt.MouseButton.LeftButton, pos=end)
        self.app.processEvents()

        item = self.annotations.items[-1]
        self.assertEqual(item.page, 2)
        for actual, expected in zip(item.rect, (100.0, 120.0, 260.0, 220.0)):
            self.assertAlmostEqual(actual, expected, delta=1.0)

        # Geometry stays identical after zoom change and viewport resize.
        original_rect = item.rect
        self.reader.ellipse_action.trigger()
        self.document.set_zoom("Manual", 1.5)
        self.reader.resize(1100, 760)
        self.app.processEvents()
        self.assertEqual(self.annotations.get(item.id).rect, original_rect)

    def test_stale_generation_protection(self):
        stale = self.annotations.add_ellipse(0, (100, 100, 220, 180))
        old_generation = stale.generation
        self.assertIsNone(self.document.open(self.path))
        self.app.processEvents()
        self.assertGreater(self.document.generation, old_generation)

        self.annotations.select(stale.id, old_generation)
        self.assertIsNone(self.annotations.selected_id)
        self.assertIsNone(self.annotations.bounded_move_delta(stale, 10.0, 10.0))
        self.assertIsNone(self.annotations.move(stale, 10.0, 10.0))

    def test_snapshot_rebinds_ellipses_and_history_to_reopened_generation(self):
        item = self.annotations.add_ellipse(1, (80, 90, 180, 170))
        moved = self.annotations.move(item, 20.0, 10.0)
        self.annotations.select(moved.id, self.document.generation)
        snapshot = self.annotations.capture_session()
        old_generation = self.document.generation

        self.assertIsNone(self.document.open(self.path))
        self.assertGreater(self.document.generation, old_generation)
        self.annotations.restore_session(snapshot)

        restored = self.annotations.items[0]
        self.assertIsInstance(restored, Ellipse)
        self.assertEqual(restored.rect, moved.rect)
        self.assertEqual(restored.id, item.id)
        self.assertEqual(restored.generation, self.document.generation)
        self.assertEqual(self.annotations.selected_id, item.id)
        self.assertTrue(self.annotations.undo())
        self.assertEqual(self.annotations.items[0].rect, item.rect)
        self.assertTrue(self.annotations.undo())
        self.assertEqual(self.annotations.items, ())
        self.assertTrue(self.annotations.redo())
        self.assertEqual(self.annotations.items[0].rect, item.rect)
        self.assertTrue(self.annotations.redo())
        self.assertEqual(self.annotations.items[0].rect, moved.rect)

    def test_ellipse_mode_exclusivity_restores_selection_and_links(self):
        links_path = Path(self.temp.name) / "links.pdf"
        write_link_pdf(links_path)
        self.assertIsNone(self.document.open(links_path))
        self.document.set_zoom("Manual", 1.0)
        self.app.processEvents()
        self.reader.selection.select_all(0)
        self.assertTrue(self.reader.selection.valid())

        self.reader.rectangle_action.trigger()
        self.assertTrue(self.view.rectangle_mode)
        self.reader.ellipse_action.trigger()

        self.assertTrue(self.view.ellipse_mode)
        self.assertFalse(self.view.rectangle_mode)
        self.assertFalse(self.view.ink_mode)
        self.assertFalse(self.view.note_mode)
        self.assertFalse(self.reader.rectangle_action.isChecked())
        self.assertFalse(self.reader.ink_action.isChecked())
        self.assertFalse(self.reader.note_action.isChecked())
        self.assertTrue(self.reader.ellipse_action.isChecked())
        self.assertFalse(self.reader.selection.valid())
        self.assertEqual(self.view.viewport().cursor().shape(), Qt.CursorShape.CrossCursor)

        # Switching to rectangle disables ellipse mode.
        self.reader.rectangle_action.trigger()
        self.assertFalse(self.view.ellipse_mode)
        self.assertTrue(self.view.rectangle_mode)
        self.reader.ellipse_action.trigger()
        self.assertTrue(self.view.ellipse_mode)

        # Disabling ellipse mode restores ordinary link clicking and text selection.
        self.reader.ellipse_action.trigger()
        self.assertFalse(self.view.ellipse_mode)
        link_pdf = QPointF(160, 97)
        link = self.reader.links.hit(0, link_pdf)
        self.assertIsNotNone(link)
        link_center = self.viewport_point(0, link_pdf.x(), link_pdf.y())
        with patch.object(self.reader.links, "activate") as activate:
            QTest.mouseClick(self.view.viewport(), Qt.MouseButton.LeftButton, pos=link_center)
            activate.assert_called_once_with(link)

        # Ordinary text selection drag works again after disabling ellipse mode.
        self.drag(0, (74, 88), (150, 88))
        self.view._update_drag()
        self.assertTrue(self.reader.selection.valid())
        self.reader.selection.clear()

        # Coexistence: link keeps precedence over an ellipse outline, Alt+click selects ellipse.
        ellipse = self.annotations.add_ellipse(
            0, (link_pdf.x() - 60, link_pdf.y(), link_pdf.x() + 60, link_pdf.y() + 80))
        with patch.object(self.reader.links, "activate") as activate:
            QTest.mouseClick(self.view.viewport(), Qt.MouseButton.LeftButton, pos=link_center)
            activate.assert_called_once_with(link)
            self.assertIsNone(self.annotations.selected_id)
            QTest.mouseClick(self.view.viewport(), Qt.MouseButton.LeftButton,
                             Qt.KeyboardModifier.AltModifier, pos=link_center)
            self.assertEqual(self.annotations.selected_id, ellipse.id)

    def test_coexistence_with_rectangle_and_other_annotations(self):
        rectangle = self.annotations.add_rectangle(0, (100, 100, 260, 220))
        ellipse = self.annotations.add_ellipse(0, (100, 100, 260, 220))
        note = self.annotations.add_note(0, (180, 160), "Center note")

        # Clicking bounding-box corner misses the newer ellipse and selects the rectangle behind it!
        self.assertIs(self.annotations.at(0, QPointF(100, 100), ellipse_tolerance=0,
                                          rectangle_tolerance=0), rectangle)
        # Clicking center inside unfilled ellipse hits the note!
        self.assertIs(self.annotations.at(0, QPointF(180, 160), ellipse_tolerance=0,
                                          rectangle_tolerance=0), note)
        # Clicking top midpoint hits the newer ellipse on top of the rectangle!
        self.assertIs(self.annotations.at(0, QPointF(180, 100), ellipse_tolerance=0,
                                          rectangle_tolerance=0), ellipse)

    def test_window_escape_cancels_ellipse_before_visible_find(self):
        settings = Settings(QSettings(str(Path(self.temp.name) / "settings.ini"),
                                      QSettings.Format.IniFormat))
        window = MainWindow(ThemeManager(self.app, settings), "0.1.0",
                            DocumentState(Path(self.temp.name) / "state.json"))
        try:
            window.resize(920, 700)
            window.show()
            self.assertTrue(window.open_document(self.path))
            self.app.processEvents()
            window.reader.show_find_bar()
            window.reader.ellipse_action.trigger()
            view = window.reader.page_view
            self.assertTrue(window.reader.find_bar.isVisible())
            self.assertTrue(view.ellipse_mode)

            start = view.pdf_to_viewport(0, QPointF(110, 120)).toPoint()
            end = view.pdf_to_viewport(0, QPointF(250, 220)).toPoint()
            QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
            QApplication.sendEvent(view.viewport(), QMouseEvent(
                QEvent.Type.MouseMove, QPointF(end), Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
            self.assertTrue(view.ellipse_drawing)

            QTest.keyClick(view.viewport(), Qt.Key.Key_Escape)
            self.assertFalse(view.ellipse_drawing)
            self.assertTrue(window.reader.find_bar.isVisible())
            self.assertEqual(window.reader.annotations.items, ())
        finally:
            window.close()
            window.deleteLater()
            self.app.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


if __name__ == "__main__":
    unittest.main()

import copy
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, PropertyMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPointF, QSettings, QSize, Qt
from PySide6.QtPdf import QPdfDocumentRenderOptions
from PySide6.QtGui import QPainter, QPdfWriter, QKeySequence
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QDialog, QMenu, QMessageBox
from pypdf import PdfReader

from glyph_desktop.annotations import Annotations, Markup
from glyph_desktop.document_state import DocumentState
from glyph_desktop.pdf_writer import WriteResult
from glyph_desktop.settings import Settings
from glyph_desktop.theme import ThemeManager
from glyph_desktop.window import MainWindow


def make_pdf(path, pages=3):
    writer = QPdfWriter(str(path))
    painter = QPainter(writer)
    for page in range(pages):
        if page:
            writer.newPage()
        painter.drawText(100, 200, f"Page {page + 1} has selectable text")
    painter.end()


class FakeSaveDialog:
    def __init__(self, path, accepted=True):
        self.path = Path(path)
        self.accepted = accepted
        self.options = []
        self.accept_mode = None
        self.file_mode = None
        self.name_filter = None
        self.default_suffix = None
        self.selected_file = None

    def setOption(self, option, enabled=True):
        self.options.append((option, enabled))

    def setAcceptMode(self, mode):
        self.accept_mode = mode

    def setFileMode(self, mode):
        self.file_mode = mode

    def setNameFilter(self, name_filter):
        self.name_filter = name_filter

    def setDefaultSuffix(self, suffix):
        self.default_suffix = suffix

    def selectFile(self, filename):
        self.selected_file = filename

    def exec(self):
        return (QDialog.DialogCode.Accepted if self.accepted
                else QDialog.DialogCode.Rejected)

    def selectedFiles(self):
        return [str(self.path)] if self.accepted else []


class SaveAsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source.pdf"
        self.replacement = self.root / "replacement.pdf"
        make_pdf(self.source)
        make_pdf(self.replacement, 2)
        self.theme = ThemeManager(
            self.app,
            Settings(QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)))
        state = DocumentState(self.root / "document-state.json")
        self.window = MainWindow(self.theme, "0.1.0", state)
        self.window.resize(920, 640)
        self.window.show()
        self.app.processEvents()
        self.addCleanup(self.close_window)

    def close_window(self):
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def open_source(self):
        self.assertTrue(self.window.open_document(self.source))
        self.app.processEvents()

    def draw_rectangle(self, top_left, bottom_right):
        reader = self.window.reader
        view = reader.page_view
        menu = next(menu for menu in self.window.findChildren(QMenu)
                    if menu.title() == "&Annotation")
        action = reader.rectangle_action
        self.assertIn(action, menu.actions())
        self.assertTrue(action.isEnabled())
        if not action.isChecked():
            action.trigger()
        start = view.pdf_to_viewport(0, QPointF(*top_left)).toPoint()
        end = view.pdf_to_viewport(0, QPointF(*bottom_right)).toPoint()
        count = len(reader.annotations.items)
        button = Qt.MouseButton.LeftButton
        QTest.mousePress(view.viewport(), button, pos=start)
        QTest.mouseMove(view.viewport(), end)
        QTest.mouseRelease(view.viewport(), button, pos=end)
        self.assertEqual(len(reader.annotations.items), count + 1)
        rectangle = reader.annotations.items[-1]
        self.assertEqual(rectangle.kind, "rectangle")
        return rectangle

    def draw_ellipse(self, top_left, bottom_right):
        reader = self.window.reader
        view = reader.page_view
        menu = next(menu for menu in self.window.findChildren(QMenu)
                    if menu.title() == "&Annotation")
        action = reader.ellipse_action
        self.assertIn(action, menu.actions())
        self.assertTrue(action.isEnabled())
        if not action.isChecked():
            action.trigger()
        start = view.pdf_to_viewport(0, QPointF(*top_left)).toPoint()
        end = view.pdf_to_viewport(0, QPointF(*bottom_right)).toPoint()
        count = len(reader.annotations.items)
        button = Qt.MouseButton.LeftButton
        QTest.mousePress(view.viewport(), button, pos=start)
        QTest.mouseMove(view.viewport(), end)
        QTest.mouseRelease(view.viewport(), button, pos=end)
        self.assertEqual(len(reader.annotations.items), count + 1)
        ellipse = reader.annotations.items[-1]
        self.assertEqual(ellipse.kind, "ellipse")
        return ellipse

    def test_small_and_narrow_ellipses_render_after_ctrl_s(self):
        self.open_source()
        document = self.window.document
        document.set_zoom("Manual", 5)
        self.window.activateWindow()
        self.app.processEvents()
        generation = document.generation
        shapes = [
            self.draw_ellipse((30, 40), (32, 42)),
            self.draw_ellipse((45, 40), (65, 41)),
            self.draw_ellipse((80, 40), (81, 60)),
            self.draw_ellipse((95, 40), (115, 60)),
        ]
        with patch("glyph_desktop.window.QMessageBox.warning") as warning:
            QTest.keyClick(self.window, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
            warning.assert_not_called()
        self.assertGreater(document.generation, generation)
        self.assertEqual(self.window.reader.annotations.items, ())
        page = PdfReader(self.source, strict=True).pages[0]
        saved = [ref.get_object() for ref in page["/Annots"]]
        self.assertEqual([item["/NM"] for item in saved], [shape.id for shape in shapes])
        size = document.pdf.pagePointSize(0)
        options = QPdfDocumentRenderOptions()
        options.setRenderFlags(QPdfDocumentRenderOptions.RenderFlag.Annotations)
        image = document.pdf.render(0, QSize(round(size.width()*5), round(size.height()*5)), options)
        self.assertFalse(image.isNull())
        for shape, item, width in zip(shapes, saved, (1, 0.5, 0.5, 2.5)):
            with self.subTest(rect=shape.rect):
                self.assertAlmostEqual(float(item["/BS"]["/W"]), width, delta=0.01)
                content = item["/AP"]["/N"].get_data()
                stroke = next(line.split()[0] for line in content.splitlines() if line.endswith(b" w"))
                self.assertEqual(float(stroke), float(item["/BS"]["/W"]))
                left, top, right, bottom = shape.rect
                colors = (image.pixelColor(x, y)
                          for y in range(round(top * 5) - 1, round(bottom * 5) + 1)
                          for x in range(round(left * 5) - 1, round(right * 5) + 1))
                self.assertTrue(any(c.red() > 150 and c.red() > 1.3 * c.green() for c in colors))

    def test_drawn_ellipses_survive_repeated_ctrl_s_with_mixed_annotations(self):
        self.open_source()
        reader = self.window.reader
        first = self.draw_ellipse((80, 100), (220, 180))
        self.window.activateWindow()
        self.app.processEvents()
        with patch("glyph_desktop.window.QMessageBox.warning") as warning:
            QTest.keyClick(self.window, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
            warning.assert_not_called()
            self.assertEqual(reader.annotations.items, ())
            self.assertFalse(reader.annotations.can_undo)
            page = PdfReader(self.source, strict=True).pages[0]
            self.assertEqual([(str(ref.get_object()["/NM"]), str(ref.get_object()["/Subtype"]))
                              for ref in page["/Annots"]], [(first.id, "/Circle")])
            saved = self.source.read_bytes()
            QTest.keyClick(self.window, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
            self.assertEqual(self.source.read_bytes(), saved)

            second = self.draw_ellipse((250, 140), (390, 220))
            rectangle = self.draw_rectangle((80, 240), (210, 320))
            note = reader.annotations.add_note(0, (425, 230), "Saved alongside ellipses")
            QTest.keyClick(self.window, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
            warning.assert_not_called()

        self.assertEqual(reader.annotations.items, ())
        self.assertEqual(self.window.document.path, self.source.resolve())
        page = PdfReader(self.source, strict=True).pages[0]
        annotations = [ref.get_object() for ref in page["/Annots"]]
        self.assertCountEqual(
            [(str(item["/NM"]), str(item["/Subtype"])) for item in annotations],
            [(first.id, "/Circle"), (second.id, "/Circle"),
             (rectangle.id, "/Square"), (note.id, "/Text")])

    def test_drawn_ellipse_is_written_by_save_as(self):
        self.open_source()
        source_bytes = self.source.read_bytes()
        ellipse = self.draw_ellipse((80, 100), (220, 180))
        destination = self.root / "ellipse-copy.pdf"
        _, dialog_patch = self.file_dialog(destination)
        with dialog_patch, patch("glyph_desktop.window.QMessageBox.warning") as warning:
            self.window.save_as_action.trigger()
        warning.assert_not_called()
        self.assertEqual(self.source.read_bytes(), source_bytes)
        self.assertEqual(self.window.reader.annotations.items, (ellipse,))
        page = PdfReader(destination, strict=True).pages[0]
        saved, = (ref.get_object() for ref in page["/Annots"])
        self.assertEqual((str(saved["/NM"]), str(saved["/Subtype"])), (ellipse.id, "/Circle"))
        self.assertTrue(self.window.open_document(destination))
        self.assertEqual(self.window.reader.annotations.items, ())

    def test_drawn_rectangles_survive_repeated_ctrl_s_with_another_annotation(self):
        self.open_source()
        reader = self.window.reader
        first = self.draw_rectangle((80, 100), (210, 180))
        self.window.activateWindow()
        self.app.processEvents()
        with patch("glyph_desktop.window.QMessageBox.warning") as warning:
            QTest.keyClick(self.window, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
            warning.assert_not_called()
            self.assertEqual(reader.annotations.items, ())
            self.assertFalse(reader.annotations.can_undo)
            page = PdfReader(self.source, strict=True).pages[0]
            self.assertEqual([(str(ref.get_object()["/NM"]), str(ref.get_object()["/Subtype"]))
                              for ref in page["/Annots"]], [(first.id, "/Square")])
            saved = self.source.read_bytes()
            QTest.keyClick(self.window, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
            self.assertEqual(self.source.read_bytes(), saved)

            second = self.draw_rectangle((250, 140), (370, 230))
            note = reader.annotations.add_note(0, (425, 230), "Saved alongside rectangles")
            QTest.keyClick(self.window, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
            warning.assert_not_called()

        self.assertEqual(reader.annotations.items, ())
        self.assertEqual(self.window.document.path, self.source.resolve())
        page = PdfReader(self.source, strict=True).pages[0]
        annotations = [ref.get_object() for ref in page["/Annots"]]
        self.assertCountEqual([(str(item["/NM"]), str(item["/Subtype"])) for item in annotations],
                              [(first.id, "/Square"), (second.id, "/Square"), (note.id, "/Text")])

    def test_drawn_rectangle_is_written_by_save_as(self):
        self.open_source()
        source_bytes = self.source.read_bytes()
        rectangle = self.draw_rectangle((80, 100), (210, 180))
        destination = self.root / "rectangle-copy.pdf"
        _, dialog_patch = self.file_dialog(destination)
        with dialog_patch, patch("glyph_desktop.window.QMessageBox.warning") as warning:
            self.window.save_as_action.trigger()
        warning.assert_not_called()
        self.assertEqual(self.source.read_bytes(), source_bytes)
        self.assertEqual(self.window.reader.annotations.items, (rectangle,))
        page = PdfReader(destination, strict=True).pages[0]
        saved, = (ref.get_object() for ref in page["/Annots"])
        self.assertEqual((str(saved["/NM"]), str(saved["/Subtype"])), (rectangle.id, "/Square"))
        self.assertTrue(self.window.open_document(destination))
        self.assertEqual(self.window.reader.annotations.items, ())

    def test_save_action_and_successful_in_place_save_are_repeatable(self):
        action = self.window.save_action
        self.assertFalse(action.isEnabled())
        self.assertEqual(action.shortcut(), QKeySequence(QKeySequence.StandardKey.Save))
        self.open_source()
        self.assertTrue(action.isEnabled())
        self.window.document.set_zoom("Manual", 1.5)
        self.window.reader.page_view.restore_position(1, 0.35)
        self.app.processEvents()
        position = self.window.reader.page_view.reading_position()
        note = self.window.reader.annotations.add_note(0, (80, 100), "saved note")
        self.window.activateWindow()
        self.app.processEvents()
        with patch("glyph_desktop.window.QMessageBox.warning") as warning:
            QTest.keyClick(self.window, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
        warning.assert_not_called()
        self.assertEqual(self.window.reader.annotations.items, ())
        self.assertFalse(self.window.reader.annotations.can_undo)
        self.assertEqual((self.window.document.mode, self.window.document.zoom), ("Manual", 1.5))
        restored = self.window.reader.page_view.reading_position()
        self.assertEqual(restored[0], position[0])
        self.assertAlmostEqual(restored[1], position[1], delta=0.01)
        saved = PdfReader(self.source)
        ids = [str(ref.get_object().get("/NM", "")) for ref in saved.pages[0].get("/Annots", [])]
        self.assertEqual(ids.count(note.id), 1)
        data = self.source.read_bytes()
        action.trigger()
        self.assertEqual(self.source.read_bytes(), data)
        second = self.window.reader.annotations.add_note(0, (120, 100), "second note")
        with patch("glyph_desktop.window.QMessageBox.warning") as warning:
            action.trigger()
        warning.assert_not_called()
        ids = [str(ref.get_object().get("/NM", ""))
               for ref in PdfReader(self.source).pages[0].get("/Annots", [])]
        self.assertEqual(ids.count(note.id), 1)
        self.assertEqual(ids.count(second.id), 1)

    def test_save_failure_restores_session_and_history(self):
        self.open_source()
        rectangle = self.draw_rectangle((80, 120), (210, 200))
        ellipse = self.draw_ellipse((240, 120), (380, 200))
        note = self.window.reader.annotations.add_note(0, (80, 100), "before")
        self.window.reader.annotations.update_note_text(note.id, "after")
        annotations = self.window.reader.annotations
        self.assertTrue(annotations.undo())
        annotations.select(ellipse.id, self.window.document.generation)
        before = self.source.read_bytes()
        def fail(prepared):
            prepared.discard()
            return WriteResult(False, None, "injected failure", False, False, None)
        with (patch("glyph_desktop.window.publish_prepared_pdf", side_effect=fail),
              patch("glyph_desktop.window.QMessageBox.warning") as warning):
            self.window.save_pdf()
        warning.assert_called_once()
        self.assertEqual(self.source.read_bytes(), before)
        self.assertIsNone(self.window.reader.pending_session_recovery)
        self.assertEqual(annotations.get(rectangle.id),
                         replace(rectangle, generation=self.window.document.generation))
        self.assertEqual(annotations.get(ellipse.id),
                         replace(ellipse, generation=self.window.document.generation))
        self.assertEqual(annotations.selected_id, ellipse.id)
        self.assertEqual(annotations.get(note.id).text, "before")
        self.assertTrue(annotations.redo())
        self.assertEqual(annotations.get(note.id).text, "after")

    def test_save_rejects_modified_source_without_losing_session(self):
        self.open_source()
        note = self.window.reader.annotations.add_note(0, (80, 100), "unsaved")
        with self.source.open("ab") as stream:
            stream.write(b"% external change\n")
        data = self.source.read_bytes()
        with patch("glyph_desktop.window.QMessageBox.warning") as warning:
            self.window.save_pdf()
        warning.assert_called_once()
        self.assertEqual(self.source.read_bytes(), data)
        self.assertEqual(self.window.reader.annotations.get(note.id), note)

    def test_saved_pdf_reopen_failure_keeps_recovery(self):
        self.open_source()
        note = self.window.reader.annotations.add_note(0, (80, 100), "saved")
        with (patch.object(self.window.document, "open", return_value="injected reopen failure"),
              patch("glyph_desktop.window.QMessageBox.warning") as warning):
            self.window.save_pdf()
        warning.assert_called_once()
        self.assertIn("saved", warning.call_args.args[2].lower())
        recovery = self.window.reader.pending_session_recovery
        self.assertIsNotNone(recovery)
        self.assertEqual(recovery.annotation_session.items[0].id, note.id)
        self.assertIsNone(self.window.document.pdf)

    def test_ambiguous_publication_retains_recovery_without_reopening(self):
        self.open_source()
        note = self.window.reader.annotations.add_note(0, (80, 100), "unsaved")
        def fail(prepared):
            prepared.discard()
            return WriteResult(False, None, "publication state ambiguous", False, False, None)
        with (patch("glyph_desktop.window.publish_prepared_pdf", side_effect=fail),
              patch("glyph_desktop.window.QMessageBox.warning") as warning):
            self.window.save_pdf()
        warning.assert_called_once()
        self.assertIn("may have been published", warning.call_args.args[2])
        self.assertIsNone(self.window.document.pdf)
        self.assertEqual(self.window.reader.pending_session_recovery.annotation_session.items[0].id, note.id)

    def test_unexpected_publication_exception_preserves_prepared_output(self):
        self.open_source()
        self.window.reader.annotations.add_note(0, (80, 100), "unsaved")
        with (patch("glyph_desktop.window.publish_prepared_pdf", side_effect=RuntimeError("unexpected")),
              patch("glyph_desktop.window.QMessageBox.warning")):
            self.window.save_pdf()
        recovery = self.window.reader.pending_session_recovery
        self.assertIsNotNone(recovery.prepared_output)
        self.assertTrue(recovery.prepared_output.path.exists())
        recovery.prepared_output.discard()

    def test_release_failure_preserves_recoverable_session(self):
        self.open_source()
        note = self.window.reader.annotations.add_note(0, (80, 100), "unsaved")
        with (patch.object(self.window.reader, "release_pdf_resources", side_effect=RuntimeError("release failed")),
              patch("glyph_desktop.window.QMessageBox.warning") as warning):
            self.window.save_pdf()
        warning.assert_called_once()
        self.assertIn("release failed", warning.call_args.args[2])
        self.assertIsNotNone(self.window.document.pdf)
        self.assertEqual(self.window.reader.annotations.get(note.id), note)
        self.assertEqual(self.window.reader.pending_session_recovery.annotation_session.items[0], note)

    def test_changed_source_after_release_retains_recovery_and_reports_failure(self):
        self.open_source()
        note = self.window.reader.annotations.add_note(0, (80, 100), "unsaved")
        release = self.window.reader.release_pdf_resources
        def change_after_release():
            release()
            with self.source.open("ab") as stream:
                stream.write(b"% external edit\n")
        with (patch.object(self.window.reader, "release_pdf_resources", side_effect=change_after_release),
              patch("glyph_desktop.window.QMessageBox.warning") as warning):
            self.window.save_pdf()
        warning.assert_called_once()
        self.assertIn("session recovery failed", warning.call_args.args[2])
        self.assertIsNone(self.window.document.pdf)
        self.assertEqual(self.window.reader.pending_session_recovery.annotation_session.items[0].id, note.id)
        self.assertTrue(self.source.read_bytes().endswith(b"% external edit\n"))

    def file_dialog(self, path, *, accepted=True):
        dialog = FakeSaveDialog(path, accepted)
        factory = Mock(return_value=dialog)
        factory.Option = QFileDialog.Option
        factory.AcceptMode = QFileDialog.AcceptMode
        factory.FileMode = QFileDialog.FileMode
        return dialog, patch("glyph_desktop.window.QFileDialog", factory)

    def test_action_enablement_shortcut_and_document_lifecycle(self):
        action = self.window.save_as_action
        self.assertFalse(action.isEnabled())
        self.assertEqual(action.shortcut(), QKeySequence(QKeySequence.StandardKey.SaveAs))

        self.open_source()
        self.assertTrue(action.isEnabled())
        self.assertTrue(self.window.open_document(self.replacement))
        self.app.processEvents()
        self.assertTrue(action.isEnabled())
        with patch("glyph_desktop.window.QMessageBox.warning") as warning:
            self.assertFalse(self.window.open_document(self.root / "missing.pdf"))
        warning.assert_called_once()
        self.assertTrue(action.isEnabled())

        self.window.close_document()
        self.assertFalse(action.isEnabled())

    def test_cancel_does_not_call_writer_or_show_a_message(self):
        self.open_source()
        dialog, dialog_patch = self.file_dialog(self.root / "unused.pdf", accepted=False)
        with (dialog_patch,
              patch("glyph_desktop.window.write_annotated_pdf") as writer,
              patch("glyph_desktop.window.QMessageBox.warning") as warning,
              patch("glyph_desktop.window.QMessageBox.information") as information):
            self.window.save_as_pdf()

        writer.assert_not_called()
        warning.assert_not_called()
        information.assert_not_called()
        self.assertEqual(dialog.accept_mode, QFileDialog.AcceptMode.AcceptSave)

    def test_dialog_configuration_and_current_generation_snapshot(self):
        self.open_source()
        destination = self.root / "chosen.pdf"
        generation = self.window.document.generation
        current = Markup("current", "highlight", 0, generation,
                         (((10.0, 10.0), (30.0, 10.0),
                           (30.0, 20.0), (10.0, 20.0)),), "current")
        stale = replace(current, id="stale", generation=generation - 1)
        dialog, dialog_patch = self.file_dialog(destination)
        result = WriteResult(True, destination, None, True, True, None)

        with (dialog_patch,
              patch.object(Annotations, "items", new_callable=PropertyMock) as items,
              patch("glyph_desktop.window.write_annotated_pdf", return_value=result) as writer,
              patch("glyph_desktop.window.QMessageBox.information") as information):
            items.return_value = (stale, current)
            self.window.save_as_pdf()

        writer.assert_called_once_with(self.source.resolve(), destination, (current,))
        self.assertEqual(dialog.options, [(QFileDialog.Option.DontConfirmOverwrite, True)])
        self.assertEqual(dialog.accept_mode, QFileDialog.AcceptMode.AcceptSave)
        self.assertEqual(dialog.file_mode, QFileDialog.FileMode.AnyFile)
        self.assertEqual(dialog.name_filter, "PDF files (*.pdf)")
        self.assertEqual(dialog.default_suffix, "pdf")
        self.assertEqual(dialog.selected_file, "source-annotated.pdf")
        information.assert_not_called()
        self.assertIn(str(destination), self.window.statusBar().currentMessage())

    def test_real_save_writes_copy_and_preserves_active_document_state(self):
        self.open_source()
        reader = self.window.reader
        annotations = reader.annotations
        generation = self.window.document.generation

        reader.selection.select_all(0)
        self.assertTrue(reader.selection.valid())
        markup = annotations.create("highlight", reader.selection)
        note = annotations.add_note(0, (80.0, 100.0), "Keep this note")
        ink = annotations.add_ink(0, ((40.0, 50.0), (80.0, 70.0)))
        self.assertIsNotNone(markup)
        self.assertIsNotNone(note)
        self.assertIsNotNone(ink)
        self.assertTrue(annotations.undo())
        annotations.select(markup.id, generation)

        self.window.document.set_page(1)
        reader.page_view.restore_position(1, 0.35)
        self.app.processEvents()
        pdf = self.window.document.pdf
        source_path = self.window.document.path
        items = annotations.items
        selected_id = annotations.selected_id
        undo_stack = tuple(annotations.history._undo)
        redo_stack = tuple(annotations.history._redo)
        page = self.window.document.page
        position = reader.page_view.reading_position()
        mode, zoom = self.window.document.mode, self.window.document.zoom
        recents = tuple(self.window.state.recents)
        last_document = self.window.state.last_document
        documents = copy.deepcopy(self.window.state.documents)
        source_bytes = self.source.read_bytes()

        destination = self.root / "source-annotated.pdf"
        dialog, dialog_patch = self.file_dialog(destination)
        with (dialog_patch,
              patch("glyph_desktop.window.QMessageBox.information") as information,
              patch("glyph_desktop.window.QMessageBox.warning") as warning):
            self.window.save_as_pdf()

        self.assertTrue(destination.is_file())
        self.assertEqual(self.source.read_bytes(), source_bytes)
        saved = PdfReader(destination)
        self.assertEqual(len(saved.pages), 3)
        saved_annotations = saved.pages[0].get("/Annots", []).get_object()
        self.assertEqual(len(saved_annotations), len(items))
        information.assert_not_called()
        warning.assert_not_called()
        self.assertIn(str(destination), self.window.statusBar().currentMessage())

        self.assertIs(self.window.document.pdf, pdf)
        self.assertEqual(self.window.document.path, source_path)
        self.assertEqual(self.window.document.generation, generation)
        self.assertEqual(annotations.items, items)
        self.assertEqual(annotations.selected_id, selected_id)
        self.assertEqual(tuple(annotations.history._undo), undo_stack)
        self.assertEqual(tuple(annotations.history._redo), redo_stack)
        self.assertEqual(self.window.document.page, page)
        self.assertEqual(reader.page_view.reading_position(), position)
        self.assertEqual((self.window.document.mode, self.window.document.zoom), (mode, zoom))
        self.assertEqual(tuple(self.window.state.recents), recents)
        self.assertEqual(self.window.state.last_document, last_document)
        self.assertEqual(self.window.state.documents, documents)

    def test_open_source_is_never_an_overwrite_target(self):
        self.open_source()
        source_bytes = self.source.read_bytes()
        dialog, dialog_patch = self.file_dialog(self.source)
        with (dialog_patch,
              patch("glyph_desktop.window.QMessageBox.warning") as warning,
              patch.object(self.window, "_confirm_replace_pdf") as confirm):
            self.window.save_as_pdf()
        warning.assert_called_once()
        self.assertIn("source", warning.call_args.args[2].lower())
        confirm.assert_not_called()
        self.assertEqual(self.source.read_bytes(), source_bytes)

    def test_cancel_existing_destination_leaves_it_untouched(self):
        self.open_source()
        destination = self.root / "existing.pdf"
        old_bytes = b"leave this destination untouched"
        destination.write_bytes(old_bytes)
        dialog, dialog_patch = self.file_dialog(destination)

        with (dialog_patch,
              patch.object(self.window, "_confirm_replace_pdf", return_value=False) as confirm,
              patch("glyph_desktop.window.write_annotated_pdf") as writer,
              patch("glyph_desktop.window.QMessageBox.warning") as warning,
              patch("glyph_desktop.window.QMessageBox.information") as information):
            self.window.save_as_pdf()

        confirm.assert_called_once_with(destination)
        writer.assert_not_called()
        warning.assert_not_called()
        information.assert_not_called()
        self.assertEqual(destination.read_bytes(), old_bytes)

    def test_confirmed_existing_destination_is_replaced_after_validation(self):
        self.open_source()
        destination = self.root / "replace-me.pdf"
        make_pdf(destination, pages=1)
        old_bytes = destination.read_bytes()
        source_bytes = self.source.read_bytes()
        note = self.window.reader.annotations.add_note(0, (50.0, 60.0), "Saved note")
        dialog, dialog_patch = self.file_dialog(destination)

        with (dialog_patch,
              patch.object(self.window, "_confirm_replace_pdf", return_value=True) as confirm,
              patch("glyph_desktop.window.QMessageBox.warning") as warning,
              patch("glyph_desktop.window.QMessageBox.information") as information):
            self.window.save_as_pdf()

        confirm.assert_called_once_with(destination)
        warning.assert_not_called()
        information.assert_not_called()
        self.assertNotEqual(destination.read_bytes(), old_bytes)
        self.assertEqual(self.source.read_bytes(), source_bytes)
        self.assertEqual(self.window.document.path, self.source.resolve())
        saved = PdfReader(destination, strict=True)
        self.assertEqual(len(saved.pages), 3)
        self.assertIn(note.id, {
            str(reference.get_object().get("/NM"))
            for reference in saved.pages[0].get("/Annots", [])
        })
        self.assertIn(str(destination), self.window.statusBar().currentMessage())

    def test_replace_confirmation_has_explicit_replace_and_cancel_buttons(self):
        real_message_box = QMessageBox

        class FakeMessageBox:
            Icon = real_message_box.Icon
            ButtonRole = real_message_box.ButtonRole
            StandardButton = real_message_box.StandardButton

            def __init__(self, parent):
                FakeMessageBox.last = self
                self.parent = parent
                self.buttons = []
                self.default = None
                self.clicked = None

            def setIcon(self, icon):
                self.icon = icon

            def setWindowTitle(self, title):
                self.title = title

            def setText(self, text):
                self.text = text

            def setInformativeText(self, text):
                self.informative_text = text

            def addButton(self, label, role=None):
                button = (label, role)
                self.buttons.append(button)
                if label == "Replace":
                    self.replace = button
                else:
                    self.cancel = button
                return button

            def setDefaultButton(self, button):
                self.default = button

            def exec(self):
                self.clicked = self.cancel

            def clickedButton(self):
                return self.clicked

        with patch("glyph_desktop.window.QMessageBox", FakeMessageBox):
            self.assertFalse(self.window._confirm_replace_pdf(self.root / "existing.pdf"))

        message = FakeMessageBox.last
        self.assertEqual(message.title, "Replace Existing PDF?")
        self.assertIn("fully written and validated", message.informative_text)
        self.assertEqual(message.buttons, [
            ("Replace", QMessageBox.ButtonRole.DestructiveRole),
            (QMessageBox.StandardButton.Cancel, None),
        ])
        self.assertIs(message.default, message.cancel)

    def test_failure_before_publication_shows_error_and_preserves_document(self):
        self.open_source()
        pdf = self.window.document.pdf
        generation = self.window.document.generation
        result = WriteResult(False, None, "ValueError: unsupported PDF feature", False, False, None)
        dialog, dialog_patch = self.file_dialog(self.root / "failed.pdf")

        with (dialog_patch,
              patch("glyph_desktop.window.write_annotated_pdf", return_value=result) as writer,
              patch("glyph_desktop.window.QMessageBox.warning") as warning):
            self.window.save_as_pdf()

        writer.assert_called_once()
        warning.assert_called_once()
        self.assertIn(result.error, warning.call_args.args[2])
        self.assertIs(self.window.document.pdf, pdf)
        self.assertEqual(self.window.document.generation, generation)
        self.assertEqual(self.window.document.path, self.source.resolve())

    def test_published_with_error_reports_known_or_unknown_location_without_retry(self):
        self.open_source()
        destination = self.root / "partially-published.pdf"
        for output_path in (destination, None):
            with self.subTest(output_path=output_path):
                result = WriteResult(
                    False, output_path, "RuntimeError: post-publication verification failed",
                    True, False, "Crash durability is not guaranteed.")
                dialog, dialog_patch = self.file_dialog(destination)
                with (dialog_patch,
                      patch("glyph_desktop.window.write_annotated_pdf", return_value=result) as writer,
                      patch("glyph_desktop.window.QMessageBox.warning") as warning):
                    self.window.save_as_pdf()

                writer.assert_called_once()
                warning.assert_called_once()
                message = warning.call_args.args[2]
                self.assertIn("published", message.lower())
                self.assertIn(result.error, message)
                self.assertIn("Crash durability is not guaranteed.", message)
                if output_path is not None:
                    self.assertIn(str(output_path), message)
                else:
                    self.assertIn("location could not be verified", message)
                self.assertIn("did not retry", message)

    def test_success_with_windows_durability_warning_uses_status_bar(self):
        self.open_source()
        destination = self.root / "windows-copy.pdf"
        result = WriteResult(
            True, destination, None, True, False,
            "The PDF was published, but crash durability of its destination name is not guaranteed.")
        dialog, dialog_patch = self.file_dialog(destination)

        with (dialog_patch,
              patch("glyph_desktop.window.write_annotated_pdf", return_value=result),
              patch("glyph_desktop.window.QMessageBox.warning") as warning,
              patch("glyph_desktop.window.QMessageBox.information") as information):
            self.window.save_as_pdf()

        warning.assert_not_called()
        information.assert_not_called()
        self.assertIn(str(destination), self.window.statusBar().currentMessage())


if __name__ == "__main__":
    unittest.main()

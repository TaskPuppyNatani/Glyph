"""PDF document state and a virtualized, continuously scrolling page reader."""

import math
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from pathlib import Path
import shiboken6

from PySide6.QtCore import (QAbstractListModel, QCoreApplication, QEvent, QModelIndex, QObject, QPointF, QRectF, QThread,
                            QSize, Qt, QTimer, Signal)
from PySide6.QtGui import (QAction, QColor, QImage, QIntValidator, QKeySequence, QPainter, QPen, QPixmap, QTransform, QPolygonF,
                           QPalette)
from PySide6.QtPdf import QPdfDocument
from PySide6.QtWidgets import (QAbstractItemView, QAbstractScrollArea, QComboBox, QDialog,
                               QHBoxLayout, QLabel, QLineEdit, QListView, QPushButton,
                               QStyledItemDelegate, QStyle, QVBoxLayout, QWidget, QApplication, QMenu,
                               QTabWidget)

from .rendering import BoundedImageCache, PageRenderController, RenderJob, make_render_job
from .selection import TextSelection
from .search import DocumentSearch
from .find_bar import FindBar
from .outline import OutlineDestination, OutlinePanel
from .links import PdfLinks
from .annotations import (Annotations, ELLIPSE_COLOR, ELLIPSE_HIT_TOLERANCE,
                          NOTE_MARKER_SIZE, RECTANGLE_COLOR,
                          RECTANGLE_HIT_TOLERANCE, RECTANGLE_WIDTH, ellipse_stroke_width)
from .note_editor import NoteEditor
from .pdf_writer import capture_source_snapshot, verify_source_snapshot


@dataclass
class DocumentSessionRecovery:
    """Retained values for explicit recovery after releasing a PDF."""
    annotation_session: object
    page: int
    anchor: tuple
    mode: str
    zoom: float
    source_snapshot: object = None
    restored: bool = False
    error: str | None = None
    prepared_output: object = None


class Document(QObject):
    """Lightweight PDF state; render workers belong to the reader."""

    changed = Signal()
    aboutToChange = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.pdf: QPdfDocument | None = None
        self.path: Path | None = None
        self.source_snapshot = None
        self.page_sizes: list[tuple[float, float]] = []
        self.page = 0
        self.mode = "Fit Page"
        self.zoom = 1.0
        self.generation = 0

    @property
    def count(self) -> int:
        return self.pdf.pageCount() if self.pdf else 0

    def open(self, path: str | Path) -> str | None:
        try:
            source_snapshot = capture_source_snapshot(path)
        except (OSError, ValueError) as error:
            return f"This PDF could not be safely opened: {error}"
        candidate = QPdfDocument(self)
        error = candidate.load(str(path))
        if (error != QPdfDocument.Error.None_ or candidate.status() != QPdfDocument.Status.Ready
                or candidate.pageCount() < 1):
            candidate.close()
            candidate.deleteLater()
            if error == QPdfDocument.Error.IncorrectPassword:
                return "Password-protected PDFs are not supported yet."
            return "This PDF could not be opened. Check that the file is readable and valid."

        try:
            verify_source_snapshot(source_snapshot)
        except (OSError, ValueError):
            candidate.close()
            candidate.deleteLater()
            return "The PDF changed while it was being opened."

        self.aboutToChange.emit()
        self._release_document()
        self.generation += 1
        self.pdf = candidate
        self.path = Path(path)
        self.source_snapshot = source_snapshot
        self.page_sizes = []
        for page in range(candidate.pageCount()):
            size = candidate.pagePointSize(page)
            self.page_sizes.append((max(1.0, size.width()), max(1.0, size.height())))
        self.page = 0
        self.mode, self.zoom = "Fit Page", 1.0
        self.changed.emit()
        return None

    def _release_document(self) -> None:
        if self.pdf:
            self.pdf.close()
            self.pdf.deleteLater()
        self.pdf = None
        self.path = None
        self.source_snapshot = None
        self.page_sizes = []
        self.page = 0

    def close(self) -> None:
        self.aboutToChange.emit()
        self._release_document()
        self.generation += 1
        self.changed.emit()

    def set_page(self, page: int) -> None:
        if self.pdf and 0 <= page < self.count and page != self.page:
            self.page = page
            self.changed.emit()

    def set_zoom(self, mode: str, value: float | None = None) -> None:
        if mode == "Manual":
            value = max(0.25, min(5.0, value if value is not None else self.zoom))
        if self.mode == mode and (mode != "Manual" or self.zoom == value):
            return
        self.mode = mode
        if value is not None:
            self.zoom = value
        self.changed.emit()


class PageCanvas(QLabel):
    """Small image-compositing helper retained for transparent PDF render results."""

    def __init__(self):
        super().__init__()
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)

    def show_image(self, image: QImage, logical_size: QSize) -> None:
        pixmap = QPixmap(image.size())
        pixmap.fill(Qt.GlobalColor.white)
        painter = QPainter(pixmap)
        painter.drawImage(0, 0, image)
        painter.end()
        pixmap.setDevicePixelRatio(image.width() / max(1, logical_size.width()))
        self.setPixmap(pixmap)
        self.setFixedSize(logical_size)


def current_page_for_viewport(page_tops: list[int], page_heights: list[int],
                              scroll_top: int, viewport_height: int) -> int:
    """Return the page with the largest visible area; ties favor the earlier page."""
    if not page_tops:
        return 0
    view_top = max(0, scroll_top)
    view_bottom = view_top + max(1, viewport_height)
    first = max(0, bisect_right(page_tops, view_top) - 1)
    best_page = first
    best_overlap = -1
    for page in range(max(0, first - 1), len(page_tops)):
        top = page_tops[page]
        if top >= view_bottom and page > first:
            break
        bottom = top + page_heights[page]
        overlap = max(0, min(view_bottom, bottom) - max(view_top, top))
        if overlap > best_overlap:
            best_overlap = overlap
            best_page = page
    if best_overlap:
        return best_page
    center = view_top + viewport_height / 2
    before = max(0, min(len(page_tops) - 1, bisect_right(page_tops, center) - 1))
    after = min(len(page_tops) - 1, before + 1)
    return min((before, after),
               key=lambda page: abs(page_tops[page] + page_heights[page] / 2 - center))


@dataclass
class _AnnotationMove:
    annotation: object
    generation: int
    press_position: QPointF
    start_pdf: QPointF
    active: bool = False
    delta: tuple[float, float] = (0.0, 0.0)


class ContinuousPageView(QAbstractScrollArea):
    """Virtual document surface that paints only pages near the viewport."""

    currentPageChanged = Signal(int)
    layoutChanged = Signal(float, float)
    layoutMargin = 24
    pageGap = 24
    inkPointEpsilon = 0.75
    inkMaxPoints = 2000

    def __init__(self, reader, parent=None):
        super().__init__(parent)
        self.reader = reader
        self.page_sizes: list[tuple[float, float]] = []
        self.page_rects: list[QRectF] = []
        self.page_tops: list[int] = []
        self.page_heights: list[int] = []
        self.page_bottoms: list[int] = []
        self.virtual_width = 0
        self.total_height = 0
        self.zoom_scale = 1.0
        self._laying_out = False
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.viewport().setMouseTracking(True)
        self._drag_page = None
        self._drag_start = None
        self._drag_end = None
        self._link_press = None
        self._link_press_position = None
        self._annotation_press = None
        self._move_gesture: _AnnotationMove | None = None
        self._ink_mode = False
        self._note_mode = False
        self._rectangle_mode = False
        self._ellipse_mode = False
        self._ink_page = None
        self._ink_generation = None
        self._ink_points: list[tuple[float, float]] = []
        self._shape_draft_kind = None
        self._shape_page = None
        self._shape_generation = None
        self._shape_start = None
        self._shape_end = None
        self._shape_press_position = None
        self._escape_latch = False
        self._drag_timer = QTimer(self, singleShot=True)
        self._drag_timer.setInterval(16)
        self._drag_timer.timeout.connect(self._update_drag)
        self.current_timer = QTimer(self, singleShot=True)
        self.current_timer.setInterval(90)
        self.current_timer.timeout.connect(self._emit_current_page)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setBackgroundRole(QPalette.ColorRole.Base)
        self.viewport().setBackgroundRole(QPalette.ColorRole.Base)
        self.viewport().setAutoFillBackground(True)
        self.horizontalScrollBar().setSingleStep(40)
        self.verticalScrollBar().setSingleStep(40)
        self.horizontalScrollBar().valueChanged.connect(self._scroll_changed)
        self.verticalScrollBar().valueChanged.connect(self._scroll_changed)

    def set_pages(self, sizes: list[tuple[float, float]]) -> None:
        self.page_sizes = list(sizes)
        self.relayout(preserve_anchor=False)
        self.verticalScrollBar().setValue(0)
        self.horizontalScrollBar().setValue(0)
        self.viewport().update()
        self._schedule_current_page()

    def clear_document(self) -> None:
        self.cancel_annotation_move()
        self._clear_link_interaction()
        self._annotation_press = None
        self.set_ink_mode(False)
        self.set_note_mode(False)
        self.set_rectangle_mode(False)
        self.set_ellipse_mode(False)
        self._escape_latch = False
        self._drag_timer.stop()
        self._drag_page = self._drag_start = self._drag_end = None
        self.current_timer.stop()
        self.page_sizes.clear()
        self.page_rects.clear()
        self.page_tops.clear()
        self.page_heights.clear()
        self.page_bottoms.clear()
        self.total_height = 0
        self.virtual_width = 0
        self.horizontalScrollBar().setRange(0, 0)
        self.verticalScrollBar().setRange(0, 0)
        self.viewport().update()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.relayout(preserve_anchor=True)
        self.reader.schedule_render()

    def _fit_scale(self) -> float:
        if not self.page_sizes:
            return 1.0
        available_width = max(1, self.viewport().width() - 2 * self.layoutMargin)
        available_height = max(1, self.viewport().height() - 2 * self.layoutMargin)
        widest = max(width for width, _ in self.page_sizes)
        if self.reader.document.mode == "Manual":
            return self.reader.document.zoom
        width_scale = available_width / widest
        if self.reader.document.mode == "Fit Width":
            return width_scale
        heights = sorted(height for _, height in self.page_sizes)
        typical_height = heights[len(heights) // 2]
        return min(width_scale, available_height / typical_height)

    def _capture_anchor(self) -> tuple[int, float]:
        if not self.page_rects:
            return 0, 0.5
        center_y = self.verticalScrollBar().value() + self.viewport().height() / 2
        page = current_page_for_viewport(self.page_tops, self.page_heights,
                                         round(center_y - self.viewport().height() / 2),
                                         self.viewport().height())
        rect = self.page_rects[page]
        relative = (center_y - rect.top()) / max(1.0, rect.height())
        return page, max(0.0, min(1.0, relative))

    def relayout(self, preserve_anchor: bool = True) -> None:
        self._rest_cursor()
        if not self.page_sizes:
            self.zoom_scale = 1.0
            return
        anchor = self._capture_anchor() if preserve_anchor else None
        old_scale = self.zoom_scale
        scale = self._fit_scale()
        widths = [max(1, round(width * scale)) for width, _ in self.page_sizes]
        heights = [max(1, round(height * scale)) for _, height in self.page_sizes]
        widest = max(widths)
        self.virtual_width = max(self.viewport().width(), widest + 2 * self.layoutMargin)
        cursor = self.layoutMargin
        rects = []
        tops = []
        for width, height in zip(widths, heights):
            tops.append(cursor)
            rects.append(QRectF((self.virtual_width - width) / 2, cursor, width, height))
            cursor += height + self.pageGap
        self.total_height = max(0, cursor - self.pageGap + self.layoutMargin)
        self.page_rects = rects
        self.page_tops = tops
        self.page_heights = heights
        self.page_bottoms = [top + height for top, height in zip(tops, heights)]
        self.zoom_scale = scale

        self._laying_out = True
        self.horizontalScrollBar().setPageStep(self.viewport().width())
        self.verticalScrollBar().setPageStep(self.viewport().height())
        self.horizontalScrollBar().setRange(0, max(0, self.virtual_width - self.viewport().width()))
        self.verticalScrollBar().setRange(0, max(0, self.total_height - self.viewport().height()))
        if anchor is None:
            self.verticalScrollBar().setValue(0)
            self.horizontalScrollBar().setValue(0)
        else:
            page, relative = anchor
            page = min(page, len(rects) - 1)
            target = rects[page].top() + rects[page].height() * relative - self.viewport().height() / 2
            self.verticalScrollBar().setValue(round(target))
        self._laying_out = False
        self.viewport().update()
        self._schedule_current_page()
        if abs(old_scale - scale) > 0.0001:
            self.layoutChanged.emit(old_scale, scale)

    def _scroll_changed(self, _value: int) -> None:
        self._rest_cursor()
        self._link_press = None
        if not self._laying_out:
            self.viewport().update()
            self._schedule_current_page()
            self.reader.schedule_render()

    def _schedule_current_page(self) -> None:
        if self.page_rects and not self.current_timer.isActive():
            self.current_timer.start()

    def _emit_current_page(self) -> None:
        if self.page_rects:
            page = current_page_for_viewport(
                self.page_tops, self.page_heights,
                self.verticalScrollBar().value(), self.viewport().height())
            self.currentPageChanged.emit(page)

    def visible_pages(self, prefetch: int = 1) -> list[int]:
        if not self.page_rects:
            return []
        top = self.verticalScrollBar().value()
        bottom = top + max(1, self.viewport().height())
        first = bisect_left(self.page_bottoms, top)
        last = bisect_right(self.page_tops, bottom)
        first = max(0, first - prefetch)
        last = min(len(self.page_rects), last + prefetch)
        return list(range(first, last))

    def scroll_to_page(self, page: int) -> None:
        if 0 <= page < len(self.page_rects):
            rect = self.page_rects[page]
            value = rect.center().y() - self.viewport().height() / 2
            self.verticalScrollBar().setValue(round(value))
            self.horizontalScrollBar().setValue(0)
            self.currentPageChanged.emit(page)

    def reading_position(self):
        return self._capture_anchor()

    def restore_position(self, page: int, offset: float) -> None:
        if not self.page_rects:
            return
        page = min(max(0, page), len(self.page_rects) - 1)
        rect = self.page_rects[page]
        target = rect.top() + rect.height() * offset - self.viewport().height() / 2
        self.verticalScrollBar().setValue(round(target))
        self.currentPageChanged.emit(page)

    def viewport_to_pdf(self, position, page=None, clamp=False):
        content = QPointF(position.x() + self.horizontalScrollBar().value(),
                          position.y() + self.verticalScrollBar().value())
        if page is None:
            page = bisect_right(self.page_tops, content.y()) - 1
        if not 0 <= page < len(self.page_rects):
            return None
        rect = self.page_rects[page]
        if not clamp and not rect.contains(content):
            return None
        x = min(max(content.x(), rect.left()), rect.right())
        y = min(max(content.y(), rect.top()), rect.bottom())
        width, height = self.page_sizes[page]
        return page, QPointF((x - rect.left()) * width / rect.width(),
                             (y - rect.top()) * height / rect.height())

    def pdf_to_viewport(self, page, point):
        rect = self.page_rects[page]
        width, height = self.page_sizes[page]
        return QPointF(rect.left() + point.x() * rect.width() / width - self.horizontalScrollBar().value(),
                       rect.top() + point.y() * rect.height() / height - self.verticalScrollBar().value())

    def _link_at(self, position):
        hit = self.viewport_to_pdf(position)
        return self.reader.links.hit(*hit) if hit else None

    def _clear_link_interaction(self):
        self._link_press = self._link_press_position = None
        self._rest_cursor()

    def _set_hover_cursor(self, position):
        if self._move_gesture is not None and self._move_gesture.active:
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        if self._ink_mode or self._note_mode or self._rectangle_mode or self._ellipse_mode:
            self.viewport().setCursor(Qt.CursorShape.CrossCursor)
            return
        hit = self.viewport_to_pdf(position)
        annotation = self._annotation_at(hit)
        if annotation is not None and annotation.kind in ("note", "ink", "rectangle", "ellipse"):
            self.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
            return
        link = self._link_at(position)
        self.viewport().setCursor(Qt.CursorShape.PointingHandCursor if link else
                                  Qt.CursorShape.IBeamCursor if hit and
                                  self.reader.selection.text_hit(*hit) else Qt.CursorShape.ArrowCursor)

    def _rest_cursor(self) -> None:
        if self._move_gesture is not None and self._move_gesture.active:
            shape = Qt.CursorShape.ClosedHandCursor
        else:
            shape = (Qt.CursorShape.CrossCursor
                     if self._ink_mode or self._note_mode or self._rectangle_mode or self._ellipse_mode
                     else Qt.CursorShape.ArrowCursor)
        self.viewport().setCursor(shape)

    @property
    def ink_mode(self) -> bool:
        return self._ink_mode

    @property
    def note_mode(self) -> bool:
        return self._note_mode

    @property
    def rectangle_mode(self) -> bool:
        return self._rectangle_mode

    @property
    def ellipse_mode(self) -> bool:
        return self._ellipse_mode

    @property
    def rectangle_drawing(self) -> bool:
        return self._shape_page is not None and self._shape_draft_kind == "rectangle"

    @property
    def ellipse_drawing(self) -> bool:
        return self._shape_page is not None and self._shape_draft_kind == "ellipse"

    @property
    def ink_drawing(self) -> bool:
        return self._ink_page is not None

    @property
    def annotation_moving(self) -> bool:
        return self._move_gesture is not None and self._move_gesture.active

    def cancel_annotation_move(self) -> None:
        if self._move_gesture is None:
            return
        self._move_gesture = None
        self._annotation_press = None
        self._clear_link_interaction()
        self._drag_timer.stop()
        self._drag_page = self._drag_start = self._drag_end = None
        self.viewport().update()

    def _cancel_shape_drawing(self) -> None:
        if self._shape_page is None:
            return
        self._shape_draft_kind = None
        self._shape_page = self._shape_generation = None
        self._shape_start = self._shape_end = None
        self._shape_press_position = None
        self.viewport().update()

    def cancel_rectangle_drawing(self) -> None:
        """Discard the current rectangle preview without changing tool mode."""
        if self.rectangle_drawing:
            self._cancel_shape_drawing()

    def cancel_ellipse_drawing(self) -> None:
        """Discard the current ellipse preview without changing tool mode."""
        if self.ellipse_drawing:
            self._cancel_shape_drawing()

    def _handle_shape_escape(self, kind: str, event) -> bool:
        if (event.type() != QEvent.Type.KeyPress
                or event.key() != Qt.Key.Key_Escape
                or event.modifiers() != Qt.KeyboardModifier.NoModifier):
            return False
        if self._escape_latch:
            return True
        if event.isAutoRepeat() or self._shape_page is None or self._shape_draft_kind != kind:
            return False
        self._escape_latch = True
        self._cancel_shape_drawing()
        return True

    def handle_rectangle_escape(self, event) -> bool:
        """Consume Escape for a live rectangle draft before window-level handlers."""
        return self._handle_shape_escape("rectangle", event)

    def handle_ellipse_escape(self, event) -> bool:
        """Consume Escape for a live ellipse draft before window-level handlers."""
        return self._handle_shape_escape("ellipse", event)

    def _update_annotation_move(self, position) -> None:
        move = self._move_gesture
        if move is None:
            return
        if move.generation != self.reader.document.generation:
            self.cancel_annotation_move()
            return
        if not move.active:
            distance = (position - move.press_position).manhattanLength()
            if distance < QApplication.startDragDistance():
                return
            move.active = True
            self._annotation_press = None
            self._link_press = self._link_press_position = None
            self.reader.annotations.select(move.annotation.id, move.generation)
        self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
        hit = self.viewport_to_pdf(position, move.annotation.page, clamp=True)
        if hit:
            dx = hit[1].x() - move.start_pdf.x()
            dy = hit[1].y() - move.start_pdf.y()
            delta = self.reader.annotations.bounded_move_delta(move.annotation, dx, dy)
            move.delta = delta if delta is not None else (0.0, 0.0)
        self.viewport().update()

    def _note_radius(self) -> float:
        """Half-edge of the fixed-size note marker converted into PDF-page units."""
        return NOTE_MARKER_SIZE / 2 / max(0.001, self.zoom_scale)

    def _annotation_at(self, hit):
        if not hit:
            return None
        scale = max(0.001, self.zoom_scale)
        return self.reader.annotations.at(
            *hit, note_radius=self._note_radius(),
            rectangle_tolerance=RECTANGLE_HIT_TOLERANCE / scale,
            ellipse_tolerance=ELLIPSE_HIT_TOLERANCE / scale)

    def _clamped_page_point(self, page, point):
        width, height = self.page_sizes[page]
        return QPointF(min(max(point.x(), 0.0), width),
                       min(max(point.y(), 0.0), height))

    def set_ink_mode(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled:
            self.cancel_annotation_move()
            self.set_rectangle_mode(False)
            self.set_ellipse_mode(False)
        if enabled and self._note_mode:
            self.set_note_mode(False)
        self._ink_mode = enabled
        if not enabled:
            self.cancel_ink_stroke()
        self.reader.ink_action.setChecked(enabled)
        self._rest_cursor()

    def set_note_mode(self, enabled: bool) -> None:
        """Enter or leave Note placement mode, keeping the QAction and mode in step."""
        enabled = bool(enabled)
        if enabled:
            self.cancel_annotation_move()
            self.set_rectangle_mode(False)
            self.set_ellipse_mode(False)
        if enabled and self._ink_mode:
            self.set_ink_mode(False)
        self._note_mode = enabled
        self.reader.note_action.setChecked(enabled)
        self._rest_cursor()

    def set_rectangle_mode(self, enabled: bool) -> None:
        """Enter or leave Rectangle drawing mode, keeping tool actions exclusive."""
        enabled = bool(enabled)
        if enabled:
            self.cancel_annotation_move()
            if self._ink_mode:
                self.set_ink_mode(False)
            if self._note_mode:
                self.set_note_mode(False)
            if self._ellipse_mode:
                self.set_ellipse_mode(False)
            self.reader.selection.clear()
            self.reader.annotations.select(None, self.reader.document.generation)
            self.setFocus(Qt.FocusReason.OtherFocusReason)
        else:
            self.cancel_rectangle_drawing()
        self._rectangle_mode = enabled
        self.reader.rectangle_action.setChecked(enabled)
        self._rest_cursor()

    def set_ellipse_mode(self, enabled: bool) -> None:
        """Enter or leave Ellipse drawing mode, keeping tool actions exclusive."""
        enabled = bool(enabled)
        if enabled:
            self.cancel_annotation_move()
            if self._ink_mode:
                self.set_ink_mode(False)
            if self._note_mode:
                self.set_note_mode(False)
            if self._rectangle_mode:
                self.set_rectangle_mode(False)
            self.reader.selection.clear()
            self.reader.annotations.select(None, self.reader.document.generation)
            self.setFocus(Qt.FocusReason.OtherFocusReason)
        else:
            self.cancel_ellipse_drawing()
        self._ellipse_mode = enabled
        self.reader.ellipse_action.setChecked(enabled)
        self._rest_cursor()

    def _begin_shape_drawing(self, kind: str, position) -> None:
        self._link_press = self._link_press_position = None
        self._annotation_press = None
        self._move_gesture = None
        self._drag_timer.stop()
        self._drag_page = self._drag_start = self._drag_end = None
        self.reader.selection.clear()
        self.reader.annotations.select(None, self.reader.document.generation)
        hit = self.viewport_to_pdf(position)
        if not hit:
            return
        self._shape_draft_kind = kind
        self._shape_page = hit[0]
        self._shape_generation = self.reader.document.generation
        self._shape_start = self._clamped_page_point(hit[0], hit[1])
        self._shape_end = QPointF(self._shape_start)
        self._shape_press_position = QPointF(position)
        self.viewport().update()

    def _update_shape_drawing(self, position) -> None:
        if self._shape_page is None:
            return
        if self._shape_generation != self.reader.document.generation:
            self._cancel_shape_drawing()
            return
        hit = self.viewport_to_pdf(position, self._shape_page, clamp=True)
        if hit:
            self._shape_end = self._clamped_page_point(self._shape_page, hit[1])
            self.viewport().update()

    def _finish_shape_drawing(self, position) -> None:
        if self._shape_page is None:
            return
        kind = self._shape_draft_kind
        page = self._shape_page
        generation = self._shape_generation
        start = self._shape_start
        press = self._shape_press_position
        self._update_shape_drawing(position)
        end = self._shape_end
        distance = ((QPointF(position) - press).manhattanLength()
                    if press is not None else 0.0)
        self._cancel_shape_drawing()
        if (generation == self.reader.document.generation
                and distance >= QApplication.startDragDistance()
                and start is not None and end is not None):
            rect = (start.x(), start.y(), end.x(), end.y())
            if kind == "rectangle":
                self.reader.annotations.add_rectangle(page, rect)
            elif kind == "ellipse":
                self.reader.annotations.add_ellipse(page, rect)

    def _begin_ink_stroke(self, position) -> None:
        self._link_press = self._link_press_position = None
        self._annotation_press = None
        self._drag_timer.stop()
        self._drag_page = self._drag_start = self._drag_end = None
        hit = self.viewport_to_pdf(position)
        if not hit:
            return
        self._ink_page, self._ink_generation = hit[0], self.reader.document.generation
        self._ink_points = [(hit[1].x(), hit[1].y())]

    def _append_ink_point(self, position) -> None:
        if self._ink_page is None or len(self._ink_points) >= self.inkMaxPoints:
            return
        hit = self.viewport_to_pdf(position, self._ink_page, clamp=True)
        if not hit:
            return
        point = (hit[1].x(), hit[1].y())
        last = self._ink_points[-1]
        if math.hypot(point[0] - last[0], point[1] - last[1]) < self.inkPointEpsilon:
            return
        self._ink_points.append(point)

    def cancel_ink_stroke(self) -> None:
        self._ink_page = self._ink_generation = None
        self._ink_points = []

    def _finish_ink_stroke(self) -> None:
        if (self._ink_page is not None and self._ink_generation is not None
                and self._ink_generation == self.reader.document.generation):
            self.reader.annotations.add_ink(self._ink_page, self._ink_points)
        self.cancel_ink_stroke()

    def _place_note(self, position) -> None:
        """Convert the placement click to PDF coordinates immediately, then edit."""
        self._link_press = self._link_press_position = None
        self._annotation_press = None
        self._drag_timer.stop()
        self._drag_page = self._drag_start = self._drag_end = None
        hit = self.viewport_to_pdf(position)
        if not hit:
            return
        self.reader.place_note(hit[0], (hit[1].x(), hit[1].y()), self.reader.document.generation)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            if self._ink_mode:
                self._begin_ink_stroke(event.position())
                event.accept()
                return
            if self._note_mode:
                self._place_note(event.position())
                event.accept()
                return
            hit = self.viewport_to_pdf(event.position())
            if self._rectangle_mode:
                self._begin_shape_drawing("rectangle", event.position())
                event.accept()
                return
            if self._ellipse_mode:
                self._begin_shape_drawing("ellipse", event.position())
                event.accept()
                return
            annotation = (self._annotation_at(hit)
                          if hit and event.modifiers() in
                          (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.AltModifier) else None)
            movable_annotation = (annotation if annotation is not None
                                  and annotation.kind in ("note", "ink", "rectangle", "ellipse")
                                  and event.modifiers() == Qt.KeyboardModifier.NoModifier
                                  else None)
            self._link_press = (self._link_at(event.position()) if
                                event.modifiers() == Qt.KeyboardModifier.NoModifier
                                else None)
            if self._link_press:
                annotation = None
            self._link_press_position = event.position() if self._link_press else None
            self._annotation_press = ((annotation.id, annotation.generation, event.position())
                                      if annotation else None)
            self._move_gesture = (_AnnotationMove(movable_annotation,
                                                  movable_annotation.generation,
                                                  event.position(), hit[1])
                                  if movable_annotation is not None and hit else None)
            self.reader.annotations.select(None, self.reader.document.generation)
            self.reader.selection.clear()
            self._drag_timer.stop()
            self._drag_page = self._drag_start = self._drag_end = None
            text_drag = (hit and (movable_annotation is None or self._link_press)
                         and self.reader.selection.text_hit(*hit))
            if text_drag:
                self._drag_page, self._drag_start = hit
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._ink_page is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self._append_ink_point(event.position())
            event.accept()
            return
        if ((self._rectangle_mode or self._ellipse_mode)
                and event.buttons() & Qt.MouseButton.LeftButton):
            self._update_shape_drawing(event.position())
            event.accept()
            return
        if self._move_gesture is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self._update_annotation_move(event.position())
            event.accept()
            return
        if (self._annotation_press is not None and
                event.buttons() & Qt.MouseButton.LeftButton and
                (event.position() - self._annotation_press[2]).manhattanLength()
                >= QApplication.startDragDistance()):
            self._annotation_press = None
        if (self._link_press_position is not None and
                event.buttons() & Qt.MouseButton.LeftButton and
                (event.position() - self._link_press_position).manhattanLength()
                >= QApplication.startDragDistance()):
            self._link_press = self._link_press_position = None
            if self._drag_page is not None:
                self.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        if self._drag_page is not None and event.buttons() & Qt.MouseButton.LeftButton:
            hit = self.viewport_to_pdf(event.position(), self._drag_page, clamp=True)
            if hit:
                self._drag_end = hit[1]
                if not self._drag_timer.isActive():
                    self._drag_timer.start()
            event.accept()
            return
        if not event.buttons():
            self._set_hover_cursor(event.position())
        else:
            hit = self.viewport_to_pdf(event.position())
            self.viewport().setCursor(Qt.CursorShape.IBeamCursor if hit and
                                      self.reader.selection.text_hit(*hit) else Qt.CursorShape.ArrowCursor)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if (self.rectangle_drawing or self._rectangle_mode
                    or self.ellipse_drawing or self._ellipse_mode):
                self._finish_shape_drawing(event.position())
                self._rest_cursor()
                event.accept()
                return
            if self._ink_page is not None:
                self._append_ink_point(event.position())
                self._finish_ink_stroke()
                self._rest_cursor()
                event.accept()
                return
            if self._move_gesture is not None:
                self._update_annotation_move(event.position())
                move = self._move_gesture
                if move is not None and move.active:
                    self._move_gesture = None
                    self._annotation_press = None
                    self._link_press = self._link_press_position = None
                    self._drag_timer.stop()
                    self._drag_page = self._drag_start = self._drag_end = None
                    if move.generation == self.reader.document.generation:
                        self.reader.annotations.move(move.annotation, *move.delta)
                    self._set_hover_cursor(event.position())
                    event.accept()
                    return
                self._move_gesture = None
            annotation_press = self._annotation_press
            self._annotation_press = None
            target = self._link_press
            position = self._link_press_position
            self._link_press = self._link_press_position = None
            if (target is not None and position is not None
                    and event.modifiers() == Qt.KeyboardModifier.NoModifier
                    and (event.position() - position).manhattanLength() < QApplication.startDragDistance()
                    and target == self._link_at(event.position())):
                self._drag_timer.stop()
                self._drag_page = self._drag_start = self._drag_end = None
                self.reader.links.activate(target)
                event.accept()
                return
            hit = self.viewport_to_pdf(event.position())
            annotation = self._annotation_at(hit)
            if (annotation_press and annotation and annotation.id == annotation_press[0]
                    and (event.position() - annotation_press[2]).manhattanLength()
                    < QApplication.startDragDistance()):
                self._drag_timer.stop()
                self._drag_page = self._drag_start = self._drag_end = None
                self.reader.annotations.select(annotation_press[0], annotation_press[1])
                self._set_hover_cursor(event.position())
                event.accept()
                return
        if event.button() == Qt.MouseButton.LeftButton and self._drag_page is not None:
            hit = self.viewport_to_pdf(event.position(), self._drag_page, clamp=True)
            if hit:
                self._drag_end = hit[1]
                self._drag_timer.stop()
                self._update_drag()
            self._drag_page = self._drag_start = self._drag_end = None
            self._set_hover_cursor(event.position())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _update_drag(self):
        if self._drag_page is not None and self._drag_end is not None:
            self.reader.selection.drag(self._drag_page, self._drag_start, self._drag_end)

    def keyPressEvent(self, event):
        control = Qt.KeyboardModifier.ControlModifier
        shift = Qt.KeyboardModifier.ShiftModifier
        undo_redo_key = ((event.key() == Qt.Key.Key_Z
                          and event.modifiers() in (control, control | shift))
                         or (event.key() == Qt.Key.Key_Y and event.modifiers() == control))
        if self._ink_page is not None and undo_redo_key:
            # Reached when no history entry exists: Undo/Redo never commits or records a partial stroke.
            self.cancel_ink_stroke()
            event.accept()
            return
        if self._shape_page is not None and undo_redo_key:
            self._cancel_shape_drawing()
            event.accept()
            return
        if (event.key() == Qt.Key.Key_Escape
                and event.modifiers() == Qt.KeyboardModifier.NoModifier):
            if self._escape_latch or event.isAutoRepeat():
                event.accept()
                return
            if self.handle_rectangle_escape(event) or self.handle_ellipse_escape(event):
                event.accept()
                return
            if self._move_gesture is not None:
                self._escape_latch = True
                self.cancel_annotation_move()
                event.accept()
                return
            if self._ink_page is not None:
                self._escape_latch = True
                self.cancel_ink_stroke()
                event.accept()
                return
            if self._ink_mode:
                self._escape_latch = True
                self.set_ink_mode(False)
                event.accept()
                return
            if self._note_mode:
                self._escape_latch = True
                self.set_note_mode(False)
                event.accept()
                return
            if self._rectangle_mode:
                self._escape_latch = True
                self.set_rectangle_mode(False)
                event.accept()
                return
            if self._ellipse_mode:
                self._escape_latch = True
                self.set_ellipse_mode(False)
                event.accept()
                return
        if event.modifiers() == Qt.KeyboardModifier.NoModifier and self.reader.annotations.selected_id:
            if event.key() == Qt.Key.Key_Delete:
                self.reader.annotations.delete_selected()
                event.accept()
                return
            if event.key() == Qt.Key.Key_Escape:
                self.reader.annotations.select(None, self.reader.document.generation)
                event.accept()
                return
        if event.key() == Qt.Key.Key_Escape and self.reader.selection.valid():
            self.reader.selection.clear()
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and not event.isAutoRepeat():
            self._escape_latch = False
        super().keyReleaseEvent(event)

    def focusOutEvent(self, event):
        self._escape_latch = False
        self.cancel_annotation_move()
        self._cancel_shape_drawing()
        super().focusOutEvent(event)

    def selection_at(self, position):
        selection = self.reader.selection
        if not selection.valid():
            return False
        hit = self.viewport_to_pdf(position)
        if not hit or hit[0] != selection.page:
            return False
        point = hit[1]
        return any(polygon.containsPoint(point, Qt.FillRule.OddEvenFill)
                   for polygon in selection.result.bounds())

    def contextMenuEvent(self, event):
        if self.selection_at(event.pos()):
            menu = QMenu(self)
            menu.addAction(self.reader.copy_action)
            menu.exec(event.globalPos())
            return
        hit = self.viewport_to_pdf(event.pos())
        note = self._annotation_at(hit)
        if note is not None and note.kind == "note":
            self.reader.annotations.select(note.id, self.reader.document.generation)
            menu = QMenu(self)
            menu.addAction(self.reader.edit_note_action)
            menu.exec(event.globalPos())
            return
        super().contextMenuEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        if not self.page_rects:
            return
        v_offset = self.verticalScrollBar().value()
        h_offset = self.horizontalScrollBar().value()
        dirty_top = event.rect().top() + v_offset
        dirty_bottom = event.rect().bottom() + v_offset
        first = bisect_left(self.page_bottoms, dirty_top)
        for page in range(first, len(self.page_rects)):
            source_rect = self.page_rects[page]
            if source_rect.top() > dirty_bottom:
                break
            rect = source_rect.translated(-h_offset, -v_offset)
            painter.fillRect(rect.translated(4, 5), QColor(0, 0, 0, 24))
            painter.fillRect(rect, Qt.GlobalColor.white)
            image = self.reader.page_image(page)
            if image is not None:
                painter.drawImage(rect, image)
            search = self.reader.search
            search_results = search.results_for_page(page)
            active_search_result = search.active_result
            selection = self.reader.selection
            selection_visible = selection.valid() and selection.page == page
            annotations = [item for item in self.reader.annotations.items
                           if item.page == page and item.generation == self.reader.document.generation]
            shape_preview = (self._shape_page == page
                             and self._shape_generation == self.reader.document.generation
                             and self._shape_start is not None
                             and self._shape_end is not None)
            if search_results or selection_visible or annotations or shape_preview:
                width, height = self.page_sizes[page]
                transform = QTransform().translate(rect.left(), rect.top()).scale(rect.width() / width, rect.height() / height)
                for item in annotations:
                    painter.save()
                    move = self._move_gesture
                    dx, dy = ((move.delta if move is not None and move.active
                               and move.generation == self.reader.document.generation
                               and move.annotation.id == item.id else (0.0, 0.0)))
                    if item.kind == "ink":
                        mapped = [transform.map(QPointF(x + dx, y + dy))
                                  for x, y in item.points]
                        pen = QPen(QColor(24, 32, 44), item.width * transform.m11())
                        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                        painter.setPen(pen)
                        for start, end in zip(mapped, mapped[1:]):
                            painter.drawLine(start, end)
                        if item.id == self.reader.annotations.selected_id:
                            selected = QPen(QColor(70, 105, 160, 200),
                                            item.width * transform.m11() + 4.0,
                                            Qt.PenStyle.DashLine)
                            selected.setCapStyle(Qt.PenCapStyle.RoundCap)
                            selected.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                            painter.setPen(selected)
                            for start, end in zip(mapped, mapped[1:]):
                                painter.drawLine(start, end)
                        painter.restore()
                        continue
                    if item.kind == "note":
                        center = transform.map(QPointF(item.anchor[0] + dx,
                                                       item.anchor[1] + dy))
                        half = NOTE_MARKER_SIZE / 2
                        marker = QRectF(center.x() - half, center.y() - half,
                                        NOTE_MARKER_SIZE, NOTE_MARKER_SIZE)
                        painter.setPen(QPen(QColor(151, 121, 40), 1))
                        painter.setBrush(QColor(255, 232, 140, 235))
                        painter.drawRect(marker)
                        fold = NOTE_MARKER_SIZE * 0.34
                        painter.setBrush(QColor(223, 197, 112, 235))
                        painter.drawPolygon(QPolygonF([QPointF(marker.right(), marker.bottom() - fold),
                                                       QPointF(marker.right() - fold, marker.bottom()),
                                                       QPointF(marker.right(), marker.bottom())]))
                        if item.id == self.reader.annotations.selected_id:
                            painter.setBrush(Qt.BrushStyle.NoBrush)
                            painter.setPen(QPen(QColor(70, 105, 160, 220), 2, Qt.PenStyle.DashLine))
                            painter.drawRect(marker.adjusted(-2, -2, 2, 2))
                        painter.restore()
                        continue
                    if item.kind == "rectangle":
                        left, top, right, bottom = item.rect
                        rectangle = transform.mapRect(
                            QRectF(left + dx, top + dy, right - left, bottom - top))
                        painter.setBrush(Qt.BrushStyle.NoBrush)
                        painter.setPen(QPen(QColor(*RECTANGLE_COLOR),
                                            RECTANGLE_WIDTH * transform.m11()))
                        painter.drawRect(rectangle)
                        if item.id == self.reader.annotations.selected_id:
                            painter.setPen(QPen(QColor(70, 105, 160, 220), 1.5,
                                                Qt.PenStyle.DashLine))
                            painter.drawRect(rectangle.adjusted(-2, -2, 2, 2))
                        painter.restore()
                        continue
                    if item.kind == "ellipse":
                        left, top, right, bottom = item.rect
                        ellipse = transform.mapRect(
                            QRectF(left + dx, top + dy, right - left, bottom - top))
                        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                        painter.setBrush(Qt.BrushStyle.NoBrush)
                        stroke = ellipse_stroke_width(right - left, bottom - top)
                        painter.setPen(QPen(QColor(*ELLIPSE_COLOR), stroke * transform.m11()))
                        painter.drawEllipse(ellipse)
                        if item.id == self.reader.annotations.selected_id:
                            painter.setPen(QPen(QColor(70, 105, 160, 220), 1.5,
                                                Qt.PenStyle.DashLine))
                            painter.drawRect(ellipse.adjusted(-2, -2, 2, 2))
                        painter.restore()
                        continue
                    for region in item.regions:
                        polygon = transform.map(QPolygonF([QPointF(x, y) for x, y in region]))
                        bounds = polygon.boundingRect()
                        if item.kind == "highlight":
                            painter.setPen(Qt.PenStyle.NoPen)
                            painter.setBrush(QColor(255, 220, 40, 105))
                            painter.drawPolygon(polygon)
                        else:
                            painter.setPen(QPen(QColor(205, 91, 32, 220), 1.5))
                            y = bounds.bottom() if item.kind == "underline" else bounds.center().y()
                            painter.drawLine(QPointF(bounds.left(), y), QPointF(bounds.right(), y))
                        if item.id == self.reader.annotations.selected_id:
                            painter.setBrush(Qt.BrushStyle.NoBrush)
                            painter.setPen(QPen(QColor(70, 105, 160, 200), 1, Qt.PenStyle.DashLine))
                            painter.drawPolygon(polygon)
                    painter.restore()
                if shape_preview:
                    x1, y1 = self._shape_start.x(), self._shape_start.y()
                    x2, y2 = self._shape_end.x(), self._shape_end.y()
                    preview = transform.mapRect(QRectF(min(x1, x2), min(y1, y2),
                                                       abs(x2 - x1), abs(y2 - y1)))
                    is_ellipse = self._shape_draft_kind == "ellipse"
                    color = QColor(*(ELLIPSE_COLOR if is_ellipse else RECTANGLE_COLOR))
                    color.setAlpha(190)
                    stroke_width = (ellipse_stroke_width(abs(x2 - x1), abs(y2 - y1))
                                    if is_ellipse else RECTANGLE_WIDTH)
                    painter.save()
                    painter.setClipRect(rect, Qt.ClipOperation.IntersectClip)
                    if is_ellipse:
                        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.setPen(QPen(color, stroke_width * transform.m11(),
                                        Qt.PenStyle.DashLine))
                    if is_ellipse:
                        painter.drawEllipse(preview)
                    else:
                        painter.drawRect(preview)
                    painter.restore()
                if search_results:
                    painter.save()
                    for result in search_results:
                        if result.generation != self.reader.document.generation:
                            continue
                        active = result is active_search_result
                        fill = QColor(255, 126, 0, 158) if active else QColor(255, 211, 0, 94)
                        outline = QColor(184, 65, 0, 225) if active else QColor(158, 123, 0, 145)
                        painter.setPen(QPen(outline, 1.5 if active else 1))
                        painter.setBrush(fill)
                        for polygon in result.bounds:
                            painter.drawPolygon(transform.map(polygon))
                    painter.restore()
                if selection_visible:
                    color = self.palette().color(QPalette.ColorRole.Highlight)
                    color.setAlpha(115)
                    painter.setPen(QPen(color, 3))
                    painter.setBrush(color)
                    for polygon in selection.result.bounds():
                        painter.drawPolygon(transform.map(polygon))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor("#aeb4bb"), 1))
            painter.drawRect(rect.adjusted(0, 0, -1, -1))
        painter.end()


class ThumbnailModel(QAbstractListModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.page_count = 0

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else self.page_count

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < self.page_count:
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            return str(index.row() + 1)
        return None

    def set_page_count(self, count: int) -> None:
        if count == self.page_count:
            return
        self.beginResetModel()
        self.page_count = count
        self.endResetModel()


class ThumbnailDelegate(QStyledItemDelegate):
    item_width = 168
    item_height = 190

    def __init__(self, reader, parent=None):
        super().__init__(parent)
        self.reader = reader

    def sizeHint(self, option, index):
        return QSize(self.item_width, self.item_height)

    def paint(self, painter, option, index):
        painter.save()
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        background = option.palette.color(
            QPalette.ColorRole.Highlight if selected else QPalette.ColorRole.Base)
        painter.fillRect(option.rect, background)
        content = option.rect.adjusted(12, 8, -12, -30)
        image = self.reader.thumbnail_image(index.row())
        if image is None:
            page_width, page_height = self.reader.document.page_sizes[index.row()]
            ratio = min(content.width() / page_width, content.height() / page_height)
            image_width = max(1, round(page_width * ratio))
            image_height = max(1, round(page_height * ratio))
            image_rect = QRectF(content.center().x() - image_width / 2,
                                content.center().y() - image_height / 2,
                                image_width, image_height)
            painter.fillRect(image_rect, Qt.GlobalColor.white)
            painter.setPen(QPen(QColor("#aeb4bb"), 1))
            painter.drawRect(image_rect.adjusted(0, 0, -1, -1))
        else:
            ratio = min(content.width() / image.width(), content.height() / image.height())
            image_width = image.width() * ratio
            image_height = image.height() * ratio
            image_rect = QRectF(content.center().x() - image_width / 2,
                                content.center().y() - image_height / 2,
                                image_width, image_height)
            painter.fillRect(image_rect, Qt.GlobalColor.white)
            painter.drawImage(image_rect, image)
            painter.setPen(QPen(QColor("#aeb4bb"), 1))
            painter.drawRect(image_rect.adjusted(0, 0, -1, -1))
        painter.setPen(option.palette.color(QPalette.ColorRole.Text))
        painter.drawText(option.rect.adjusted(4, option.rect.height() - 24, -4, -2),
                         Qt.AlignmentFlag.AlignCenter, index.data())
        painter.restore()


class Reader(QWidget):
    """Navigation, zoom, virtual page drawing, and lazy thumbnail coordination."""

    sidebarStateChanged = Signal(bool, str)

    def __init__(self, document: Document, parent=None):
        super().__init__(parent)
        self.document = document
        self.links = PdfLinks(document, self.navigate_to_destination, self)
        self.selection = TextSelection(document, self)
        self.annotations = Annotations(document, self)
        self.search = DocumentSearch(document, self)
        self.full_cache = BoundedImageCache(8, 96 * 1024 * 1024)
        self.thumbnail_cache = BoundedImageCache(32, 8 * 1024 * 1024)
        self.controller: PageRenderController | None = None
        self._pdf_release_pending = None
        self.pending_session_recovery: DocumentSessionRecovery | None = None
        self._full_jobs: dict[int, RenderJob] = {}
        self._zoom_revision = 0
        self._view_generation = -1
        self._view_zoom = (document.mode, document.zoom)
        self._sidebar_visible = True
        self._sidebar_mode = "thumbnails"
        self._render_timer = QTimer(self, singleShot=True)
        self._render_timer.setInterval(70)
        self._render_timer.timeout.connect(self._request_visible_pages)
        self.wheel_amount = 0
        self.wheel_kind = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        bar = QHBoxLayout()
        self.previous = QPushButton("Previous")
        self.previous.setToolTip("Previous page (Page Up)")
        self.next = QPushButton("Next")
        self.next.setToolTip("Next page (Page Down)")
        self.page = QLineEdit()
        self.page.setAccessibleName("Current page")
        self.page.setFixedWidth(55)
        self.page.setValidator(QIntValidator(1, 9999999, self.page))
        self.total = QLabel("/ 0")
        self.out = QPushButton("−")
        self.out.setToolTip("Zoom out")
        self.zoom = QComboBox()
        self.zoom.setAccessibleName("Zoom")
        self.zoom.addItems(["Fit Page", "Fit Width", "100%"])
        self.inside = QPushButton("+")
        self.inside.setToolTip("Zoom in")
        for widget in (self.previous, self.page, self.total, self.next,
                       self.out, self.zoom, self.inside):
            bar.addWidget(widget)
        bar.addStretch()
        layout.addLayout(bar)

        self.find_bar = FindBar(self.search, self)
        self.find_bar.closeRequested.connect(self.close_find_bar)
        self.find_bar.hide()
        layout.addWidget(self.find_bar)

        content = QHBoxLayout()
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(0)
        self.sidebar = QWidget(self)
        self.sidebar.setFixedWidth(184)
        sidebar_layout = QVBoxLayout(self.sidebar)
        sidebar_layout.setContentsMargins(4, 4, 8, 4)
        sidebar_layout.setSpacing(4)
        self.thumbnail_model = ThumbnailModel(self)
        self.thumbnail_list = QListView()
        self.thumbnail_list.setAccessibleName("Page thumbnails")
        self.thumbnail_list.setModel(self.thumbnail_model)
        self.thumbnail_list.setItemDelegate(ThumbnailDelegate(self, self.thumbnail_list))
        self.thumbnail_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.thumbnail_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.thumbnail_list.setUniformItemSizes(True)
        self.thumbnail_list.setSpacing(0)
        thumbnails_tab = QWidget(self.sidebar)
        thumbnails_layout = QVBoxLayout(thumbnails_tab)
        thumbnails_layout.setContentsMargins(0, 0, 0, 0)
        thumbnails_heading = QLabel("Thumbnails", thumbnails_tab)
        thumbnails_heading.setAlignment(Qt.AlignmentFlag.AlignCenter)
        thumbnails_layout.addWidget(thumbnails_heading)
        thumbnails_layout.addWidget(self.thumbnail_list, 1)
        self.outline_panel = OutlinePanel(self.sidebar)
        self.sidebar_tabs = QTabWidget(self.sidebar)
        self.sidebar_tabs.setObjectName("navigationSidebarTabs")
        self.sidebar_tabs.addTab(thumbnails_tab, "Thumbnails")
        self.sidebar_tabs.addTab(self.outline_panel, "Outline")
        sidebar_layout.addWidget(self.sidebar_tabs)
        content.addWidget(self.sidebar)
        self.page_view = ContinuousPageView(self, self)
        self.selection.changed.connect(self.page_view.viewport().update)
        self.annotations.changed.connect(self.page_view.viewport().update)
        self.markup_actions = {}
        for kind in ("highlight", "underline", "strikeout"):
            action = QAction(kind.title(), self)
            action.setEnabled(False)
            action.triggered.connect(lambda _checked=False, value=kind:
                                     self.annotations.create(value, self.selection))
            self.markup_actions[kind] = action
        self.selection.changed.connect(lambda: [action.setEnabled(self.selection.valid())
                                                for action in self.markup_actions.values()])
        self.ink_action = QAction("&Ink", self, checkable=True)
        self.ink_action.triggered.connect(
            lambda checked: self.page_view.set_ink_mode(checked))
        self.note_action = QAction("&Note", self, checkable=True)
        self.note_action.triggered.connect(
            lambda checked: self.page_view.set_note_mode(checked))
        self.rectangle_action = QAction("&Rectangle", self, checkable=True)
        self.rectangle_action.triggered.connect(
            lambda checked: self.page_view.set_rectangle_mode(checked))
        self.ellipse_action = QAction("&Ellipse", self, checkable=True)
        self.ellipse_action.triggered.connect(
            lambda checked: self.page_view.set_ellipse_mode(checked))
        self.edit_note_action = QAction("Edit &Note", self)
        self.edit_note_action.setEnabled(False)
        self.edit_note_action.triggered.connect(self.edit_selected_note)
        self.annotations.changed.connect(self._sync_note_actions)
        self.undo_action = QAction("&Undo", self)
        self.undo_action.setShortcut(QKeySequence.StandardKey.Undo)
        self.undo_action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        self.undo_action.triggered.connect(self.undo_annotation)
        self.redo_action = QAction("&Redo", self)
        self.redo_action.setShortcuts([QKeySequence("Ctrl+Shift+Z"),
                                       QKeySequence(QKeySequence.StandardKey.Redo)])
        self.redo_action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        self.redo_action.triggered.connect(self.redo_annotation)
        self.annotations.changed.connect(self._sync_history_actions)
        self._sync_history_actions()
        self.copy_action = QAction("&Copy", self)
        self.copy_action.setShortcut(QKeySequence.StandardKey.Copy)
        self.copy_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.copy_action.triggered.connect(self.copy_selection)
        self.copy_action.setEnabled(False)
        self.select_all_action = QAction("Select &All", self)
        self.select_all_action.setShortcut(QKeySequence.StandardKey.SelectAll)
        self.select_all_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.select_all_action.triggered.connect(self.select_current_page)
        self.page_view.addAction(self.copy_action)
        self.page_view.addAction(self.select_all_action)
        self.selection.changed.connect(lambda: self.copy_action.setEnabled(self.selection.valid()))
        content.addWidget(self.page_view, 1)
        layout.addLayout(content, 1)
        self.search.changed.connect(self.page_view.viewport().update)
        self.search.activeResultChanged.connect(self._navigate_to_search_result)

        self.previous.clicked.connect(lambda: self.navigate_to_page(document.page - 1))
        self.next.clicked.connect(lambda: self.navigate_to_page(document.page + 1))
        self.page.returnPressed.connect(self.enter_page)
        self.zoom.activated.connect(self.select_zoom)
        self.out.clicked.connect(lambda: self.step_zoom(-1))
        self.inside.clicked.connect(lambda: self.step_zoom(1))
        self.thumbnail_list.clicked.connect(lambda index: self.navigate_to_page(index.row()))
        self.thumbnail_list.verticalScrollBar().valueChanged.connect(self.schedule_render)
        self.sidebar_tabs.currentChanged.connect(self._on_sidebar_tab_changed)
        self.outline_panel.destinationActivated.connect(self.navigate_to_destination)
        self.page_view.currentPageChanged.connect(self._on_current_page)
        self.page_view.layoutChanged.connect(self._on_layout_changed)
        self.page_view.viewport().installEventFilter(self)
        self.document.aboutToChange.connect(self._reset_document_state)
        self.document.changed.connect(self.update_state)
        self.update_state()

    def eventFilter(self, watched, event):
        if watched is self.page_view.viewport() and event.type() == QEvent.Type.Leave:
            shape = (Qt.CursorShape.ClosedHandCursor if self.page_view.annotation_moving
                     else Qt.CursorShape.CrossCursor if
                     (self.page_view.ink_mode or self.page_view.note_mode
                      or self.page_view.rectangle_mode or self.page_view.ellipse_mode)
                     else Qt.CursorShape.ArrowCursor)
            self.page_view.viewport().setCursor(shape)
        if (watched is self.page_view.viewport() and event.type() == QEvent.Type.Wheel
                and self.document.pdf):
            if event.modifiers() == Qt.KeyboardModifier.ControlModifier:
                pixel = event.pixelDelta().y()
                delta = pixel if pixel else event.angleDelta().y()
                if delta:
                    kind = (bool(pixel), 1 if delta > 0 else -1)
                    if kind != self.wheel_kind:
                        self.wheel_amount = 0
                        self.wheel_kind = kind
                    self.wheel_amount += abs(delta)
                    threshold = 40 if pixel else 120
                    if self.wheel_amount >= threshold:
                        self.wheel_amount = 0
                        self.step_zoom(kind[1])
                    event.accept()
                    return True
                if event.phase() == Qt.ScrollPhase.ScrollEnd:
                    self.wheel_amount = 0
                    self.wheel_kind = None
            elif (event.modifiers() == Qt.KeyboardModifier.NoModifier
                  and event.pixelDelta().y()):
                bar = self.page_view.verticalScrollBar()
                bar.setValue(bar.value() - event.pixelDelta().y())
                event.accept()
                return True
        return super().eventFilter(watched, event)

    def _reset_document_state(self) -> None:
        self._render_timer.stop()
        self.links.attach(None)
        self.outline_panel.set_document(None, None)
        if self.controller:
            self.controller.close()
            self.controller = None
        self.full_cache.clear()
        self.thumbnail_cache.clear()
        self._full_jobs.clear()
        self.thumbnail_model.set_page_count(0)
        self.thumbnail_list.setCurrentIndex(QModelIndex())
        self.page_view.clear_document()
        self._view_generation = -1
        self._zoom_revision += 1

    def release_pdf_resources(self) -> None:
        """Synchronously release the active PDF and its dependent Qt objects.

        The caller must capture any annotations it needs before invoking this.
        Only deferred deletion events for the retired objects are delivered.
        """
        if QThread.currentThread() != self.thread():
            raise RuntimeError("PDF resources must be released on the reader's thread")
        pdf = self.document.pdf
        if pdf is None:
            if self._pdf_release_pending is not None:
                pending_pdf, controller, renderer, link_model, outline_model = self._pdf_release_pending
                for obj in (renderer, link_model, outline_model, controller, pending_pdf):
                    if obj is not None and shiboken6.isValid(obj):
                        if obj is controller:
                            obj.deleteLater()
                        QCoreApplication.sendPostedEvents(obj, QEvent.Type.DeferredDelete)
                        if shiboken6.isValid(obj):
                            raise RuntimeError("A PDF resource could not be destroyed")
                self._pdf_release_pending = None
            if self.controller is not None:
                raise RuntimeError("Renderer exists without an open PDF")
            return
        if self._pdf_release_pending is None:
            controller = self.controller
            renderer = controller.renderer if controller else None
            link_model = self.links.model
            outline_model = self.outline_panel.model
            if outline_model is self.outline_panel._empty_model:
                outline_model = None
            self._pdf_release_pending = (pdf, controller, renderer, link_model, outline_model)
            self._reset_document_state()
        else:
            old_pdf, controller, renderer, link_model, outline_model = self._pdf_release_pending
            if old_pdf is not pdf:
                raise RuntimeError("A previous PDF release remains incomplete")
        for obj in (renderer, link_model, outline_model):
            if obj is not None and shiboken6.isValid(obj):
                QCoreApplication.sendPostedEvents(obj, QEvent.Type.DeferredDelete)
                if shiboken6.isValid(obj):
                    raise RuntimeError("A dependent PDF object could not be destroyed")
        if controller is not None and shiboken6.isValid(controller):
            controller.deleteLater()
            QCoreApplication.sendPostedEvents(controller, QEvent.Type.DeferredDelete)
            if shiboken6.isValid(controller):
                raise RuntimeError("PDF render controller could not be destroyed")
        self.document.close()
        if shiboken6.isValid(pdf):
            QCoreApplication.sendPostedEvents(pdf, QEvent.Type.DeferredDelete)
        if shiboken6.isValid(pdf):
            raise RuntimeError("PDF document could not be destroyed")
        self._pdf_release_pending = None

    def release_and_reopen_session(self) -> DocumentSessionRecovery:
        """Release, reopen and restore an unchanged PDF, retaining failed state."""
        if self.pending_session_recovery is not None:
            raise RuntimeError("A previous session is awaiting recovery")
        session = self.annotations.capture_session()
        recovery = DocumentSessionRecovery(session, self.document.page,
                                           self.page_view.reading_position(),
                                           self.document.mode, self.document.zoom)
        self.pending_session_recovery = recovery
        try:
            recovery.source_snapshot = capture_source_snapshot(session.path)
            if recovery.source_snapshot.state[:2] != session.identity:
                raise ValueError("Source identity changed during capture")
        except Exception as error:
            recovery.error = f"{type(error).__name__}: {error}"
            return recovery
        return self.restore_released_session(recovery)

    def prepare_session_recovery(self, source_snapshot) -> DocumentSessionRecovery:
        """Capture recoverable state against the document's opening snapshot."""
        if self.pending_session_recovery is not None:
            raise RuntimeError("A previous session is awaiting recovery")
        session = self.annotations.capture_session()
        if (source_snapshot is None or source_snapshot.path != session.path
                or source_snapshot.state[:2] != session.identity):
            raise ValueError("The open document does not match its source snapshot")
        recovery = DocumentSessionRecovery(session, self.document.page,
                                           self.page_view.reading_position(),
                                           self.document.mode, self.document.zoom,
                                           source_snapshot)
        self.pending_session_recovery = recovery
        return recovery

    def restore_released_session(self, recovery: DocumentSessionRecovery) -> DocumentSessionRecovery:
        """Retry an explicit recovery; never restore over another document."""
        if recovery is not self.pending_session_recovery or recovery.restored:
            raise ValueError("Session recovery is not pending")
        try:
            if recovery.source_snapshot is None:
                raise ValueError("Source content evidence was not captured")
            if recovery.source_snapshot.state[:2] != recovery.annotation_session.identity:
                raise ValueError("Source identity changed during capture")
            verify_source_snapshot(recovery.source_snapshot)
            if self.document.pdf is not None:
                if self.document.path != recovery.annotation_session.path:
                    raise ValueError("A different document is open")
                if self.document.generation == recovery.annotation_session.generation:
                    self.release_pdf_resources()
            else:
                self.release_pdf_resources()
            if self.document.pdf is None:
                verify_source_snapshot(recovery.source_snapshot)
                error = self.document.open(recovery.annotation_session.path)
                if error:
                    raise RuntimeError(error)
            verify_source_snapshot(recovery.source_snapshot)
            self.document.set_zoom(recovery.mode, recovery.zoom)
            self.document.set_page(recovery.page)
            self.page_view.restore_position(*recovery.anchor)
            self.annotations.restore_session(recovery.annotation_session)
            recovery.restored = True
            recovery.error = None
            self.pending_session_recovery = None
        except Exception as error:
            recovery.error = f"{type(error).__name__}: {error}"
        return recovery

    def undo_annotation(self) -> bool:
        """Undo the newest annotation mutation, or discard an unfinished stroke."""
        if self.page_view.ink_drawing:
            self.page_view.cancel_ink_stroke()
            return False
        if self.page_view.rectangle_drawing:
            self.page_view.cancel_rectangle_drawing()
            return False
        if self.page_view.ellipse_drawing:
            self.page_view.cancel_ellipse_drawing()
            return False
        if self.page_view.annotation_moving:
            self.page_view.cancel_annotation_move()
            return False
        return self.annotations.undo()

    def redo_annotation(self) -> bool:
        """Redo the newest reversed annotation mutation, or discard an unfinished stroke."""
        if self.page_view.ink_drawing:
            self.page_view.cancel_ink_stroke()
            return False
        if self.page_view.rectangle_drawing:
            self.page_view.cancel_rectangle_drawing()
            return False
        if self.page_view.ellipse_drawing:
            self.page_view.cancel_ellipse_drawing()
            return False
        if self.page_view.annotation_moving:
            self.page_view.cancel_annotation_move()
            return False
        return self.annotations.redo()

    def _sync_history_actions(self) -> None:
        self.undo_action.setEnabled(self.annotations.can_undo)
        self.redo_action.setEnabled(self.annotations.can_redo)

    def _sync_note_actions(self) -> None:
        selected = self.annotations.get(self.annotations.selected_id)
        self.edit_note_action.setEnabled(selected is not None and selected.kind == "note")

    def place_note(self, page, anchor, generation) -> None:
        """Open the transient editor for a candidate note; only an accepted edit commits."""
        if generation != self.document.generation or self.document.pdf is None:
            return
        editor = NoteEditor("", self)
        accepted = editor.exec() == QDialog.DialogCode.Accepted
        text = editor.text()
        editor.deleteLater()
        if not accepted or generation != self.document.generation:
            return
        self.annotations.add_note(page, anchor, text)

    def edit_selected_note(self) -> None:
        """Reopen the editor for the selected note, when a note is selected."""
        item = self.annotations.get(self.annotations.selected_id)
        if item is None or item.kind != "note":
            return
        self.edit_note(item)

    def edit_note(self, item) -> None:
        """Replace one Note with edited text, keeping id, page, anchor, and generation."""
        generation = item.generation
        if generation != self.document.generation or self.document.pdf is None:
            return
        editor = NoteEditor(item.text, self)
        accepted = editor.exec() == QDialog.DialogCode.Accepted
        text = editor.text()
        editor.deleteLater()
        if not accepted or generation != self.document.generation:
            return
        self.annotations.update_note_text(item.id, text)

    def copy_selection(self):
        if self.selection.valid():
            QApplication.clipboard().setText(self.selection.result.text())

    def show_find_bar(self) -> None:
        if self.document.pdf:
            self.find_bar.show_and_focus()

    def close_find_bar(self) -> None:
        self.find_bar.hide()
        self.search.clear()
        if self.document.pdf:
            self.page_view.setFocus(Qt.FocusReason.OtherFocusReason)

    def _navigate_to_search_result(self, result) -> None:
        if (result is None or not self.document.pdf
                or result.generation != self.document.generation):
            return
        self.navigate_to_page(result.page)
        point = self.page_view.pdf_to_viewport(result.page, result.bounding_rect.center())
        target = (self.page_view.verticalScrollBar().value() + point.y()
                  - self.page_view.viewport().height() / 2)
        self.page_view.verticalScrollBar().setValue(round(target))

    def select_current_page(self):
        if self.document.pdf:
            self.selection.select_all(self.document.page)

    def update_state(self) -> None:
        active = self.document.pdf is not None
        self.select_all_action.setEnabled(active)
        self.ink_action.setEnabled(active)
        self.note_action.setEnabled(active)
        self.rectangle_action.setEnabled(active)
        self.ellipse_action.setEnabled(active)
        if not active:
            self._reset_document_state()
        elif self._view_generation != self.document.generation:
            self._view_generation = self.document.generation
            self.links.attach(self.document.pdf)
            self.outline_panel.set_document(self.document.pdf, self.document.generation)
            self.thumbnail_model.set_page_count(self.document.count)
            self.page_view.set_pages(self.document.page_sizes)
            self._view_zoom = (self.document.mode, self.document.zoom)
            self._zoom_revision += 1
            self.controller = PageRenderController(self.document.pdf, self.document.generation, self)
            self.controller.rendered.connect(self._on_rendered)
        elif self._view_zoom != (self.document.mode, self.document.zoom):
            self._view_zoom = (self.document.mode, self.document.zoom)
            self._zoom_revision += 1
            self.full_cache.clear()
            self._full_jobs.clear()
            self.page_view.relayout(preserve_anchor=True)

        self.wheel_amount = 0
        self.wheel_kind = None
        self.previous.setEnabled(active and self.document.page > 0)
        self.next.setEnabled(active and self.document.page + 1 < self.document.count)
        self.page.setText(str(self.document.page + 1) if active else "")
        self.total.setText(f"/ {self.document.count}")
        label = self.document.mode if self.document.mode != "Manual" else f"{round(self.document.zoom * 100)}%"
        self.zoom.blockSignals(True)
        while self.zoom.count() > 3:
            self.zoom.removeItem(3)
        if label not in ("Fit Page", "Fit Width", "100%"):
            self.zoom.addItem(label)
        self.zoom.setCurrentText(label)
        self.zoom.blockSignals(False)
        if active:
            self._sync_thumbnail(self.document.page)
            self.schedule_render()

    def _on_layout_changed(self, _old_scale: float, _new_scale: float) -> None:
        self._zoom_revision += 1
        self.full_cache.clear()
        self._full_jobs.clear()
        self.schedule_render()

    def _on_current_page(self, page: int) -> None:
        if self.document.pdf and page != self.document.page:
            self.document.set_page(page)
        self._sync_thumbnail(page)

    def _sync_thumbnail(self, page: int) -> None:
        if 0 <= page < self.thumbnail_model.page_count:
            self.thumbnail_list.setCurrentIndex(self.thumbnail_model.index(page, 0))

    def navigate_to_page(self, page: int) -> None:
        if not self.document.pdf or not 0 <= page < self.document.count:
            return
        self.page_view.scroll_to_page(page)
        self.document.set_page(page)
        self._sync_thumbnail(page)

    def navigate_to_destination(self, destination: OutlineDestination) -> bool:
        """Navigate through the shared reader path to a validated PDF destination."""
        if not isinstance(destination, OutlineDestination):
            return False
        page = destination.page
        if (not self.document.pdf or not isinstance(page, int) or isinstance(page, bool)
                or not 0 <= page < self.document.count
                or destination.generation != self.document.generation):
            return False

        zoom_value = None
        zoom = destination.zoom
        if isinstance(zoom, (int, float)) and not isinstance(zoom, bool):
            try:
                candidate = float(zoom)
            except (OverflowError, ValueError):
                candidate = math.nan
            if math.isfinite(candidate) and candidate > 0:
                zoom_value = candidate
        if zoom_value is not None:
            self.document.set_zoom("Manual", zoom_value)

        self.navigate_to_page(page)
        location = destination.location
        if (not isinstance(location, tuple) or len(location) != 2
                or page >= len(self.page_view.page_rects)):
            return True

        try:
            x, y = float(location[0]), float(location[1])
        except (TypeError, ValueError, OverflowError):
            return True
        page_width, page_height = self.document.page_sizes[page]
        if (not math.isfinite(x) or not math.isfinite(y)
                or x < 0 or y < 0 or x > page_width or y > page_height):
            return True

        rect = self.page_view.page_rects[page]
        content_x = rect.left() + x * rect.width() / page_width
        content_y = rect.top() + y * rect.height() / page_height
        viewport = self.page_view.viewport()
        vertical = self.page_view.verticalScrollBar()
        vertical.setValue(round(content_y - min(64, viewport.height() * 0.15)))

        horizontal = self.page_view.horizontalScrollBar()
        viewport_x = content_x - horizontal.value()
        margin = min(48, viewport.width() * 0.1)
        if viewport_x < margin or viewport_x > viewport.width() - margin:
            horizontal.setValue(round(content_x - margin))
        return True

    def enter_page(self) -> None:
        text = self.page.text()
        if text.isdigit() and 1 <= int(text) <= self.document.count:
            self.navigate_to_page(int(text) - 1)
        self.page.setText(str(self.document.page + 1) if self.document.pdf else "")

    def select_zoom(self, index: int) -> None:
        text = self.zoom.itemText(index)
        if text == "100%":
            self.document.set_zoom("Manual", 1.0)
        elif text in ("Fit Page", "Fit Width"):
            self.document.set_zoom(text)

    def step_zoom(self, direction: int) -> None:
        current = self.effective_zoom()
        steps = (0.25, 0.33, 0.5, 0.67, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0, 4.0, 5.0)
        values = [value for value in steps if value > current + 0.001] if direction > 0 else [
            value for value in steps if value < current - 0.001]
        if values:
            self.document.set_zoom("Manual", values[0] if direction > 0 else values[-1])

    def effective_zoom(self) -> float:
        return self.page_view.zoom_scale if self.document.pdf else 1.0

    def set_thumbnail_visible(self, visible: bool) -> None:
        """Compatibility entry point for toggling the shared navigation sidebar."""
        self.set_sidebar_visible(visible)

    @property
    def sidebar_visible(self) -> bool:
        return self._sidebar_visible

    @property
    def sidebar_mode(self) -> str:
        return self._sidebar_mode

    def set_sidebar_visible(self, visible: bool) -> None:
        self._sidebar_visible = bool(visible)
        self.sidebar.setVisible(visible)
        self.schedule_render()
        self.sidebarStateChanged.emit(self._sidebar_visible, self._sidebar_mode)

    def set_sidebar_mode(self, mode: str) -> None:
        if mode not in ("thumbnails", "outline"):
            return
        self.set_sidebar_visible(True)
        self.sidebar_tabs.setCurrentIndex(0 if mode == "thumbnails" else 1)

    def _on_sidebar_tab_changed(self, index: int) -> None:
        self._sidebar_mode = "outline" if index == 1 else "thumbnails"
        self.schedule_render()
        self.sidebarStateChanged.emit(self._sidebar_visible, self._sidebar_mode)

    def schedule_render(self, _value=None) -> None:
        if self.document.pdf and self.controller:
            self._render_timer.start()

    def _thumbnail_job(self, page: int) -> RenderJob:
        width, height = self.document.page_sizes[page]
        scale = min(132 / width, 150 / height)
        logical = QSize(max(1, round(width * scale)), max(1, round(height * scale)))
        return make_render_job(page, logical, self.devicePixelRatioF(), "thumbnail")

    def _request_visible_pages(self) -> None:
        if not self.document.pdf or not self.controller:
            return
        jobs = []
        self._full_jobs.clear()
        visible = set(self.page_view.visible_pages(prefetch=0))
        pages = self.page_view.visible_pages(prefetch=1)
        current = current_page_for_viewport(
            self.page_view.page_tops, self.page_view.page_heights,
            self.page_view.verticalScrollBar().value(), self.page_view.viewport().height())
        pages.sort(key=lambda page: (page not in visible, abs(page - current)))
        for page in pages:
            rect = self.page_view.page_rects[page]
            logical = QSize(max(1, round(rect.width())), max(1, round(rect.height())))
            job = make_render_job(page, logical, self.devicePixelRatioF(),
                                  "page", self._zoom_revision)
            self._full_jobs[page] = job
            key = self._cache_key(job, self.document.generation)
            if not self.full_cache.contains(key):
                jobs.append(job)
        if self._sidebar_visible and self._sidebar_mode == "thumbnails":
            for page in self._visible_thumbnail_pages():
                job = self._thumbnail_job(page)
                if not self.thumbnail_cache.contains(self._cache_key(job, self.document.generation)):
                    jobs.append(job)
        self.controller.set_jobs(jobs)
        self.page_view.viewport().update()

    def _visible_thumbnail_pages(self) -> list[int]:
        count = self.thumbnail_model.page_count
        if (not count or not self._sidebar_visible
                or self._sidebar_mode != "thumbnails"):
            return []
        first_index = self.thumbnail_list.indexAt(self.thumbnail_list.viewport().rect().topLeft())
        first = first_index.row() if first_index.isValid() else 0
        rows = self.thumbnail_list.viewport().height() // ThumbnailDelegate.item_height + 3
        first = max(0, first - 2)
        return list(range(first, min(count, first + rows + 2)))

    @staticmethod
    def _cache_key(job: RenderJob, generation: int) -> tuple:
        return (generation, *job.identity)

    def page_image(self, page: int) -> QImage | None:
        job = self._full_jobs.get(page)
        if job is None:
            return None
        return self.full_cache.get(self._cache_key(job, self.document.generation))

    def thumbnail_image(self, page: int) -> QImage | None:
        if not 0 <= page < len(self.document.page_sizes):
            return None
        job = self._thumbnail_job(page)
        return self.thumbnail_cache.get(self._cache_key(job, self.document.generation))

    def _on_rendered(self, job: RenderJob, image: QImage, generation: int) -> None:
        if generation != self.document.generation or not self.document.pdf:
            return
        key = self._cache_key(job, generation)
        if job.purpose == "page":
            if job.revision != self._zoom_revision or job.page not in self._full_jobs:
                return
            if job.identity != self._full_jobs[job.page].identity:
                return
            self.full_cache.put(key, image)
            self.page_view.viewport().update()
        elif job.purpose == "thumbnail":
            self.thumbnail_cache.put(key, image)
            self.thumbnail_list.viewport().update()

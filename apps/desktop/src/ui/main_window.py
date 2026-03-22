"""Main application window."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QByteArray, QObject, QPointF, QSize, QThread, QTimer, Qt, QRectF, Signal, QPropertyAnimation, QEasingCurve, QVariantAnimation
from PySide6.QtGui import QAction, QColor, QCursor, QIcon, QKeySequence, QPainter, QPen, QPixmap, QPolygonF, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileIconProvider,
    QFormLayout,
    QFileDialog,
    QFrame,
    QGraphicsOpacityEffect,
    QGraphicsDropShadowEffect,
    QGraphicsScene,
    QGraphicsView,
    QGridLayout,
    QHeaderView,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QPlainTextEdit,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStatusBar,
    QStyle,
    QStyledItemDelegate,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from application import (
    ArtifactItem,
    DeviceService,
    ExecutionListItem,
    ExecutionLogItem,
    ExecutionProgressEvent,
    ExecutionService,
    ExecutionStepRunItem,
    SettingsService,
    WorkflowPayload,
    WorkflowService,
    WorkflowStepPayload,
)
from application.config import AppConfig
from storage.db import DatabaseRuntime
from storage.models import Device, Workflow, WorkflowStep


logger = logging.getLogger(__name__)


class ChipDelegate(QStyledItemDelegate):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

    def paint(self, painter: QPainter, option, index) -> None:  # type: ignore[override]
        painter.save()
        text = index.data(Qt.DisplayRole) or ""
        bg = index.data(Qt.UserRole)
        fg = index.data(Qt.UserRole + 1)
        if not text:
            super().paint(painter, option, index)
            painter.restore()
            return

        if option.state & QStyle.State_Selected:  # type: ignore[name-defined]
            painter.fillRect(option.rect, option.palette.highlight())
        else:
            painter.fillRect(option.rect, option.palette.base())

        chip_rect = QRectF(option.rect.adjusted(8, 6, -8, -6))
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(QPen(QColor(bg or "#dcefee")))
        painter.setBrush(QColor(bg or "#dcefee"))
        painter.drawRoundedRect(chip_rect, 11, 11)
        painter.setPen(QColor(fg or "#214f57"))
        painter.drawText(option.rect, Qt.AlignCenter, str(text))
        painter.restore()


class StepGraphView(QGraphicsView):
    nodeClicked = Signal(int)
    connectionRequested = Signal(int, int)
    graphContextRequested = Signal(object, object, object)
    deleteRequested = Signal(object)
    nodeMoved = Signal(int, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._node_regions: dict[int, QRectF] = {}
        self._node_tooltips: dict[int, str] = {}
        self._edge_regions: list[dict[str, object]] = []
        self._press_step_id: int | None = None
        self._panning = False
        self._pan_anchor = None
        self._hovered_edge_index: int | None = None
        self._selected_edge_index: int | None = None
        self._selected_edge_pulse: float = 0.0
        self._edge_pulse_animation: QVariantAnimation | None = None
        self._focus_animation_x: QPropertyAnimation | None = None
        self._focus_animation_y: QPropertyAnimation | None = None
        self._fade_animation: QVariantAnimation | None = None
        self._layout_mode = False
        self._dragging_node_id: int | None = None
        self._drag_start_scene_pos: QPointF | None = None
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorUnderMouse)
        self.setDragMode(QGraphicsView.NoDrag)
        self.setInteractive(True)
        self.setMouseTracking(True)
        self._opacity_effect = QGraphicsOpacityEffect(self)
        self._opacity_effect.setOpacity(1.0)
        self.setGraphicsEffect(self._opacity_effect)

    def set_node_regions(self, node_regions: dict[int, QRectF]) -> None:
        self._node_regions = dict(node_regions)

    def set_node_tooltips(self, node_tooltips: dict[int, str]) -> None:
        self._node_tooltips = dict(node_tooltips)

    def set_edge_regions(self, edge_regions: list[dict[str, object]]) -> None:
        self._edge_regions = list(edge_regions)
        self._hovered_edge_index = None
        self._selected_edge_index = None
        self._refresh_edge_styles()

    def set_layout_mode(self, enabled: bool) -> None:
        self._layout_mode = bool(enabled)

    def _step_id_at_position(self, position) -> int | None:
        scene_pos = self.mapToScene(position)
        for step_id, rect in self._node_regions.items():
            if rect.contains(scene_pos):
                return step_id
        return None

    def _edge_index_at_position(self, position) -> int | None:
        scene_pos = self.mapToScene(position)
        for index, edge_entry in enumerate(self._edge_regions):
            rect = edge_entry.get("rect")
            if isinstance(rect, QRectF) and rect.contains(scene_pos):
                return index
        return None

    def _edge_at_position(self, position) -> dict[str, object] | None:
        edge_index = self._edge_index_at_position(position)
        if edge_index is None:
            return None
        return dict(self._edge_regions[edge_index].get("meta", {}))

    def selected_edge_meta(self) -> dict[str, object] | None:
        if self._selected_edge_index is None:
            return None
        if not (0 <= self._selected_edge_index < len(self._edge_regions)):
            return None
        return dict(self._edge_regions[self._selected_edge_index].get("meta", {}))

    def _refresh_edge_styles(self) -> None:
        for index, edge_entry in enumerate(self._edge_regions):
            base_pen = edge_entry.get("base_pen")
            hover_pen = edge_entry.get("hover_pen")
            selected_pen = edge_entry.get("selected_pen")
            base_brush = edge_entry.get("base_brush")
            hover_brush = edge_entry.get("hover_brush")
            selected_brush = edge_entry.get("selected_brush")
            base_text_color = edge_entry.get("base_text_color")
            hover_text_color = edge_entry.get("hover_text_color")
            selected_text_color = edge_entry.get("selected_text_color")
            is_selected = index == self._selected_edge_index
            is_hovered = index == self._hovered_edge_index
            if is_selected:
                current_pen = selected_pen if selected_pen is not None else hover_pen if hover_pen is not None else base_pen
                current_brush = selected_brush if selected_brush is not None else hover_brush if hover_brush is not None else base_brush
                current_text_color = selected_text_color if selected_text_color is not None else hover_text_color if hover_text_color is not None else base_text_color
                if current_pen is not None:
                    pulsed_pen = QPen(current_pen)
                    pulsed_pen.setWidthF(max(2.2, current_pen.widthF() + (self._selected_edge_pulse * 1.4)))
                    current_pen = pulsed_pen
            elif is_hovered:
                current_pen = hover_pen if hover_pen is not None else base_pen
                current_brush = hover_brush if hover_brush is not None else base_brush
                current_text_color = hover_text_color if hover_text_color is not None else base_text_color
            else:
                current_pen = base_pen
                current_brush = base_brush
                current_text_color = base_text_color
            for line_item in edge_entry.get("line_items", []):
                line_item.setPen(current_pen)
            arrow_item = edge_entry.get("arrow_item")
            if arrow_item is not None:
                arrow_item.setPen(current_pen)
                arrow_item.setBrush(current_brush)
            label_item = edge_entry.get("label_item")
            if label_item is not None and current_text_color is not None:
                label_item.setDefaultTextColor(current_text_color)

    def _pulse_selected_edge(self) -> None:
        if self._selected_edge_index is None:
            return
        if self._edge_pulse_animation is not None:
            self._edge_pulse_animation.stop()
        animation = QVariantAnimation(self)
        animation.setStartValue(0.0)
        animation.setKeyValueAt(0.45, 1.0)
        animation.setEndValue(0.0)
        animation.setDuration(220)
        animation.setEasingCurve(QEasingCurve.OutCubic)

        def _on_value_changed(value) -> None:
            try:
                self._selected_edge_pulse = float(value)
            except (TypeError, ValueError):
                self._selected_edge_pulse = 0.0
            self._refresh_edge_styles()

        def _on_finished() -> None:
            self._selected_edge_pulse = 0.0
            self._refresh_edge_styles()

        animation.valueChanged.connect(_on_value_changed)
        animation.finished.connect(_on_finished)
        self._edge_pulse_animation = animation
        animation.start()

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        if event.button() == Qt.MiddleButton:
            self._panning = True
            self._pan_anchor = event.position().toPoint()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return
        if event.button() == Qt.LeftButton and self._layout_mode:
            step_id = self._step_id_at_position(event.position().toPoint())
            if step_id is not None:
                self._dragging_node_id = step_id
                self._drag_start_scene_pos = self.mapToScene(event.position().toPoint())
                event.accept()
                return
        if event.button() == Qt.LeftButton:
            self._selected_edge_index = self._edge_index_at_position(event.position().toPoint())
            self._refresh_edge_styles()
            if self._selected_edge_index is not None:
                self._pulse_selected_edge()
        self._press_step_id = self._step_id_at_position(event.position().toPoint())
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # type: ignore[override]
        if self._panning and self._pan_anchor is not None:
            current = event.position().toPoint()
            delta = current - self._pan_anchor
            self._pan_anchor = current
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - delta.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - delta.y())
            event.accept()
            return
        if self._layout_mode and self._dragging_node_id is not None:
            self.viewport().setCursor(Qt.SizeAllCursor)
            event.accept()
            return
        edge_index = self._edge_index_at_position(event.position().toPoint())
        if edge_index != self._hovered_edge_index:
            self._hovered_edge_index = edge_index
            self._refresh_edge_styles()
        if edge_index is not None:
            edge_meta = self._edge_regions[edge_index].get("meta", {})
            explicit = bool(edge_meta.get("explicit"))
            self.viewport().setCursor(Qt.PointingHandCursor if explicit else Qt.ArrowCursor)
            source_key = str(edge_meta.get("source_step_key") or "?")
            target_key = str(edge_meta.get("target_step_key") or "?")
            mode = str(edge_meta.get("mode") or "Flow")
            suffix = " • deletable" if explicit else " • default flow"
            self.setToolTip(f"{mode}: {source_key} -> {target_key}{suffix}")
        else:
            step_id = self._step_id_at_position(event.position().toPoint())
            if step_id is not None:
                self.setToolTip(self._node_tooltips.get(step_id, ""))
            else:
                self.setToolTip("")
            self.viewport().setCursor(Qt.ArrowCursor)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # type: ignore[override]
        if self._panning and event.button() == Qt.MiddleButton:
            self._panning = False
            self._pan_anchor = None
            self.setCursor(Qt.ArrowCursor)
            event.accept()
            return
        if self._layout_mode and event.button() == Qt.LeftButton and self._dragging_node_id is not None:
            release_scene_pos = self.mapToScene(event.position().toPoint())
            start_scene_pos = self._drag_start_scene_pos or release_scene_pos
            moved = abs(release_scene_pos.x() - start_scene_pos.x()) > 4 or abs(release_scene_pos.y() - start_scene_pos.y()) > 4
            dragged_step_id = self._dragging_node_id
            self._dragging_node_id = None
            self._drag_start_scene_pos = None
            self.viewport().setCursor(Qt.ArrowCursor)
            if moved:
                self.nodeMoved.emit(dragged_step_id, release_scene_pos)
            else:
                self.nodeClicked.emit(dragged_step_id)
            event.accept()
            return
        release_step_id = self._step_id_at_position(event.position().toPoint())
        if self._press_step_id is not None and release_step_id is not None:
            if self._press_step_id == release_step_id:
                self.nodeClicked.emit(self._press_step_id)
            else:
                self.connectionRequested.emit(self._press_step_id, release_step_id)
        self._press_step_id = None
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event) -> None:  # type: ignore[override]
        if event.modifiers() & Qt.ControlModifier:
            factor = 1.15 if event.angleDelta().y() > 0 else 1 / 1.15
            self.scale(factor, factor)
            event.accept()
            return
        super().wheelEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # type: ignore[override]
        self.fit_graph()
        event.accept()

    def contextMenuEvent(self, event) -> None:  # type: ignore[override]
        step_id = self._step_id_at_position(event.pos())
        edge_meta = self._edge_at_position(event.pos())
        self.graphContextRequested.emit(step_id, edge_meta, event.globalPos())
        event.accept()

    def leaveEvent(self, event) -> None:  # type: ignore[override]
        self._hovered_edge_index = None
        self.viewport().setCursor(Qt.ArrowCursor)
        self.setToolTip("")
        self._refresh_edge_styles()
        super().leaveEvent(event)

    def keyPressEvent(self, event) -> None:  # type: ignore[override]
        if event.key() == Qt.Key_Delete:
            selected_edge = self.selected_edge_meta()
            if selected_edge is not None:
                self.deleteRequested.emit(selected_edge)
                event.accept()
                return
        super().keyPressEvent(event)

    def fit_graph(self) -> None:
        scene = self.scene()
        if scene is None:
            return
        bounds = scene.itemsBoundingRect()
        if bounds.isNull():
            return
        padded = bounds.adjusted(-24, -18, 24, 18)
        self.resetTransform()
        self.setSceneRect(padded)
        self.fitInView(padded, Qt.KeepAspectRatio)

    def focus_step(self, step_id: int | None, *, animate: bool = True) -> None:
        if step_id is None:
            return
        rect = self._node_regions.get(step_id)
        if rect is None:
            return
        if not animate:
            self.centerOn(rect.center())
            return
        current_h = self.horizontalScrollBar().value()
        current_v = self.verticalScrollBar().value()
        self.centerOn(rect.center())
        target_h = self.horizontalScrollBar().value()
        target_v = self.verticalScrollBar().value()
        self.horizontalScrollBar().setValue(current_h)
        self.verticalScrollBar().setValue(current_v)

        self._focus_animation_x = QPropertyAnimation(self.horizontalScrollBar(), b"value", self)
        self._focus_animation_x.setDuration(180)
        self._focus_animation_x.setStartValue(current_h)
        self._focus_animation_x.setEndValue(target_h)
        self._focus_animation_x.setEasingCurve(QEasingCurve.OutCubic)
        self._focus_animation_x.start()

        self._focus_animation_y = QPropertyAnimation(self.verticalScrollBar(), b"value", self)
        self._focus_animation_y.setDuration(180)
        self._focus_animation_y.setStartValue(current_v)
        self._focus_animation_y.setEndValue(target_v)
        self._focus_animation_y.setEasingCurve(QEasingCurve.OutCubic)
        self._focus_animation_y.start()

    def animate_refresh(self) -> None:
        if self._fade_animation is not None:
            self._fade_animation.stop()
        animation = QVariantAnimation(self)
        animation.setDuration(140)
        animation.setStartValue(0.72)
        animation.setEndValue(1.0)
        animation.setEasingCurve(QEasingCurve.OutCubic)

        def _on_value_changed(value) -> None:
            try:
                opacity = float(value)
            except (TypeError, ValueError):
                opacity = 1.0
            self._opacity_effect.setOpacity(opacity)

        animation.valueChanged.connect(_on_value_changed)
        self._fade_animation = animation
        animation.start()


class BranchWizardDialog(QDialog):
    def __init__(
        self,
        parent: QWidget | None,
        *,
        source_step: WorkflowStep,
        available_steps: list[WorkflowStep],
        existing_branch: WorkflowStep | None = None,
    ) -> None:
        super().__init__(parent)
        self.source_step = source_step
        self.available_steps = list(available_steps)
        self.existing_branch = existing_branch
        self.setWindowTitle("Branch Wizard")
        self.setModal(True)
        self.resize(520, 280)

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Create or update a branch step without editing raw params JSON. Choose the condition and where each path should go.",
            self,
        )
        intro.setWordWrap(True)
        intro.setObjectName("mutedBodyLabel")
        layout.addWidget(intro)

        form = QFormLayout()
        self.branch_key_input = QLineEdit(self)
        self.branch_key_input.setText(existing_branch.step_key if existing_branch is not None else f"branch_after_{source_step.step_key}")
        form.addRow("Branch Step Key", self.branch_key_input)

        self.condition_step_key_combo = QComboBox(self)
        self.condition_step_key_combo.addItems([step.step_key for step in self.available_steps])
        form.addRow("Condition Step", self.condition_step_key_combo)

        self.condition_status_combo = QComboBox(self)
        self.condition_status_combo.addItems(["succeeded", "failed", "skipped", "cancelled"])
        form.addRow("Condition Status", self.condition_status_combo)

        targets = [""] + [step.step_key for step in self.available_steps]
        self.true_target_combo = QComboBox(self)
        self.true_target_combo.addItems(targets)
        form.addRow("True Target", self.true_target_combo)

        self.false_target_combo = QComboBox(self)
        self.false_target_combo.addItems(targets)
        form.addRow("False Target", self.false_target_combo)
        layout.addLayout(form)

        if existing_branch is not None:
            params = {}
            try:
                params = json.loads(existing_branch.params_json or "{}")
            except Exception:
                params = {}
            condition = params.get("condition") if isinstance(params, dict) else {}
            if isinstance(condition, dict):
                condition_step_key = str(condition.get("step_key") or source_step.step_key)
                condition_status = str(condition.get("status") or "succeeded")
                true_target = str(params.get("next_if_true") or "")
                false_target = str(params.get("next_if_false") or "")
                if condition_step_key:
                    self.condition_step_key_combo.setCurrentText(condition_step_key)
                if condition_status:
                    self.condition_status_combo.setCurrentText(condition_status)
                self.true_target_combo.setCurrentText(true_target)
                self.false_target_combo.setCurrentText(false_target)
        else:
            self.condition_step_key_combo.setCurrentText(source_step.step_key)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def payload(self) -> tuple[str, str]:
        branch_key = self.branch_key_input.text().strip()
        if not branch_key:
            raise ValueError("Branch step key is required.")
        params = {
            "condition": {
                "step_key": self.condition_step_key_combo.currentText().strip(),
                "status": self.condition_status_combo.currentText().strip() or "succeeded",
            },
            "next_if_true": self.true_target_combo.currentText().strip(),
            "next_if_false": self.false_target_combo.currentText().strip(),
        }
        return branch_key, json.dumps(params, indent=2, ensure_ascii=False)


STEP_PRESETS: dict[str, dict[str, object]] = {
    "Custom": {
        "step_type": "",
        "step_key_prefix": "step",
        "params": {},
        "timeout_seconds": 0,
        "retry_limit": 0,
        "on_error": "",
        "capture_on_failure": True,
        "description": "Blank preset for custom step definitions.",
    },
    "Conditional Branch": {
        "step_type": "branch",
        "step_key_prefix": "branch",
        "params": {
            "condition": {"step_key": "check_step", "status": "succeeded"},
            "next_if_true": "success_step",
            "next_if_false": "fallback_step",
        },
        "timeout_seconds": 5,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": False,
        "description": "Evaluate a condition and jump to true or false target steps.",
    },
    "Goto Step": {
        "step_type": "goto",
        "step_key_prefix": "goto",
        "params": {"target_step": "next_step_key"},
        "timeout_seconds": 3,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": False,
        "description": "Jump directly to another step by key or numeric position.",
    },
    "Sleep": {
        "step_type": "sleep",
        "step_key_prefix": "sleep",
        "params": {"seconds": 1},
        "timeout_seconds": 5,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": False,
        "description": "Pause execution for a number of seconds.",
    },
    "Launch App": {
        "step_type": "launch_app",
        "step_key_prefix": "launch_app",
        "params": {"package": "com.android.settings"},
        "timeout_seconds": 15,
        "retry_limit": 1,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Launch an Android app by package and optional activity.",
    },
    "Launch If Not Running": {
        "step_type": "launch_if_not_running",
        "step_key_prefix": "launch_if_not_running",
        "params": {"package": "com.android.settings"},
        "timeout_seconds": 12,
        "retry_limit": 1,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Launch an app only if it is not already the current focused app.",
    },
    "Take Screenshot": {
        "step_type": "take_screenshot",
        "step_key_prefix": "take_screenshot",
        "params": {"filename": "screen.png"},
        "timeout_seconds": 10,
        "retry_limit": 0,
        "on_error": "continue",
        "capture_on_failure": False,
        "description": "Capture a screenshot artifact with ADB.",
    },
    "Tap Coordinates": {
        "step_type": "tap",
        "step_key_prefix": "tap",
        "params": {"x": 540, "y": 1200},
        "timeout_seconds": 10,
        "retry_limit": 1,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Tap a screen position using x/y coordinates.",
    },
    "Tap Selector": {
        "step_type": "tap",
        "step_key_prefix": "tap_selector",
        "params": {"resource_id": "com.android.settings:id/search_action_bar"},
        "timeout_seconds": 10,
        "retry_limit": 1,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Tap a UI element using a selector.",
    },
    "Double Tap": {
        "step_type": "double_tap",
        "step_key_prefix": "double_tap",
        "params": {"x": 540, "y": 1200, "interval_ms": 120},
        "timeout_seconds": 10,
        "retry_limit": 1,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Double-tap a coordinate or selector with a short interval.",
    },
    "Long Press": {
        "step_type": "long_press",
        "step_key_prefix": "long_press",
        "params": {"x": 540, "y": 1200, "duration_ms": 700},
        "timeout_seconds": 10,
        "retry_limit": 1,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Long-press a coordinate using an ADB swipe hold.",
    },
    "Input Text": {
        "step_type": "input_text",
        "step_key_prefix": "input_text",
        "params": {"text": "hello world"},
        "timeout_seconds": 10,
        "retry_limit": 1,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Type text using ADB input.",
    },
    "Input Text Selector": {
        "step_type": "input_text",
        "step_key_prefix": "input_text_selector",
        "params": {"resource_id": "android:id/search_src_text", "text": "wifi"},
        "timeout_seconds": 10,
        "retry_limit": 1,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Focus a field by selector and set its text.",
    },
    "Swipe": {
        "step_type": "swipe",
        "step_key_prefix": "swipe",
        "params": {"start_x": 500, "start_y": 1600, "end_x": 500, "end_y": 700, "duration_ms": 300},
        "timeout_seconds": 10,
        "retry_limit": 1,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Swipe between two coordinates.",
    },
    "Pull To Refresh": {
        "step_type": "pull_to_refresh",
        "step_key_prefix": "pull_to_refresh",
        "params": {"x": 540, "start_y": 900, "end_y": 1500, "duration_ms": 350},
        "timeout_seconds": 10,
        "retry_limit": 1,
        "on_error": "continue",
        "capture_on_failure": True,
        "description": "Swipe downward to trigger pull-to-refresh in a list or feed.",
    },
    "Scroll To Top": {
        "step_type": "scroll_to_top",
        "step_key_prefix": "scroll_to_top",
        "params": {"x": 540, "start_y": 900, "end_y": 1500, "duration_ms": 320},
        "timeout_seconds": 8,
        "retry_limit": 0,
        "on_error": "continue",
        "capture_on_failure": False,
        "description": "Scroll upward toward the top of a list or feed.",
    },
    "Scroll To Bottom": {
        "step_type": "scroll_to_bottom",
        "step_key_prefix": "scroll_to_bottom",
        "params": {"x": 540, "start_y": 1500, "end_y": 700, "duration_ms": 320},
        "timeout_seconds": 8,
        "retry_limit": 0,
        "on_error": "continue",
        "capture_on_failure": False,
        "description": "Scroll downward toward the bottom of a list or feed.",
    },
    "Scroll Until Text": {
        "step_type": "scroll_until_text",
        "step_key_prefix": "scroll_until_text",
        "params": {"text": "Settings", "start_y": 1500, "end_y": 700, "duration_ms": 350, "max_scrolls": 8},
        "timeout_seconds": 12,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Scroll a view until the target text appears in the UI hierarchy.",
    },
    "Keyevent": {
        "step_type": "keyevent",
        "step_key_prefix": "keyevent",
        "params": {"keycode": "HOME"},
        "timeout_seconds": 5,
        "retry_limit": 0,
        "on_error": "continue",
        "capture_on_failure": False,
        "description": "Send an Android keyevent.",
    },
    "Close Keyboard": {
        "step_type": "close_keyboard",
        "step_key_prefix": "close_keyboard",
        "params": {},
        "timeout_seconds": 4,
        "retry_limit": 0,
        "on_error": "continue",
        "capture_on_failure": False,
        "description": "Dismiss the soft keyboard with Android BACK.",
    },
    "Toggle Wi-Fi": {
        "step_type": "toggle_wifi",
        "step_key_prefix": "toggle_wifi",
        "params": {"enabled": True},
        "timeout_seconds": 8,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": False,
        "description": "Enable or disable Wi-Fi and wait for the state change.",
    },
    "Toggle Mobile Data": {
        "step_type": "toggle_mobile_data",
        "step_key_prefix": "toggle_mobile_data",
        "params": {"enabled": True},
        "timeout_seconds": 8,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": False,
        "description": "Enable or disable mobile data and verify the device state if possible.",
    },
    "Airplane Mode": {
        "step_type": "airplane_mode",
        "step_key_prefix": "airplane_mode",
        "params": {"enabled": True},
        "timeout_seconds": 8,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": False,
        "description": "Toggle airplane mode and verify the device setting changes.",
    },
    "Set Orientation": {
        "step_type": "set_orientation",
        "step_key_prefix": "set_orientation",
        "params": {"orientation": "portrait"},
        "timeout_seconds": 5,
        "retry_limit": 0,
        "on_error": "continue",
        "capture_on_failure": False,
        "description": "Force device orientation or return control to auto-rotate.",
    },
    "Home": {
        "step_type": "home",
        "step_key_prefix": "home",
        "params": {},
        "timeout_seconds": 5,
        "retry_limit": 0,
        "on_error": "continue",
        "capture_on_failure": False,
        "description": "Navigate to the Android home screen.",
    },
    "Ensure On Home": {
        "step_type": "ensure_on_home",
        "step_key_prefix": "ensure_on_home",
        "params": {"timeout_seconds": 6},
        "timeout_seconds": 6,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Send HOME and wait until the launcher becomes active.",
    },
    "Open Recents": {
        "step_type": "open_recents",
        "step_key_prefix": "open_recents",
        "params": {},
        "timeout_seconds": 5,
        "retry_limit": 0,
        "on_error": "continue",
        "capture_on_failure": False,
        "description": "Open the Android recents/app switcher screen.",
    },
    "Back": {
        "step_type": "back",
        "step_key_prefix": "back",
        "params": {},
        "timeout_seconds": 5,
        "retry_limit": 0,
        "on_error": "continue",
        "capture_on_failure": False,
        "description": "Navigate back with Android BACK.",
    },
    "Open Notification": {
        "step_type": "open_notification",
        "step_key_prefix": "open_notification",
        "params": {},
        "timeout_seconds": 5,
        "retry_limit": 1,
        "on_error": "continue",
        "capture_on_failure": False,
        "description": "Expand the notification shade.",
    },
    "Open Quick Settings": {
        "step_type": "open_quick_settings",
        "step_key_prefix": "open_quick_settings",
        "params": {},
        "timeout_seconds": 5,
        "retry_limit": 1,
        "on_error": "continue",
        "capture_on_failure": False,
        "description": "Open Android quick settings via the status bar command.",
    },
    "Wake Device": {
        "step_type": "wake_device",
        "step_key_prefix": "wake_device",
        "params": {"timeout_seconds": 6},
        "timeout_seconds": 6,
        "retry_limit": 0,
        "on_error": "continue",
        "capture_on_failure": False,
        "description": "Wake the device screen if it is currently off.",
    },
    "Unlock Screen": {
        "step_type": "unlock_screen",
        "step_key_prefix": "unlock_screen",
        "params": {"start_x": 540, "start_y": 1600, "end_x": 540, "end_y": 500, "duration_ms": 250},
        "timeout_seconds": 8,
        "retry_limit": 1,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Wake the screen and swipe to unlock, optionally entering a PIN.",
    },
    "Stop App": {
        "step_type": "stop_app",
        "step_key_prefix": "stop_app",
        "params": {"package": "com.android.settings"},
        "timeout_seconds": 8,
        "retry_limit": 1,
        "on_error": "continue",
        "capture_on_failure": False,
        "description": "Force-stop an Android app package.",
    },
    "Close App": {
        "step_type": "close_app",
        "step_key_prefix": "close_app",
        "params": {"package": "com.android.settings"},
        "timeout_seconds": 8,
        "retry_limit": 1,
        "on_error": "continue",
        "capture_on_failure": False,
        "description": "Close an app by force-stopping its package.",
    },
    "Reopen App": {
        "step_type": "reopen_app",
        "step_key_prefix": "reopen_app",
        "params": {"package": "com.android.settings", "settle_seconds": 0.6},
        "timeout_seconds": 12,
        "retry_limit": 1,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Force-stop an app, wait briefly, then launch it again.",
    },
    "Clear App Data": {
        "step_type": "clear_app_data",
        "step_key_prefix": "clear_app_data",
        "params": {"package": "com.android.settings"},
        "timeout_seconds": 12,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Clear app data with pm clear before a fresh run.",
    },
    "Wait For Device": {
        "step_type": "wait_for_device",
        "step_key_prefix": "wait_for_device",
        "params": {"timeout_seconds": 10},
        "timeout_seconds": 10,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": False,
        "description": "Wait until the selected device reports a ready ADB state.",
    },
    "Wait For Network": {
        "step_type": "wait_for_network",
        "step_key_prefix": "wait_for_network",
        "params": {"timeout_seconds": 15},
        "timeout_seconds": 15,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": False,
        "description": "Wait until the device reports a usable network connection.",
    },
    "Wait For Idle": {
        "step_type": "wait_for_idle",
        "step_key_prefix": "wait_for_idle",
        "params": {"timeout_seconds": 5, "settle_seconds": 0.5},
        "timeout_seconds": 5,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": False,
        "description": "Wait until the UI stops changing and the device looks idle.",
    },
    "Wait For Screen On": {
        "step_type": "wait_for_screen_on",
        "step_key_prefix": "wait_for_screen_on",
        "params": {"timeout_seconds": 6},
        "timeout_seconds": 6,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": False,
        "description": "Wait until the device screen reports an ON state.",
    },
    "Wait For Package": {
        "step_type": "wait_for_package",
        "step_key_prefix": "wait_for_package",
        "params": {"package": "com.android.settings", "match_mode": "running", "timeout_seconds": 8},
        "timeout_seconds": 8,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Wait until a package is running or focused on the device.",
    },
    "Wait For Selector": {
        "step_type": "wait_for_selector",
        "step_key_prefix": "wait_selector",
        "params": {"resource_id": "com.android.settings:id/search_action_bar", "timeout_seconds": 8},
        "timeout_seconds": 10,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Wait until a selector appears.",
    },
    "Wait For Text": {
        "step_type": "wait_for_text",
        "step_key_prefix": "wait_text",
        "params": {"text": "Wi-Fi", "timeout_seconds": 8},
        "timeout_seconds": 10,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Wait until text appears in the current UI hierarchy.",
    },
    "Wait For Activity": {
        "step_type": "wait_for_activity",
        "step_key_prefix": "wait_activity",
        "params": {"package": "com.android.settings", "timeout_seconds": 8},
        "timeout_seconds": 10,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Wait until the focused activity/package matches.",
    },
    "Wait For Gone": {
        "step_type": "wait_for_gone",
        "step_key_prefix": "wait_gone",
        "params": {"text": "Wi-Fi", "timeout_seconds": 5},
        "timeout_seconds": 10,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Wait until a selector or text disappears.",
    },
    "Wait For Element Gone": {
        "step_type": "wait_for_element_gone",
        "step_key_prefix": "wait_element_gone",
        "params": {"resource_id": "com.android.settings:id/search_action_bar", "timeout_seconds": 5},
        "timeout_seconds": 10,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Wait until a selector disappears from the screen.",
    },
    "Assert Text": {
        "step_type": "assert_text",
        "step_key_prefix": "assert_text",
        "params": {"text": "Wi-Fi"},
        "timeout_seconds": 5,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Assert that text exists on the current screen.",
    },
    "Assert Activity": {
        "step_type": "assert_activity",
        "step_key_prefix": "assert_activity",
        "params": {"package": "com.android.settings"},
        "timeout_seconds": 5,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Assert that the current focused activity/package matches.",
    },
    "Is App Running": {
        "step_type": "is_app_running",
        "step_key_prefix": "is_app_running",
        "params": {"package": "com.android.settings"},
        "timeout_seconds": 5,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Assert that an app process is currently running.",
    },
    "Assert Exists": {
        "step_type": "assert_exists",
        "step_key_prefix": "assert_exists",
        "params": {"resource_id": "com.android.settings:id/search_action_bar"},
        "timeout_seconds": 5,
        "retry_limit": 0,
        "on_error": "stop",
        "capture_on_failure": True,
        "description": "Assert that a selector or text exists now.",
    },
}

PRESET_GROUPS: dict[str, list[str]] = {
    "All": list(STEP_PRESETS.keys()),
    "General": ["Custom", "Sleep", "Take Screenshot", "Wait For Device"],
    "Flow": ["Conditional Branch", "Goto Step"],
    "Navigation": [
        "Home",
        "Ensure On Home",
        "Open Recents",
        "Back",
        "Open Notification",
        "Open Quick Settings",
        "Wake Device",
        "Unlock Screen",
        "Set Orientation",
    ],
    "Lifecycle": [
        "Launch App",
        "Launch If Not Running",
        "Stop App",
        "Close App",
        "Reopen App",
        "Clear App Data",
        "Toggle Wi-Fi",
        "Toggle Mobile Data",
        "Airplane Mode",
    ],
    "Touch": [
        "Tap Coordinates",
        "Tap Selector",
        "Double Tap",
        "Long Press",
    ],
    "Input": [
        "Input Text",
        "Input Text Selector",
        "Keyevent",
        "Close Keyboard",
    ],
    "Scroll": [
        "Swipe",
        "Pull To Refresh",
        "Scroll To Top",
        "Scroll To Bottom",
        "Scroll Until Text",
    ],
    "Wait": [
        "Wait For Network",
        "Wait For Idle",
        "Wait For Screen On",
        "Wait For Package",
        "Wait For Selector",
        "Wait For Text",
        "Wait For Activity",
        "Wait For Gone",
        "Wait For Element Gone",
    ],
    "Assert": [
        "Assert Text",
        "Assert Activity",
        "Is App Running",
        "Assert Exists",
    ],
}

PRESET_GROUP_ICONS: dict[str, str] = {
    "General": "◦",
    "Navigation": "➜",
    "Lifecycle": "⟳",
    "Touch": "◎",
    "Input": "⌨",
    "Scroll": "↕",
    "Wait": "◌",
    "Assert": "✓",
}


class StepEditorDialog(QDialog):
    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        title: str,
        default_step_key: str = "",
        step: WorkflowStep | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(640, 620)
        self.setMinimumSize(560, 560)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        form_layout = QFormLayout()
        form_layout.setSpacing(10)
        form_layout.setLabelAlignment(Qt.AlignLeft | Qt.AlignTop)
        form_layout.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form_layout.setRowWrapPolicy(QFormLayout.WrapLongRows)

        self.selected_preset_name = "Custom"
        self.step_preset_buttons: dict[str, QPushButton] = {}
        self.apply_step_preset_button = QPushButton("Apply Preset", self)
        self.apply_step_preset_button.clicked.connect(self._apply_selected_step_preset)
        preset_layout = QVBoxLayout()
        preset_layout.setContentsMargins(0, 0, 0, 0)
        preset_layout.setSpacing(8)
        preset_layout.addWidget(self._build_preset_cards_widget())
        preset_action_row = QHBoxLayout()
        preset_action_row.setContentsMargins(0, 0, 0, 0)
        preset_action_row.addStretch(1)
        preset_action_row.addWidget(self.apply_step_preset_button)
        preset_layout.addLayout(preset_action_row)

        self.step_key_input = QLineEdit(self)
        self.step_key_input.setPlaceholderText("unique_step_key")
        self.step_type_input = QLineEdit(self)
        self.step_type_input.setPlaceholderText("tap / input_text / wait_for_selector ...")
        self.step_params_input = QPlainTextEdit(self)
        self.step_params_input.setPlaceholderText('{"x": 540, "y": 1200}')
        self.step_params_input.setFixedHeight(180)
        self.step_preset_hint = QLabel("Choose a preset to auto-fill common step values.", self)
        self.step_preset_hint.setWordWrap(True)
        self.step_preset_hint.setObjectName("infoBox")
        self.step_timeout_input = QSpinBox(self)
        self.step_timeout_input.setMinimum(0)
        self.step_timeout_input.setMaximum(3600)
        self.step_timeout_input.setSpecialValueText("none")
        self.step_retry_input = QSpinBox(self)
        self.step_retry_input.setMinimum(0)
        self.step_retry_input.setMaximum(20)
        self.step_on_error_input = QLineEdit(self)
        self.step_on_error_input.setPlaceholderText("continue / stop / custom")
        self.step_capture_checkbox = QCheckBox("Capture artifact on failure", self)
        self.step_capture_checkbox.setChecked(True)
        self.flow_mode_combo = QComboBox(self)
        self.flow_mode_combo.addItems(["Standard Step", "Guarded Step", "Conditional Branch", "Goto Step"])
        self.condition_logic_combo = QComboBox(self)
        self.condition_logic_combo.addItems(["Single", "All", "Any", "Not"])
        self.condition_source_combo = QComboBox(self)
        self.condition_source_combo.addItems(
            [
                "None",
                "Previous Step Status",
                "Step Key Status",
                "Step Output Value",
                "Current Focus Contains",
                "App Running",
                "Screen On",
                "Network Ready",
            ]
        )
        self.condition_step_key_input = QLineEdit(self)
        self.condition_step_key_input.setPlaceholderText("step_key")
        self.condition_status_combo = QComboBox(self)
        self.condition_status_combo.addItems(["succeeded", "failed", "skipped", "running"])
        self.condition_value_input = QLineEdit(self)
        self.condition_value_input.setPlaceholderText("focus text / package name / true|false")
        self.condition_output_key_input = QLineEdit(self)
        self.condition_output_key_input.setPlaceholderText("output key, e.g. matched or result.value")
        self.condition_compare_combo = QComboBox(self)
        self.condition_compare_combo.addItems(["equals", "not_equals", "contains", "truthy", "falsy"])
        self.next_true_input = QLineEdit(self)
        self.next_true_input.setPlaceholderText("step key or numeric position")
        self.next_false_input = QLineEdit(self)
        self.next_false_input.setPlaceholderText("step key or numeric position")
        self.next_success_input = QLineEdit(self)
        self.next_success_input.setPlaceholderText("optional success target")
        self.next_failure_input = QLineEdit(self)
        self.next_failure_input.setPlaceholderText("optional failure target")
        self.next_skip_input = QLineEdit(self)
        self.next_skip_input.setPlaceholderText("optional skip target")
        self.second_condition_source_combo = QComboBox(self)
        self.second_condition_source_combo.addItems(
            [
                "None",
                "Previous Step Status",
                "Step Key Status",
                "Step Output Value",
                "Current Focus Contains",
                "App Running",
                "Screen On",
                "Network Ready",
            ]
        )
        self.second_condition_step_key_input = QLineEdit(self)
        self.second_condition_step_key_input.setPlaceholderText("second step_key")
        self.second_condition_status_combo = QComboBox(self)
        self.second_condition_status_combo.addItems(["succeeded", "failed", "skipped", "running"])
        self.second_condition_output_key_input = QLineEdit(self)
        self.second_condition_output_key_input.setPlaceholderText("second output key")
        self.second_condition_compare_combo = QComboBox(self)
        self.second_condition_compare_combo.addItems(["equals", "not_equals", "contains", "truthy", "falsy"])
        self.second_condition_value_input = QLineEdit(self)
        self.second_condition_value_input.setPlaceholderText("second value")
        self.logic_hint = QLabel(
            "Build run_if / branch / goto visually here. Save will sync these fields back into Params JSON.",
            self,
        )
        self.logic_hint.setWordWrap(True)
        self.logic_hint.setObjectName("infoBox")
        self.flow_mode_combo.currentTextChanged.connect(self._update_logic_builder_state)
        self.condition_logic_combo.currentTextChanged.connect(self._update_logic_builder_state)
        self.condition_source_combo.currentTextChanged.connect(self._update_logic_builder_state)
        self.condition_compare_combo.currentTextChanged.connect(self._update_logic_builder_state)
        self.second_condition_source_combo.currentTextChanged.connect(self._update_logic_builder_state)
        self.second_condition_compare_combo.currentTextChanged.connect(self._update_logic_builder_state)

        form_layout.addRow("Preset Cards", preset_layout)
        form_layout.addRow("Preset Help", self.step_preset_hint)
        form_layout.addRow("Step Key", self.step_key_input)
        form_layout.addRow("Step Type", self.step_type_input)
        form_layout.addRow("Params JSON", self.step_params_input)
        form_layout.addRow("Flow Mode", self.flow_mode_combo)
        form_layout.addRow("Condition Logic", self.condition_logic_combo)
        form_layout.addRow("Condition Source", self.condition_source_combo)
        form_layout.addRow("Condition Step", self.condition_step_key_input)
        form_layout.addRow("Condition Status", self.condition_status_combo)
        form_layout.addRow("Output Key", self.condition_output_key_input)
        form_layout.addRow("Compare", self.condition_compare_combo)
        form_layout.addRow("Condition Value", self.condition_value_input)
        form_layout.addRow("Second Source", self.second_condition_source_combo)
        form_layout.addRow("Second Step", self.second_condition_step_key_input)
        form_layout.addRow("Second Status", self.second_condition_status_combo)
        form_layout.addRow("Second Output Key", self.second_condition_output_key_input)
        form_layout.addRow("Second Compare", self.second_condition_compare_combo)
        form_layout.addRow("Second Value", self.second_condition_value_input)
        form_layout.addRow("Next If True", self.next_true_input)
        form_layout.addRow("Next If False", self.next_false_input)
        form_layout.addRow("Next On Success", self.next_success_input)
        form_layout.addRow("Next On Failure", self.next_failure_input)
        form_layout.addRow("Next On Skip", self.next_skip_input)
        form_layout.addRow("Flow Builder", self.logic_hint)
        form_layout.addRow("Timeout (sec)", self.step_timeout_input)
        form_layout.addRow("Retry Limit", self.step_retry_input)
        form_layout.addRow("On Error", self.step_on_error_input)
        form_layout.addRow("Capture", self.step_capture_checkbox)

        actions_row = QHBoxLayout()
        actions_row.addStretch(1)
        self.cancel_button = QPushButton("Cancel", self)
        self.cancel_button.clicked.connect(self.reject)
        self.save_button = QPushButton("Save Step", self)
        self.save_button.clicked.connect(self._on_save)
        actions_row.addWidget(self.cancel_button)
        actions_row.addWidget(self.save_button)

        layout.addLayout(form_layout)
        layout.addLayout(actions_row)

        if step is not None:
            self._load_step(step)
        else:
            self._select_preset_card("Custom")
            self._apply_step_preset("Custom", overwrite_key=False)
            self.step_key_input.setText(default_step_key)
            self._sync_logic_builder_from_params({}, "")
        self._update_logic_builder_state()

    def _load_step(self, step: WorkflowStep) -> None:
        self.step_key_input.setText(step.step_key)
        self.step_type_input.setText(step.step_type)
        self.step_params_input.setPlainText(step.params_json or "")
        self.step_timeout_input.setValue(step.timeout_seconds or 0)
        self.step_retry_input.setValue(step.retry_limit)
        self.step_on_error_input.setText(step.on_error or "")
        self.step_capture_checkbox.setChecked(bool(step.capture_on_failure))
        matched_preset = self._match_step_preset(step)
        self._select_preset_card(matched_preset)
        self.step_preset_hint.setText(str(STEP_PRESETS[matched_preset]["description"]))
        self._sync_logic_builder_from_params(self._safe_parse_params_json(step.params_json or ""), step.step_type)

    def _match_step_preset(self, step: WorkflowStep) -> str:
        normalized_params = (step.params_json or "").strip()
        for preset_name, preset in STEP_PRESETS.items():
            if preset_name == "Custom":
                continue
            preset_type = str(preset["step_type"])
            preset_params = json.dumps(preset["params"], indent=2, ensure_ascii=False).strip()
            if step.step_type == preset_type and normalized_params == preset_params:
                return preset_name
        return "Custom"

    def _build_preset_cards_widget(self) -> QWidget:
        host = QWidget(self)
        host_layout = QVBoxLayout(host)
        host_layout.setContentsMargins(0, 0, 0, 0)
        host_layout.setSpacing(8)

        scroll = QScrollArea(host)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)

        content = QWidget(scroll)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(8)

        for group_name, preset_names in PRESET_GROUPS.items():
            if group_name == "All":
                continue
            section = QFrame(content)
            section_layout = QVBoxLayout(section)
            section_layout.setContentsMargins(0, 0, 0, 0)
            section_layout.setSpacing(4)

            section_label = QLabel(group_name, section)
            section_label.setObjectName("sectionLabel")
            section_label.setStyleSheet("font-size: 11px;")
            section_layout.addWidget(section_label)

            cards = QWidget(section)
            cards_layout = QGridLayout(cards)
            cards_layout.setContentsMargins(0, 0, 0, 0)
            cards_layout.setHorizontalSpacing(6)
            cards_layout.setVerticalSpacing(6)

            for index, preset_name in enumerate(preset_names):
                button = QPushButton(self._preset_card_text(preset_name), cards)
                button.setCheckable(True)
                button.setCursor(Qt.PointingHandCursor)
                button.setToolTip(str(STEP_PRESETS[preset_name]["description"]))
                button.clicked.connect(lambda _checked=False, name=preset_name: self._select_preset_card(name))
                button.setStyleSheet(
                    "text-align: left; min-height: 56px; padding: 7px 9px; border-radius: 8px;"
                )
                self.step_preset_buttons[preset_name] = button
                cards_layout.addWidget(button, index // 2, index % 2)

            section_layout.addWidget(cards)
            content_layout.addWidget(section)

        content_layout.addStretch(1)
        scroll.setWidget(content)
        host_layout.addWidget(scroll)
        return host

    def _preset_card_text(self, preset_name: str) -> str:
        description = str(STEP_PRESETS[preset_name]["description"]).strip()
        short_description = description if len(description) <= 44 else f"{description[:41].rstrip()}..."
        icon = self._preset_group_icon(preset_name)
        return f"{icon} {preset_name}\n{short_description}"

    def _preset_group_icon(self, preset_name: str) -> str:
        for group_name, presets in PRESET_GROUPS.items():
            if group_name == "All":
                continue
            if preset_name in presets:
                return PRESET_GROUP_ICONS.get(group_name, "•")
        return "•"

    def _select_preset_card(self, preset_name: str) -> None:
        self.selected_preset_name = preset_name if preset_name in STEP_PRESETS else "Custom"
        for name, button in self.step_preset_buttons.items():
            button.blockSignals(True)
            button.setChecked(name == self.selected_preset_name)
            button.setText(self._preset_card_text(name))
            if name == self.selected_preset_name:
                button.setStyleSheet(
                    "text-align: left; min-height: 56px; padding: 7px 9px; border-radius: 8px; "
                    "background: #2f7f89; color: #ffffff; border: 1px solid #2f7f89; font-weight: 600;"
                )
            else:
                button.setStyleSheet(
                    "text-align: left; min-height: 56px; padding: 7px 9px; border-radius: 8px; "
                    "background: #fffdf8; color: #31435f; border: 1px solid #d9d1c4;"
                )
            button.blockSignals(False)
        self._on_step_preset_changed(self.selected_preset_name)

    def _on_step_preset_changed(self, preset_name: str) -> None:
        preset = STEP_PRESETS.get(preset_name, STEP_PRESETS["Custom"])
        self.step_preset_hint.setText(str(preset["description"]))

    def _apply_selected_step_preset(self) -> None:
        self._apply_step_preset(
            self.selected_preset_name,
            overwrite_key=not bool(self.step_key_input.text().strip()),
        )

    def _apply_step_preset(self, preset_name: str, *, overwrite_key: bool) -> None:
        preset = STEP_PRESETS.get(preset_name, STEP_PRESETS["Custom"])
        self.step_preset_hint.setText(str(preset["description"]))
        self.step_type_input.setText(str(preset["step_type"]))
        params = dict(preset["params"]) if isinstance(preset["params"], dict) else {}
        self.step_params_input.setPlainText(json.dumps(params, indent=2, ensure_ascii=False))
        self.step_timeout_input.setValue(int(preset["timeout_seconds"]))
        self.step_retry_input.setValue(int(preset["retry_limit"]))
        self.step_on_error_input.setText(str(preset["on_error"]))
        self.step_capture_checkbox.setChecked(bool(preset["capture_on_failure"]))
        if overwrite_key:
            self.step_key_input.setText(str(preset["step_key_prefix"]))
        self._sync_logic_builder_from_params(params, str(preset["step_type"]))

    def payload(self) -> WorkflowStepPayload:
        timeout_value = self.step_timeout_input.value()
        params_payload = self._build_params_payload()
        return WorkflowStepPayload(
            step_key=self.step_key_input.text(),
            step_type=self._resolved_step_type(),
            params_json=json.dumps(params_payload, indent=2, ensure_ascii=False),
            timeout_seconds=None if timeout_value == 0 else timeout_value,
            retry_limit=self.step_retry_input.value(),
            on_error=self.step_on_error_input.text(),
            capture_on_failure=self.step_capture_checkbox.isChecked(),
        )

    def _on_save(self) -> None:
        if not self.step_key_input.text().strip():
            QMessageBox.warning(self, "Step", "Step key is required.")
            return
        if not self._resolved_step_type().strip():
            QMessageBox.warning(self, "Step", "Step type is required.")
            return
        self.accept()

    def _resolved_step_type(self) -> str:
        flow_mode = self.flow_mode_combo.currentText()
        if flow_mode == "Conditional Branch":
            return "branch"
        if flow_mode == "Goto Step":
            return "goto"
        return self.step_type_input.text().strip()

    def _safe_parse_params_json(self, raw: str) -> dict[str, object]:
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _sync_logic_builder_from_params(self, params: dict[str, object], step_type: str) -> None:
        normalized_type = (step_type or "").strip().lower()
        if normalized_type == "branch":
            self.flow_mode_combo.setCurrentText("Conditional Branch")
        elif normalized_type == "goto":
            self.flow_mode_combo.setCurrentText("Goto Step")
        elif params.get("run_if") or any(params.get(key) for key in ("next_on_success", "next_on_failure", "next_on_skip")):
            self.flow_mode_combo.setCurrentText("Guarded Step")
        else:
            self.flow_mode_combo.setCurrentText("Standard Step")

        condition = params.get("condition") if normalized_type == "branch" else params.get("run_if")
        self._load_condition_builder(condition)
        self.next_true_input.setText(str(params.get("next_if_true") or ""))
        self.next_false_input.setText(str(params.get("next_if_false") or ""))
        self.next_success_input.setText(str(params.get("next_on_success") or params.get("next_step") or ""))
        self.next_failure_input.setText(str(params.get("next_on_failure") or ""))
        self.next_skip_input.setText(str(params.get("next_on_skip") or ""))
        if normalized_type == "goto":
            self.next_success_input.setText(str(params.get("target_step") or ""))
        self._update_logic_builder_state()

    def _load_condition_builder(self, condition: object) -> None:
        self.condition_logic_combo.setCurrentText("Single")
        self.condition_source_combo.setCurrentText("None")
        self.condition_step_key_input.clear()
        self.condition_status_combo.setCurrentText("succeeded")
        self.condition_output_key_input.clear()
        self.condition_compare_combo.setCurrentText("equals")
        self.condition_value_input.clear()
        self.second_condition_source_combo.setCurrentText("None")
        self.second_condition_step_key_input.clear()
        self.second_condition_status_combo.setCurrentText("succeeded")
        self.second_condition_output_key_input.clear()
        self.second_condition_compare_combo.setCurrentText("equals")
        self.second_condition_value_input.clear()
        if condition is None:
            return
        if isinstance(condition, dict) and "all" in condition:
            self.condition_logic_combo.setCurrentText("All")
            items = list(condition.get("all") or [])
            if items:
                self._apply_condition_to_widgets(items[0], secondary=False)
            if len(items) > 1:
                self._apply_condition_to_widgets(items[1], secondary=True)
            return
        if isinstance(condition, dict) and "any" in condition:
            self.condition_logic_combo.setCurrentText("Any")
            items = list(condition.get("any") or [])
            if items:
                self._apply_condition_to_widgets(items[0], secondary=False)
            if len(items) > 1:
                self._apply_condition_to_widgets(items[1], secondary=True)
            return
        if isinstance(condition, dict) and "not" in condition:
            self.condition_logic_combo.setCurrentText("Not")
            self._apply_condition_to_widgets(condition.get("not"), secondary=False)
            return
        self._apply_condition_to_widgets(condition, secondary=False)

    def _apply_condition_to_widgets(self, condition: object, *, secondary: bool) -> None:
        source_combo = self.second_condition_source_combo if secondary else self.condition_source_combo
        step_key_input = self.second_condition_step_key_input if secondary else self.condition_step_key_input
        status_combo = self.second_condition_status_combo if secondary else self.condition_status_combo
        output_key_input = self.second_condition_output_key_input if secondary else self.condition_output_key_input
        compare_combo = self.second_condition_compare_combo if secondary else self.condition_compare_combo
        value_input = self.second_condition_value_input if secondary else self.condition_value_input
        if isinstance(condition, bool):
            source_combo.setCurrentText("Network Ready" if condition else "None")
            return
        if not isinstance(condition, dict):
            return
        if condition.get("current_focus_contains") is not None:
            source_combo.setCurrentText("Current Focus Contains")
            value_input.setText(str(condition.get("current_focus_contains") or ""))
        elif condition.get("app_running") is not None:
            source_combo.setCurrentText("App Running")
            value_input.setText(str(condition.get("app_running") or ""))
        elif condition.get("screen_on") is not None:
            source_combo.setCurrentText("Screen On")
            value_input.setText("true" if bool(condition.get("screen_on")) else "false")
        elif condition.get("network_ready") is not None:
            source_combo.setCurrentText("Network Ready")
            value_input.setText("true" if bool(condition.get("network_ready")) else "false")
        elif condition.get("step_key") is not None:
            step_key_input.setText(str(condition.get("step_key") or ""))
            if any(key in condition for key in ("output_key", "equals", "not_equals", "contains", "truthy", "falsy")):
                source_combo.setCurrentText("Step Output Value")
                output_key_input.setText(str(condition.get("output_key") or ""))
                for compare_name in ("equals", "not_equals", "contains", "truthy", "falsy"):
                    if compare_name in condition:
                        compare_combo.setCurrentText(compare_name)
                        if compare_name not in {"truthy", "falsy"}:
                            value_input.setText(str(condition.get(compare_name) or ""))
                        break
            else:
                source_combo.setCurrentText("Step Key Status")
            if condition.get("status") and source_combo.currentText() == "Step Key Status":
                status_combo.setCurrentText(str(condition.get("status")))
        elif any(key in condition for key in ("status", "status_in", "succeeded", "failed", "skipped")):
            source_combo.setCurrentText("Previous Step Status")
            if condition.get("status"):
                status_combo.setCurrentText(str(condition.get("status")))

    def _build_condition_from_builder(self) -> object | None:
        primary = self._build_single_condition_from_widgets(secondary=False)
        logic_mode = self.condition_logic_combo.currentText()
        if logic_mode == "Single":
            return primary
        if logic_mode == "Not":
            return None if primary is None else {"not": primary}
        secondary = self._build_single_condition_from_widgets(secondary=True)
        items = [item for item in (primary, secondary) if item is not None]
        if not items:
            return None
        if logic_mode == "All":
            return {"all": items}
        if logic_mode == "Any":
            return {"any": items}
        return primary

    def _build_single_condition_from_widgets(self, *, secondary: bool) -> object | None:
        source_combo = self.second_condition_source_combo if secondary else self.condition_source_combo
        step_key_input = self.second_condition_step_key_input if secondary else self.condition_step_key_input
        status_combo = self.second_condition_status_combo if secondary else self.condition_status_combo
        output_key_input = self.second_condition_output_key_input if secondary else self.condition_output_key_input
        compare_combo = self.second_condition_compare_combo if secondary else self.condition_compare_combo
        value_input = self.second_condition_value_input if secondary else self.condition_value_input
        source = source_combo.currentText()
        if source == "None":
            return None
        if source == "Previous Step Status":
            return {"status": status_combo.currentText()}
        if source == "Step Key Status":
            step_key = step_key_input.text().strip()
            if not step_key:
                return None
            return {"step_key": step_key, "status": status_combo.currentText()}
        if source == "Step Output Value":
            step_key = step_key_input.text().strip()
            output_key = output_key_input.text().strip()
            if not step_key or not output_key:
                return None
            compare_mode = compare_combo.currentText()
            payload: dict[str, object] = {"step_key": step_key, "output_key": output_key}
            if compare_mode in {"truthy", "falsy"}:
                payload[compare_mode] = True
            else:
                payload[compare_mode] = value_input.text().strip()
            return payload
        value = value_input.text().strip()
        if source == "Current Focus Contains":
            return {"current_focus_contains": value} if value else None
        if source == "App Running":
            return {"app_running": value} if value else None
        if source == "Screen On":
            return {"screen_on": value.lower() not in {"false", "0", "no", "off"}}
        if source == "Network Ready":
            return {"network_ready": value.lower() not in {"false", "0", "no", "off"}} if value else {"network_ready": True}
        return None

    def _build_params_payload(self) -> dict[str, object]:
        params = self._safe_parse_params_json(self.step_params_input.toPlainText())
        for key in (
            "run_if",
            "condition",
            "next_if_true",
            "next_if_false",
            "next_on_success",
            "next_on_failure",
            "next_on_skip",
            "next_step",
            "target_step",
        ):
            params.pop(key, None)

        flow_mode = self.flow_mode_combo.currentText()
        condition = self._build_condition_from_builder()
        if flow_mode == "Guarded Step" and condition is not None:
            params["run_if"] = condition
        if flow_mode == "Conditional Branch":
            if condition is not None:
                params["condition"] = condition
            if self.next_true_input.text().strip():
                params["next_if_true"] = self.next_true_input.text().strip()
            if self.next_false_input.text().strip():
                params["next_if_false"] = self.next_false_input.text().strip()
        elif flow_mode == "Goto Step":
            if self.next_success_input.text().strip():
                params["target_step"] = self.next_success_input.text().strip()
        else:
            if self.next_success_input.text().strip():
                params["next_on_success"] = self.next_success_input.text().strip()
            if self.next_failure_input.text().strip():
                params["next_on_failure"] = self.next_failure_input.text().strip()
            if self.next_skip_input.text().strip():
                params["next_on_skip"] = self.next_skip_input.text().strip()
        return params

    def _update_logic_builder_state(self) -> None:
        flow_mode = self.flow_mode_combo.currentText()
        logic_mode = self.condition_logic_combo.currentText()
        self._update_single_condition_widgets(secondary=False)
        second_enabled = logic_mode in {"All", "Any"}
        for widget in (
            self.second_condition_source_combo,
            self.second_condition_step_key_input,
            self.second_condition_status_combo,
            self.second_condition_output_key_input,
            self.second_condition_compare_combo,
            self.second_condition_value_input,
        ):
            widget.setEnabled(second_enabled)
        if second_enabled:
            self._update_single_condition_widgets(secondary=True)
        is_branch = flow_mode == "Conditional Branch"
        is_goto = flow_mode == "Goto Step"
        self.next_true_input.setEnabled(is_branch)
        self.next_false_input.setEnabled(is_branch)
        self.next_success_input.setEnabled(not is_branch)
        self.next_failure_input.setEnabled(flow_mode in {"Standard Step", "Guarded Step"})
        self.next_skip_input.setEnabled(flow_mode in {"Standard Step", "Guarded Step"})
        if is_goto:
            self.logic_hint.setText("Goto Step will jump directly to the target in Next On Success.")
        elif is_branch:
            self.logic_hint.setText("Conditional Branch will evaluate the condition and jump to Next If True or Next If False.")
        elif flow_mode == "Guarded Step":
            self.logic_hint.setText(
                f"Guarded Step uses run_if before execution. Logic mode is {logic_mode.lower()} and can optionally redirect on success, failure, or skip."
            )
        else:
            self.logic_hint.setText(
                f"Standard Step can use {logic_mode.lower()} condition logic and still define optional next_on_success / next_on_failure / next_on_skip targets."
            )

    def _update_single_condition_widgets(self, *, secondary: bool) -> None:
        source_combo = self.second_condition_source_combo if secondary else self.condition_source_combo
        step_key_input = self.second_condition_step_key_input if secondary else self.condition_step_key_input
        status_combo = self.second_condition_status_combo if secondary else self.condition_status_combo
        output_key_input = self.second_condition_output_key_input if secondary else self.condition_output_key_input
        compare_combo = self.second_condition_compare_combo if secondary else self.condition_compare_combo
        value_input = self.second_condition_value_input if secondary else self.condition_value_input
        condition_source = source_combo.currentText()
        condition_needs_step = condition_source in {"Step Key Status", "Step Output Value"}
        condition_needs_status = condition_source in {"Previous Step Status", "Step Key Status"}
        condition_needs_value = condition_source in {"Current Focus Contains", "App Running", "Screen On", "Network Ready", "Step Output Value"}
        condition_needs_output_key = condition_source == "Step Output Value"
        condition_needs_compare = condition_source == "Step Output Value"
        step_key_input.setEnabled(condition_needs_step)
        status_combo.setEnabled(condition_needs_status)
        output_key_input.setEnabled(condition_needs_output_key)
        compare_combo.setEnabled(condition_needs_compare)
        value_input.setEnabled(condition_needs_value)
        if condition_source == "Step Output Value" and compare_combo.currentText() in {"truthy", "falsy"}:
            value_input.setEnabled(False)


class WorkflowEditorDialog(QDialog):
    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        title: str,
        workflow: Workflow | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(620, 480)
        self.setMinimumSize(540, 420)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        form_layout = QFormLayout()
        form_layout.setSpacing(10)
        form_layout.setLabelAlignment(Qt.AlignLeft | Qt.AlignTop)
        form_layout.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form_layout.setRowWrapPolicy(QFormLayout.WrapLongRows)

        self.workflow_name_input = QLineEdit(self)
        self.workflow_name_input.setPlaceholderText("Workflow name")
        self.workflow_description_input = QPlainTextEdit(self)
        self.workflow_description_input.setPlaceholderText("Workflow description")
        self.workflow_description_input.setFixedHeight(140)
        self.workflow_notes_input = QPlainTextEdit(self)
        self.workflow_notes_input.setPlaceholderText("Version notes")
        self.workflow_notes_input.setFixedHeight(110)

        form_layout.addRow("Name", self.workflow_name_input)
        form_layout.addRow("Description", self.workflow_description_input)
        form_layout.addRow("Notes", self.workflow_notes_input)

        actions_row = QHBoxLayout()
        actions_row.addStretch(1)
        cancel_button = QPushButton("Cancel", self)
        cancel_button.clicked.connect(self.reject)
        save_button = QPushButton("Save Workflow", self)
        save_button.clicked.connect(self._on_save)
        actions_row.addWidget(cancel_button)
        actions_row.addWidget(save_button)

        layout.addLayout(form_layout)
        layout.addLayout(actions_row)

        if workflow is not None:
            self.workflow_name_input.setText(workflow.name)
            self.workflow_description_input.setPlainText(workflow.description or "")

    def payload(self) -> WorkflowPayload:
        return WorkflowPayload(
            name=self.workflow_name_input.text(),
            description=self.workflow_description_input.toPlainText(),
            notes=self.workflow_notes_input.toPlainText(),
        )

    def _on_save(self) -> None:
        if not self.workflow_name_input.text().strip():
            QMessageBox.warning(self, "Workflow", "Workflow name is required.")
            return
        self.accept()


class BackgroundTaskWorker(QObject):
    finished = Signal(object)
    failed = Signal(str)
    progress = Signal(object)

    def __init__(self, task_callable) -> None:
        super().__init__()
        self._task_callable = task_callable

    def run(self) -> None:
        try:
            result = self._task_callable(self.progress.emit)
        except Exception as exc:  # pragma: no cover - UI thread handoff
            self.failed.emit(str(exc))
            return
        self.finished.emit(result)


class SettingsDialog(QDialog):
    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        config: AppConfig,
        db_path: Path,
        log_file: Path,
        auto_refresh_seconds: int,
        recovery_interval_seconds: int,
        stale_timeout_seconds: int,
        focus_execution_tab: bool,
        show_onboarding_on_startup: bool,
        window_width: int,
        window_height: int,
    ) -> None:
        super().__init__(parent)
        self.project_root = config.project_root
        self.original_values = {
            "executions/auto_refresh_seconds": auto_refresh_seconds,
            "executions/recovery_interval_seconds": recovery_interval_seconds,
            "executions/stale_timeout_seconds": stale_timeout_seconds,
            "ui/focus_execution_tab_on_run": focus_execution_tab,
            "ui/show_onboarding_on_startup": show_onboarding_on_startup,
            "window/default_width": window_width,
            "window/default_height": window_height,
            "runtime/app_name": config.app_name,
            "runtime/app_env": config.app_env,
            "runtime/adb_path": config.adb_path,
            "runtime/data_dir": str(config.data_dir.relative_to(config.project_root)),
            "runtime/log_dir": str(config.log_dir.relative_to(config.project_root)),
            "runtime/artifact_dir": str(config.artifact_dir.relative_to(config.project_root)),
        }
        self.setWindowTitle("Settings")
        self.resize(680, 520)
        self.setMinimumSize(600, 460)
        self.validation_labels: dict[str, QLabel] = {}
        self.field_state_labels: dict[str, QLabel] = {}
        self.field_text_labels: dict[str, QLabel] = {}
        self._field_changed_map: dict[str, bool] = {}
        self._validated_success_keys: set[str] = set()
        self._last_tested_path_values: dict[str, str] = {}
        self._field_widgets: dict[str, QWidget] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        intro = QLabel(
            "Tune desktop behavior, runtime paths, and default window sizing here. Most values apply on the next launch; ADB path applies immediately.",
            self,
        )
        intro.setObjectName("mutedBodyLabel")
        intro.setWordWrap(True)

        self.restart_badge = QLabel("Restart Required", self)
        self.restart_badge.setObjectName("metricBadge")
        self.restart_note = QLabel(
            "Changes to environment, directories, and default window size are applied fully after restarting the app.",
            self,
        )
        self.restart_note.setObjectName("mutedBodyLabel")
        self.restart_note.setWordWrap(True)
        self.change_summary = QLabel("No pending changes.", self)
        self.change_summary.setObjectName("infoBox")
        self.change_summary.setWordWrap(True)

        general_card = QFrame(self)
        general_card.setObjectName("panelCard")
        general_layout = QFormLayout(general_card)
        general_layout.setContentsMargins(10, 10, 10, 10)
        general_layout.setSpacing(8)
        general_layout.setLabelAlignment(Qt.AlignLeft | Qt.AlignTop)

        self.auto_refresh_seconds_input = QSpinBox(self)
        self.auto_refresh_seconds_input.setRange(1, 30)
        self.auto_refresh_seconds_input.setValue(auto_refresh_seconds)
        self.auto_refresh_seconds_input.setSuffix(" sec")
        self.auto_refresh_seconds_input.valueChanged.connect(self._update_change_preview)

        self.recovery_interval_seconds_input = QSpinBox(self)
        self.recovery_interval_seconds_input.setRange(5, 300)
        self.recovery_interval_seconds_input.setValue(recovery_interval_seconds)
        self.recovery_interval_seconds_input.setSuffix(" sec")
        self.recovery_interval_seconds_input.valueChanged.connect(self._update_change_preview)

        self.stale_timeout_seconds_input = QSpinBox(self)
        self.stale_timeout_seconds_input.setRange(15, 1800)
        self.stale_timeout_seconds_input.setValue(stale_timeout_seconds)
        self.stale_timeout_seconds_input.setSuffix(" sec")
        self.stale_timeout_seconds_input.valueChanged.connect(self._update_change_preview)

        self.focus_execution_tab_checkbox = QCheckBox("Open the Executions tab automatically when a run starts", self)
        self.focus_execution_tab_checkbox.setChecked(focus_execution_tab)
        self.focus_execution_tab_checkbox.toggled.connect(self._update_change_preview)

        self.show_onboarding_checkbox = QCheckBox("Show the quick-start guide on startup", self)
        self.show_onboarding_checkbox.setChecked(show_onboarding_on_startup)
        self.show_onboarding_checkbox.toggled.connect(self._update_change_preview)

        general_layout.addRow(
            self._make_field_label("Auto Refresh Interval", "executions/auto_refresh_seconds"),
            self._field_with_notice(
                self.auto_refresh_seconds_input,
                field_key="executions/auto_refresh_seconds",
                state_text="Apply Now",
                notice_text="Updates the execution polling interval immediately.",
                restart_required=False,
            ),
        )
        general_layout.addRow(
            self._make_field_label("Recovery Interval", "executions/recovery_interval_seconds"),
            self._field_with_notice(
                self.recovery_interval_seconds_input,
                field_key="executions/recovery_interval_seconds",
                state_text="Apply Now",
                notice_text="Controls how often stale execution recovery scans run in the background.",
                restart_required=False,
            ),
        )
        general_layout.addRow(
            self._make_field_label("Stale Timeout", "executions/stale_timeout_seconds"),
            self._field_with_notice(
                self.stale_timeout_seconds_input,
                field_key="executions/stale_timeout_seconds",
                state_text="Apply Now",
                notice_text="Executions older than this running age are marked orphaned and become resumable.",
                restart_required=False,
            ),
        )
        general_layout.addRow(
            self._make_field_label("Run UX", "ui/focus_execution_tab_on_run"),
            self._field_with_notice(
                self.focus_execution_tab_checkbox,
                field_key="ui/focus_execution_tab_on_run",
                state_text="Apply Now",
                notice_text="Changes whether the app jumps to Executions as soon as a run starts.",
                restart_required=False,
            ),
        )
        general_layout.addRow(
            self._make_field_label("Onboarding", "ui/show_onboarding_on_startup"),
            self._field_with_notice(
                self.show_onboarding_checkbox,
                field_key="ui/show_onboarding_on_startup",
                state_text="Apply Now",
                notice_text="Controls whether the welcome guide appears on startup.",
                restart_required=False,
            ),
        )

        path_card = QFrame(self)
        path_card.setObjectName("panelCard")
        path_layout = QFormLayout(path_card)
        path_layout.setContentsMargins(10, 10, 10, 10)
        path_layout.setSpacing(8)
        path_layout.setLabelAlignment(Qt.AlignLeft | Qt.AlignTop)

        self.app_name_input = QLineEdit(self)
        self.app_name_input.setText(config.app_name)
        self.app_name_input.textChanged.connect(self._update_change_preview)
        self.app_env_input = QLineEdit(self)
        self.app_env_input.setText(config.app_env)
        self.app_env_input.textChanged.connect(self._update_change_preview)
        self.adb_path_input = QLineEdit(self)
        self.adb_path_input.setText(config.adb_path)
        self.adb_path_input.textChanged.connect(self._update_change_preview)
        self.data_dir_input = QLineEdit(self)
        self.data_dir_input.setText(str(config.data_dir.relative_to(config.project_root)))
        self.data_dir_input.textChanged.connect(self._update_change_preview)
        self.log_dir_input = QLineEdit(self)
        self.log_dir_input.setText(str(config.log_dir.relative_to(config.project_root)))
        self.log_dir_input.textChanged.connect(self._update_change_preview)
        self.artifact_dir_input = QLineEdit(self)
        self.artifact_dir_input.setText(str(config.artifact_dir.relative_to(config.project_root)))
        self.artifact_dir_input.textChanged.connect(self._update_change_preview)
        self.default_window_width_input = QSpinBox(self)
        self.default_window_width_input.setRange(1024, 3840)
        self.default_window_width_input.setValue(window_width)
        self.default_window_width_input.valueChanged.connect(self._update_change_preview)
        self.default_window_height_input = QSpinBox(self)
        self.default_window_height_input.setRange(720, 2160)
        self.default_window_height_input.setValue(window_height)
        self.default_window_height_input.valueChanged.connect(self._update_change_preview)

        path_layout.addRow(
            self._make_field_label("App Name", "runtime/app_name"),
            self._field_with_notice(
                self.app_name_input,
                field_key="runtime/app_name",
                state_text="Apply Now",
                notice_text="Updates the window title and header label right away.",
                restart_required=False,
            ),
        )
        path_layout.addRow(
            self._make_field_label("Environment", "runtime/app_env"),
            self._field_with_notice(
                self.app_env_input,
                field_key="runtime/app_env",
                state_text="Apply Now",
                notice_text="Updates the environment chip immediately.",
                restart_required=False,
            ),
        )
        path_layout.addRow(
            self._make_field_label("ADB Path", "runtime/adb_path"),
            self._field_with_notice(
                self._path_picker_row(self.adb_path_input, self._browse_adb_path, test_handler=self._on_test_adb),
                field_key="runtime/adb_path",
                state_text="Apply Now",
                notice_text="Used immediately for future ADB commands.",
                restart_required=False,
            ),
        )
        path_layout.addRow(
            self._make_field_label("Data Dir", "runtime/data_dir"),
            self._field_with_notice(
                self._path_picker_row(self.data_dir_input, self._browse_data_dir),
                field_key="runtime/data_dir",
                state_text="Restart Needed",
                notice_text="Best applied on the next launch so the app rehydrates storage paths cleanly.",
                restart_required=True,
            ),
        )
        path_layout.addRow(
            self._make_field_label("Log Dir", "runtime/log_dir"),
            self._field_with_notice(
                self._path_picker_row(self.log_dir_input, self._browse_log_dir),
                field_key="runtime/log_dir",
                state_text="Restart Needed",
                notice_text="New log destination is fully respected after reopening the app.",
                restart_required=True,
            ),
        )
        path_layout.addRow(
            self._make_field_label("Artifact Dir", "runtime/artifact_dir"),
            self._field_with_notice(
                self._path_picker_row(self.artifact_dir_input, self._browse_artifact_dir),
                field_key="runtime/artifact_dir",
                state_text="Restart Needed",
                notice_text="Future artifact writes are safest after restart with the new artifact root.",
                restart_required=True,
            ),
        )
        path_layout.addRow(
            self._make_field_label("Default Window Width", "window/default_width"),
            self._field_with_notice(
                self.default_window_width_input,
                field_key="window/default_width",
                state_text="Restart Needed",
                notice_text="Used as the default starting width on the next launch.",
                restart_required=True,
            ),
        )
        path_layout.addRow(
            self._make_field_label("Default Window Height", "window/default_height"),
            self._field_with_notice(
                self.default_window_height_input,
                field_key="window/default_height",
                state_text="Restart Needed",
                notice_text="Used as the default starting height on the next launch.",
                restart_required=True,
            ),
        )

        env_card = QFrame(self)
        env_card.setObjectName("panelCard")
        env_layout = QFormLayout(env_card)
        env_layout.setContentsMargins(10, 10, 10, 10)
        env_layout.setSpacing(8)
        env_layout.setLabelAlignment(Qt.AlignLeft | Qt.AlignTop)

        for label, value in (
            ("Environment", config.app_env),
            ("ADB Path", config.adb_path),
            ("Database", str(db_path)),
            ("Log File", str(log_file)),
            ("Artifacts", str(config.artifact_dir)),
        ):
            field = QLineEdit(self)
            field.setReadOnly(True)
            field.setText(value)
            env_layout.addRow(label, field)

        actions = QHBoxLayout()
        self.validate_all_button = QPushButton("Validate All", self)
        self.validate_all_button.setObjectName("compactActionButton")
        self.test_paths_button = QPushButton("Test Paths", self)
        self.test_paths_button.setObjectName("compactActionButton")
        self.import_button = QPushButton("Import", self)
        self.import_button.setObjectName("compactActionButton")
        self.export_button = QPushButton("Export", self)
        self.export_button.setObjectName("compactActionButton")
        self.reset_defaults_button = QPushButton("Reset Defaults", self)
        self.reset_defaults_button.setObjectName("compactActionButton")
        actions.addWidget(self.validate_all_button)
        actions.addWidget(self.test_paths_button)
        actions.addWidget(self.import_button)
        actions.addWidget(self.export_button)
        actions.addWidget(self.reset_defaults_button)
        actions.addStretch(1)
        cancel_button = QPushButton("Cancel", self)
        cancel_button.clicked.connect(self.reject)
        self.save_button = QPushButton("Save Settings", self)
        self.save_button.setObjectName("primaryButton")
        self.save_button.clicked.connect(self._on_save)
        actions.addWidget(cancel_button)
        actions.addWidget(self.save_button)

        layout.addWidget(intro)
        layout.addWidget(self.restart_badge)
        layout.addWidget(self.restart_note)
        layout.addWidget(self.change_summary)
        layout.addWidget(general_card)
        layout.addWidget(path_card)
        layout.addWidget(env_card, 1)
        layout.addLayout(actions)
        self.validate_all_button.clicked.connect(self._on_validate_all)
        self.test_paths_button.clicked.connect(self._on_test_paths)
        self._update_change_preview()

    def _make_field_label(self, text: str, field_key: str) -> QWidget:
        wrapper = QWidget(self)
        layout = QHBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        state_label = QLabel(wrapper)
        state_label.setFixedSize(18, 18)
        state_label.setAlignment(Qt.AlignTop | Qt.AlignHCenter)
        text_label = QLabel(text, wrapper)
        text_label.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        layout.addWidget(state_label, 0)
        layout.addWidget(text_label, 1)
        self.field_state_labels[field_key] = state_label
        self.field_text_labels[field_key] = text_label
        return wrapper

    def _field_with_notice(
        self,
        field_widget: QWidget,
        *,
        field_key: str,
        state_text: str,
        notice_text: str,
        restart_required: bool,
    ) -> QWidget:
        wrapper = QWidget(self)
        layout = QVBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)
        top_row.addWidget(field_widget, 1)

        badge = QLabel(state_text, wrapper)
        badge.setObjectName("metricBadge")
        if restart_required:
            badge.setStyleSheet("background:#f5e6c8;border:1px solid #e6cf9b;color:#7a5a1f;")
        else:
            badge.setStyleSheet("background:#dcefee;border:1px solid #bddedb;color:#214f57;")
        top_row.addWidget(badge, 0, Qt.AlignTop)

        note = QLabel(notice_text, wrapper)
        note.setObjectName("mutedBodyLabel")
        note.setWordWrap(True)

        validation = QLabel("", wrapper)
        validation.setObjectName("validationLabel")
        validation.setWordWrap(True)
        validation.setVisible(False)
        self.validation_labels[field_key] = validation
        self._field_widgets[field_key] = field_widget

        layout.addLayout(top_row)
        layout.addWidget(note)
        layout.addWidget(validation)
        return wrapper

    def _path_picker_row(self, line_edit: QLineEdit, browse_handler, *, test_handler=None) -> QWidget:
        wrapper = QWidget(self)
        layout = QHBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        if test_handler is not None:
            test_button = QPushButton("Test ADB", wrapper)
            test_button.setObjectName("compactActionButton")
            test_button.clicked.connect(test_handler)
            layout.addWidget(test_button)
        browse_button = QPushButton("Browse...", wrapper)
        browse_button.setObjectName("compactActionButton")
        browse_button.clicked.connect(browse_handler)
        layout.addWidget(line_edit, 1)
        layout.addWidget(browse_button)
        return wrapper

    def _browse_adb_path(self) -> None:
        current = self.adb_path_input.text().strip() or "adb"
        selected, _ = QFileDialog.getOpenFileName(
            self,
            "Select ADB Executable",
            current,
            "Executable Files (*.exe *.bat *.cmd);;All Files (*)",
        )
        if selected:
            self.adb_path_input.setText(selected)
            self._validate_form(show_messages=False)

    def _browse_data_dir(self) -> None:
        self._browse_directory_into(self.data_dir_input, "Select Data Directory")

    def _browse_log_dir(self) -> None:
        self._browse_directory_into(self.log_dir_input, "Select Log Directory")

    def _browse_artifact_dir(self) -> None:
        self._browse_directory_into(self.artifact_dir_input, "Select Artifact Directory")

    def _browse_directory_into(self, target_input: QLineEdit, title: str) -> None:
        current_text = target_input.text().strip()
        start_dir = str((self.project_root / current_text).resolve()) if current_text else str(self.project_root)
        selected = QFileDialog.getExistingDirectory(self, title, start_dir)
        if selected:
            selected_path = Path(selected)
            try:
                relative_path = selected_path.relative_to(self.project_root)
                target_input.setText(str(relative_path))
            except ValueError:
                target_input.setText(str(selected_path))
            self._validate_form(show_messages=False)

    def _is_adb_path_valid(self, value: str) -> bool:
        candidate = value.strip()
        if not candidate:
            return False
        expanded = Path(candidate)
        if expanded.is_absolute():
            return expanded.exists()
        if (self.project_root / candidate).exists():
            return True
        return shutil.which(candidate) is not None

    def _update_change_preview(self) -> None:
        values = self.current_values()
        changed_labels: list[str] = []
        field_map = {
            "executions/auto_refresh_seconds": ("Auto Refresh Interval", self.auto_refresh_seconds_input),
            "executions/recovery_interval_seconds": ("Recovery Interval", self.recovery_interval_seconds_input),
            "executions/stale_timeout_seconds": ("Stale Timeout", self.stale_timeout_seconds_input),
            "ui/focus_execution_tab_on_run": ("Run UX", self.focus_execution_tab_checkbox),
            "ui/show_onboarding_on_startup": ("Onboarding", self.show_onboarding_checkbox),
            "window/default_width": ("Default Window Width", self.default_window_width_input),
            "window/default_height": ("Default Window Height", self.default_window_height_input),
            "runtime/app_name": ("App Name", self.app_name_input),
            "runtime/app_env": ("Environment", self.app_env_input),
            "runtime/adb_path": ("ADB Path", self.adb_path_input),
            "runtime/data_dir": ("Data Dir", self.data_dir_input),
            "runtime/log_dir": ("Log Dir", self.log_dir_input),
            "runtime/artifact_dir": ("Artifact Dir", self.artifact_dir_input),
        }
        for key, (label, widget) in field_map.items():
            changed = values.get(key) != self.original_values.get(key)
            self._field_changed_map[key] = changed
            widget.setProperty("changed", changed)
            if key in self._path_field_keys() and changed:
                cached_value = self._last_tested_path_values.get(key)
                current_value = str(values.get(key, "")).strip()
                if cached_value != current_value:
                    self._validated_success_keys.discard(key)
            widget.style().unpolish(widget)
            widget.style().polish(widget)
            self._set_field_state(key, "changed" if changed else ("valid" if key in self._validated_success_keys else "idle"))
            if changed:
                changed_labels.append(label)
        if changed_labels:
            self.change_summary.setText("Pending changes: " + ", ".join(changed_labels))
        else:
            self.change_summary.setText("No pending changes.")
        self._validate_form(show_messages=False, mark_valid=False)

    def _set_validation_message(self, field_key: str, message: str, *, state: str = "error") -> None:
        label = self.validation_labels.get(field_key)
        if label is None:
            return
        label.setText(message)
        label.setProperty("state", state)
        label.style().unpolish(label)
        label.style().polish(label)
        label.setVisible(bool(message))
        if message:
            self._set_field_state(field_key, state)

    def _clear_validation_messages(self) -> None:
        for label in self.validation_labels.values():
            label.clear()
            label.setProperty("state", "error")
            label.setVisible(False)

    def _resolve_runtime_path(self, value: str) -> Path:
        candidate = Path(value.strip())
        if candidate.is_absolute():
            return candidate
        return (self.project_root / candidate).resolve()

    def _path_field_keys(self) -> tuple[str, ...]:
        return (
            "runtime/adb_path",
            "runtime/data_dir",
            "runtime/log_dir",
            "runtime/artifact_dir",
        )

    def _pending_path_retest_keys(self, values: dict[str, object] | None = None) -> list[str]:
        current_values = values or self.current_values()
        pending: list[str] = []
        for key in self._path_field_keys():
            if not self._field_changed_map.get(key):
                continue
            if self._last_tested_path_values.get(key) != str(current_values.get(key, "")).strip():
                pending.append(key)
        return pending

    def _test_directory_path(self, value: str) -> tuple[bool, str]:
        directory = self._resolve_runtime_path(value)
        try:
            directory.mkdir(parents=True, exist_ok=True)
            if not directory.exists():
                return False, f"Directory could not be created: {directory}"
            if not directory.is_dir():
                return False, f"Path is not a directory: {directory}"
            if not os.access(directory, os.R_OK):
                return False, f"Read permission is missing for {directory}"
            if not os.access(directory, os.W_OK):
                return False, f"Write permission is missing for {directory}"
            try:
                next(directory.iterdir(), None)
            except Exception as exc:
                return False, f"Cannot list {directory}: {exc}"
            probe = directory / ".android_pro_write_test.tmp"
            probe.write_text("ok", encoding="utf-8")
            read_back = probe.read_text(encoding="utf-8")
            if read_back != "ok":
                return False, f"Read/write probe mismatch in {directory}"
            probe.unlink(missing_ok=True)
        except Exception as exc:
            return False, f"Directory check failed for {directory}: {exc}"
        return True, f"Readable and writable: {directory}"

    def _validate_form(self, *, show_messages: bool, mark_valid: bool = False) -> bool:
        self._clear_validation_messages()
        values = self.current_values()
        errors: dict[str, str] = {}
        if not str(values["runtime/app_name"]).strip():
            errors["runtime/app_name"] = "App Name is required."
        if not str(values["runtime/app_env"]).strip():
            errors["runtime/app_env"] = "Environment is required."
        if not self._is_adb_path_valid(str(values["runtime/adb_path"])):
            errors["runtime/adb_path"] = "ADB Path was not found. Use a valid executable path or a command available in PATH."
        for key in ("runtime/data_dir", "runtime/log_dir", "runtime/artifact_dir"):
            if not str(values[key]).strip():
                errors[key] = "This directory field cannot be empty."
        if show_messages:
            for key, message in errors.items():
                self._set_validation_message(key, message)
        if mark_valid:
            for key in values.keys():
                if key not in errors:
                    self._validated_success_keys.add(key)
        for key in values.keys():
            if key in errors:
                self._validated_success_keys.discard(key)
                if not show_messages:
                    self._set_field_state(key, "error")
            elif self._field_changed_map.get(key):
                self._set_field_state(key, "changed")
            elif key in self._validated_success_keys:
                self._set_field_state(key, "valid")
            else:
                self._set_field_state(key, "idle")
        self.save_button.setEnabled((not errors) and not self._pending_path_retest_keys(values))
        return not errors

    def _on_test_adb(self) -> None:
        adb_value = self.adb_path_input.text().strip()
        if not self._is_adb_path_valid(adb_value):
            self._validated_success_keys.discard("runtime/adb_path")
            self._last_tested_path_values.pop("runtime/adb_path", None)
            self._set_validation_message(
                "runtime/adb_path",
                "ADB Path was not found. Choose a valid executable or command in PATH before testing.",
            )
            return
        try:
            result = subprocess.run(
                [adb_value, "version"],
                capture_output=True,
                text=True,
                timeout=8,
                check=True,
            )
        except Exception as exc:
            self._validated_success_keys.discard("runtime/adb_path")
            self._last_tested_path_values.pop("runtime/adb_path", None)
            self._set_validation_message("runtime/adb_path", f"ADB test failed: {exc}")
            return
        first_line = (result.stdout or result.stderr or "").strip().splitlines()
        version_line = first_line[0] if first_line else "ADB responded successfully."
        self._validated_success_keys.add("runtime/adb_path")
        self._last_tested_path_values["runtime/adb_path"] = adb_value
        self._set_validation_message("runtime/adb_path", f"ADB OK: {version_line}", state="success")

    def _on_validate_all(self) -> None:
        form_ok = self._validate_form(show_messages=True, mark_valid=True)
        path_ok = self._test_paths(show_messages=True)
        self.save_button.setEnabled(form_ok and path_ok and not self._pending_path_retest_keys(self.current_values()))
        if form_ok and path_ok:
            self.change_summary.setText("All settings and runtime paths look valid. Ready to save.")
        else:
            self.change_summary.setText("Validation found issues. Review the highlighted fields below.")

    def _test_paths(self, *, show_messages: bool) -> bool:
        values = self.current_values()
        results: dict[str, tuple[bool, str]] = {}
        adb_ok = self._is_adb_path_valid(str(values["runtime/adb_path"]))
        results["runtime/adb_path"] = (
            adb_ok,
            "ADB executable found." if adb_ok else "ADB Path was not found. Choose a valid executable or command in PATH.",
        )
        for key in ("runtime/data_dir", "runtime/log_dir", "runtime/artifact_dir"):
            raw_value = str(values[key]).strip()
            if not raw_value:
                results[key] = (False, "This directory field cannot be empty.")
            else:
                results[key] = self._test_directory_path(raw_value)

        all_ok = True
        for key, (ok, message) in results.items():
            if ok:
                self._validated_success_keys.add(key)
                self._last_tested_path_values[key] = str(values[key]).strip()
                if show_messages:
                    self._set_validation_message(key, message, state="success")
            else:
                self._validated_success_keys.discard(key)
                self._last_tested_path_values.pop(key, None)
                all_ok = False
                if show_messages:
                    self._set_validation_message(key, message, state="error")
                else:
                    self._set_field_state(key, "error")

        for key, (ok, _) in results.items():
            if ok:
                self._set_field_state(key, "changed" if self._field_changed_map.get(key) else "valid")
        return all_ok

    def _on_test_paths(self) -> None:
        form_ok = self._validate_form(show_messages=True, mark_valid=False)
        path_ok = self._test_paths(show_messages=True)
        self.save_button.setEnabled(form_ok and path_ok and not self._pending_path_retest_keys(self.current_values()))
        if form_ok and path_ok:
            self.change_summary.setText("ADB and runtime directories are ready to use.")
        else:
            self.change_summary.setText("Path checks found issues. Review the highlighted fields below.")

    def _set_field_state(self, field_key: str, state: str) -> None:
        label = self.field_state_labels.get(field_key)
        text_label = self.field_text_labels.get(field_key)
        field_widget = self._field_widgets.get(field_key)
        if label is None or text_label is None:
            return
        mapping = {
            "idle": {"color": "#8a8276", "tooltip": "No recent validation result."},
            "changed": {"color": "#b7791f", "tooltip": "This field has unsaved changes."},
            "valid": {"color": "#0f766e", "tooltip": "This field has been validated successfully."},
            "success": {"color": "#0f766e", "tooltip": "This field passed a live test successfully."},
            "error": {"color": "#b91c1c", "tooltip": "This field has a validation problem."},
        }
        spec = mapping.get(state, {"color": "#8a8276", "tooltip": "Field state is unknown."})
        color = spec["color"]
        icon = QPixmap(14, 14)
        icon.fill(Qt.transparent)
        painter = QPainter(icon)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(color))
        painter.drawEllipse(1, 1, 12, 12)
        pen = QPen(QColor("#ffffff"))
        pen.setWidth(2)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        painter.setPen(pen)
        if state in ("valid", "success"):
            painter.drawLine(4, 7, 6, 9)
            painter.drawLine(6, 9, 10, 4)
        elif state == "error":
            painter.drawLine(4, 4, 10, 10)
            painter.drawLine(10, 4, 4, 10)
        elif state == "changed":
            painter.drawLine(7, 4, 7, 10)
            painter.drawLine(4, 7, 7, 10)
            painter.drawLine(10, 7, 7, 10)
        else:
            painter.setPen(QPen(QColor("#ffffff"), 2))
            painter.drawPoint(7, 7)
        painter.end()
        label.setPixmap(icon)
        label.setToolTip(spec["tooltip"])
        text_label.setStyleSheet(f"color: {color}; font-weight: {'700' if state != 'idle' else '600'};")
        text_label.setToolTip(spec["tooltip"])
        if field_widget is not None:
            field_widget.setProperty("fieldState", state)
            field_widget.style().unpolish(field_widget)
            field_widget.style().polish(field_widget)
            for widget_type in (QLineEdit, QSpinBox, QCheckBox):
                for child in field_widget.findChildren(widget_type):
                    child.setProperty("fieldState", state)
                    child.style().unpolish(child)
                    child.style().polish(child)

    def _on_save(self) -> None:
        if not self._validate_form(show_messages=True):
            self.change_summary.setText("Please resolve the highlighted validation issues before saving.")
            return
        values = self.current_values()
        field_titles = {
            "runtime/adb_path": "ADB Path",
            "runtime/data_dir": "Data Dir",
            "runtime/log_dir": "Log Dir",
            "runtime/artifact_dir": "Artifact Dir",
        }
        pending_path_checks = [field_titles[key] for key in self._pending_path_retest_keys(values)]
        for key in self._pending_path_retest_keys(values):
                self._set_validation_message(
                    key,
                    "Run Test Paths again after editing this field before saving.",
                    state="error",
                )
        if pending_path_checks:
            self.change_summary.setText("Run Test Paths for the edited path fields before saving: " + ", ".join(pending_path_checks))
            self.save_button.setEnabled(False)
            return
        self.accept()

    def current_values(self) -> dict[str, object]:
        return {
            "executions/auto_refresh_seconds": self.auto_refresh_seconds_input.value(),
            "executions/recovery_interval_seconds": self.recovery_interval_seconds_input.value(),
            "executions/stale_timeout_seconds": self.stale_timeout_seconds_input.value(),
            "ui/focus_execution_tab_on_run": self.focus_execution_tab_checkbox.isChecked(),
            "ui/show_onboarding_on_startup": self.show_onboarding_checkbox.isChecked(),
            "window/default_width": self.default_window_width_input.value(),
            "window/default_height": self.default_window_height_input.value(),
            "runtime/app_name": self.app_name_input.text().strip(),
            "runtime/app_env": self.app_env_input.text().strip(),
            "runtime/adb_path": self.adb_path_input.text().strip(),
            "runtime/data_dir": self.data_dir_input.text().strip(),
            "runtime/log_dir": self.log_dir_input.text().strip(),
            "runtime/artifact_dir": self.artifact_dir_input.text().strip(),
        }

    def apply_values(self, values: dict[str, object]) -> None:
        self.auto_refresh_seconds_input.setValue(int(values.get("executions/auto_refresh_seconds", self.auto_refresh_seconds_input.value()) or self.auto_refresh_seconds_input.value()))
        self.recovery_interval_seconds_input.setValue(int(values.get("executions/recovery_interval_seconds", self.recovery_interval_seconds_input.value()) or self.recovery_interval_seconds_input.value()))
        self.stale_timeout_seconds_input.setValue(int(values.get("executions/stale_timeout_seconds", self.stale_timeout_seconds_input.value()) or self.stale_timeout_seconds_input.value()))
        self.focus_execution_tab_checkbox.setChecked(bool(values.get("ui/focus_execution_tab_on_run", self.focus_execution_tab_checkbox.isChecked())))
        self.show_onboarding_checkbox.setChecked(bool(values.get("ui/show_onboarding_on_startup", self.show_onboarding_checkbox.isChecked())))
        self.default_window_width_input.setValue(int(values.get("window/default_width", self.default_window_width_input.value()) or self.default_window_width_input.value()))
        self.default_window_height_input.setValue(int(values.get("window/default_height", self.default_window_height_input.value()) or self.default_window_height_input.value()))
        self.app_name_input.setText(str(values.get("runtime/app_name", self.app_name_input.text())))
        self.app_env_input.setText(str(values.get("runtime/app_env", self.app_env_input.text())))
        self.adb_path_input.setText(str(values.get("runtime/adb_path", self.adb_path_input.text())))
        self.data_dir_input.setText(str(values.get("runtime/data_dir", self.data_dir_input.text())))
        self.log_dir_input.setText(str(values.get("runtime/log_dir", self.log_dir_input.text())))
        self.artifact_dir_input.setText(str(values.get("runtime/artifact_dir", self.artifact_dir_input.text())))


class WelcomeDialog(QDialog):
    def __init__(self, parent: QWidget | None = None, *, show_on_startup: bool) -> None:
        super().__init__(parent)
        self.setWindowTitle("Welcome")
        self.resize(700, 520)
        self.setMinimumSize(640, 460)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        title = QLabel("Welcome to Android Automation Pro", self)
        title.setObjectName("titleLabel")

        subtitle = QLabel(
            "This desktop app runs Android workflows on a single machine with local ADB, SQLite, and a built-in execution dashboard.",
            self,
        )
        subtitle.setObjectName("mutedBodyLabel")
        subtitle.setWordWrap(True)

        steps_card = QFrame(self)
        steps_card.setObjectName("panelCard")
        steps_layout = QVBoxLayout(steps_card)
        steps_layout.setContentsMargins(14, 14, 14, 14)
        steps_layout.setSpacing(9)

        for index, text in enumerate(
            (
                "Refresh Devices first so the app can discover connected Android devices through ADB.",
                "Create or import a workflow, then add steps from presets such as launch_app, tap, input_text, and screenshot.",
                "Select a device and run the workflow. Follow progress, logs, step status, and artifacts from the Executions tab.",
            ),
            start=1,
        ):
            item = QLabel(f"{index}. {text}", self)
            item.setObjectName("mutedBodyLabel")
            item.setWordWrap(True)
            steps_layout.addWidget(item)

        helper_card = QFrame(self)
        helper_card.setObjectName("panelCard")
        helper_layout = QVBoxLayout(helper_card)
        helper_layout.setContentsMargins(14, 14, 14, 14)
        helper_layout.setSpacing(8)
        helper_title = QLabel("Useful shortcuts", self)
        helper_title.setObjectName("sectionLabel")
        helper_body = QLabel(
            "Ctrl+R refreshes devices, Ctrl+Shift+R refreshes executions, F5 runs the selected workflow, and Ctrl+Shift+N opens Add Step.",
            self,
        )
        helper_body.setObjectName("mutedBodyLabel")
        helper_body.setWordWrap(True)
        helper_layout.addWidget(helper_title)
        helper_layout.addWidget(helper_body)

        self.show_on_startup_checkbox = QCheckBox("Show this welcome guide on startup", self)
        self.show_on_startup_checkbox.setChecked(show_on_startup)

        actions = QHBoxLayout()
        self.go_devices_button = QPushButton("Open Devices", self)
        self.go_devices_button.clicked.connect(lambda: self.done(101))
        self.go_workflows_button = QPushButton("Open Workflows", self)
        self.go_workflows_button.clicked.connect(lambda: self.done(102))
        close_button = QPushButton("Close", self)
        close_button.setObjectName("primaryButton")
        close_button.clicked.connect(self.accept)
        actions.addWidget(self.go_devices_button)
        actions.addWidget(self.go_workflows_button)
        actions.addStretch(1)
        actions.addWidget(close_button)

        layout.addWidget(title)
        layout.addWidget(subtitle)
        layout.addWidget(steps_card)
        layout.addWidget(helper_card)
        layout.addWidget(self.show_on_startup_checkbox)
        layout.addLayout(actions)


class ExecutionCompareDialog(QDialog):
    def __init__(
        self,
        *,
        current_title: str,
        current_body: str,
        previous_title: str,
        previous_body: str,
        compare_summary: str,
        current_summary: str,
        previous_summary: str,
        current_artifact_path: str | None,
        previous_artifact_path: str | None,
        current_execution_id: int,
        previous_execution_id: int,
        pinned_previous: bool,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._compare_summary = compare_summary
        self._current_summary = current_summary
        self._previous_summary = previous_summary
        self._current_execution_id = current_execution_id
        self._previous_execution_id = previous_execution_id
        self._jump_requested = False
        self._navigate_direction: str | None = None
        self._open_previous_diagnostics_requested = False
        self._open_current_diagnostics_requested = False
        self._open_current_artifact_requested = False
        self._open_previous_artifact_requested = False
        self._pin_previous_requested = False
        self._unpin_previous_requested = False
        self._export_compare_report_requested = False
        self.setWindowTitle("Compare Failed Runs")
        self.resize(1120, 700)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        header = QLabel("Compare current execution with the previous failed run.", self)
        header.setStyleSheet("font-size: 14px; font-weight: 700;")
        layout.addWidget(header)

        diff_summary = QLabel(compare_summary.replace("\n", "<br>"), self)
        diff_summary.setWordWrap(True)
        diff_summary.setTextFormat(Qt.RichText)
        diff_summary.setObjectName("infoBox")
        diff_summary.setStyleSheet("padding: 6px 8px; border-radius: 6px;")
        layout.addWidget(diff_summary)

        content_row = QHBoxLayout()
        content_row.setSpacing(10)

        current_panel = QFrame(self)
        current_panel.setObjectName("panelCard")
        current_layout = QVBoxLayout(current_panel)
        current_layout.setContentsMargins(10, 10, 10, 10)
        current_layout.setSpacing(6)
        current_label = QLabel(current_title, current_panel)
        current_label.setStyleSheet("font-size: 13px; font-weight: 700;")
        current_text = QTextEdit(current_panel)
        current_text.setReadOnly(True)
        current_text.setHtml(current_body)
        current_layout.addWidget(current_label)
        current_layout.addWidget(current_text, 1)

        previous_panel = QFrame(self)
        previous_panel.setObjectName("panelCard")
        previous_layout = QVBoxLayout(previous_panel)
        previous_layout.setContentsMargins(10, 10, 10, 10)
        previous_layout.setSpacing(6)
        previous_label = QLabel(previous_title, previous_panel)
        previous_label.setStyleSheet("font-size: 13px; font-weight: 700;")
        previous_text = QTextEdit(previous_panel)
        previous_text.setReadOnly(True)
        previous_text.setHtml(previous_body)
        previous_layout.addWidget(previous_label)
        previous_layout.addWidget(previous_text, 1)

        content_row.addWidget(current_panel, 1)
        content_row.addWidget(previous_panel, 1)
        layout.addLayout(content_row, 1)

        artifact_row = QHBoxLayout()
        artifact_row.setSpacing(10)
        current_artifact_panel = QFrame(self)
        current_artifact_panel.setObjectName("panelCard")
        current_artifact_layout = QVBoxLayout(current_artifact_panel)
        current_artifact_layout.setContentsMargins(10, 10, 10, 10)
        current_artifact_layout.setSpacing(6)
        current_artifact_label = QLabel("Current latest artifact", current_artifact_panel)
        current_artifact_label.setStyleSheet("font-size: 12px; font-weight: 700;")
        current_artifact_preview = QLabel("No artifact preview", current_artifact_panel)
        current_artifact_preview.setAlignment(Qt.AlignCenter)
        current_artifact_preview.setMinimumHeight(180)
        current_artifact_preview.setObjectName("previewPanel")
        self._set_compare_artifact_preview(current_artifact_preview, current_artifact_path)
        current_artifact_layout.addWidget(current_artifact_label)
        current_artifact_layout.addWidget(current_artifact_preview, 1)

        previous_artifact_panel = QFrame(self)
        previous_artifact_panel.setObjectName("panelCard")
        previous_artifact_layout = QVBoxLayout(previous_artifact_panel)
        previous_artifact_layout.setContentsMargins(10, 10, 10, 10)
        previous_artifact_layout.setSpacing(6)
        previous_artifact_label = QLabel("Previous latest artifact", previous_artifact_panel)
        previous_artifact_label.setStyleSheet("font-size: 12px; font-weight: 700;")
        previous_artifact_preview = QLabel("No artifact preview", previous_artifact_panel)
        previous_artifact_preview.setAlignment(Qt.AlignCenter)
        previous_artifact_preview.setMinimumHeight(180)
        previous_artifact_preview.setObjectName("previewPanel")
        self._set_compare_artifact_preview(previous_artifact_preview, previous_artifact_path)
        previous_artifact_layout.addWidget(previous_artifact_label)
        previous_artifact_layout.addWidget(previous_artifact_preview, 1)

        artifact_row.addWidget(current_artifact_panel, 1)
        artifact_row.addWidget(previous_artifact_panel, 1)
        layout.addLayout(artifact_row, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.Close, self)
        copy_button = buttons.addButton("Copy Compare Summary", QDialogButtonBox.ActionRole)
        copy_button.clicked.connect(self._on_copy_compare_summary)
        copy_current_button = buttons.addButton("Copy Current", QDialogButtonBox.ActionRole)
        copy_current_button.clicked.connect(lambda: QApplication.clipboard().setText(self._current_summary))
        copy_previous_button = buttons.addButton("Copy Previous", QDialogButtonBox.ActionRole)
        copy_previous_button.clicked.connect(lambda: QApplication.clipboard().setText(self._previous_summary))
        export_compare_button = buttons.addButton("Export Compare Report", QDialogButtonBox.ActionRole)
        export_compare_button.clicked.connect(self._on_export_compare_report)
        open_current_diagnostics_button = buttons.addButton("Open Current Diagnostics", QDialogButtonBox.ActionRole)
        open_current_diagnostics_button.clicked.connect(self._on_open_current_diagnostics)
        pin_previous_button = buttons.addButton("Pin Previous Target", QDialogButtonBox.ActionRole)
        pin_previous_button.clicked.connect(self._on_pin_previous)
        unpin_previous_button = buttons.addButton("Unpin Compare Target", QDialogButtonBox.ActionRole)
        unpin_previous_button.clicked.connect(self._on_unpin_previous)
        unpin_previous_button.setEnabled(pinned_previous)
        open_previous_diagnostics_button = buttons.addButton("Open Previous Diagnostics", QDialogButtonBox.ActionRole)
        open_previous_diagnostics_button.clicked.connect(self._on_open_previous_diagnostics)
        open_current_artifact_button = buttons.addButton("Open Current Artifact", QDialogButtonBox.ActionRole)
        open_current_artifact_button.clicked.connect(self._on_open_current_artifact)
        open_current_artifact_button.setEnabled(bool(current_artifact_path))
        open_previous_artifact_button = buttons.addButton("Open Previous Artifact", QDialogButtonBox.ActionRole)
        open_previous_artifact_button.clicked.connect(self._on_open_previous_artifact)
        open_previous_artifact_button.setEnabled(bool(previous_artifact_path))
        previous_compare_button = buttons.addButton("Previous Failed", QDialogButtonBox.ActionRole)
        previous_compare_button.clicked.connect(lambda: self._on_navigate("older"))
        next_compare_button = buttons.addButton("Next Failed", QDialogButtonBox.ActionRole)
        next_compare_button.clicked.connect(lambda: self._on_navigate("newer"))
        jump_button = buttons.addButton("Jump to Previous Run", QDialogButtonBox.ActionRole)
        jump_button.clicked.connect(self._on_jump_to_previous)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_copy_compare_summary(self) -> None:
        QApplication.clipboard().setText(self._compare_summary)

    def _on_jump_to_previous(self) -> None:
        self._jump_requested = True
        self.accept()

    def _on_open_previous_diagnostics(self) -> None:
        self._open_previous_diagnostics_requested = True
        self.accept()

    def _on_navigate(self, direction: str) -> None:
        self._navigate_direction = direction
        self.accept()

    def _on_pin_previous(self) -> None:
        self._pin_previous_requested = True
        self.accept()

    def _on_unpin_previous(self) -> None:
        self._unpin_previous_requested = True
        self.accept()

    def _set_compare_artifact_preview(self, label: QLabel, file_path: str | None) -> None:
        if not file_path:
            label.setText("No artifact preview")
            return
        path = Path(file_path)
        if not path.exists() or path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".bmp", ".gif"}:
            label.setText(path.name if path.name else "No image artifact")
            return
        pixmap = QPixmap(str(path))
        if pixmap.isNull():
            label.setText("Unable to load artifact preview")
            return
        label.setPixmap(pixmap.scaled(360, 220, Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def _on_open_current_diagnostics(self) -> None:
        self._open_current_diagnostics_requested = True
        self.accept()

    def _on_open_current_artifact(self) -> None:
        self._open_current_artifact_requested = True
        self.accept()

    def _on_open_previous_artifact(self) -> None:
        self._open_previous_artifact_requested = True
        self.accept()

    def _on_export_compare_report(self) -> None:
        self._export_compare_report_requested = True
        self.accept()


class MainWindow(QMainWindow):
    def __init__(
        self,
        *,
        config: AppConfig,
        db_runtime: DatabaseRuntime,
        log_file: Path,
    ) -> None:
        super().__init__()
        self.config = config
        self.default_runtime_settings = {
            "app_name": config.app_name,
            "app_env": config.app_env,
            "adb_path": config.adb_path,
            "data_dir": str(config.data_dir.relative_to(config.project_root)),
            "log_dir": str(config.log_dir.relative_to(config.project_root)),
            "artifact_dir": str(config.artifact_dir.relative_to(config.project_root)),
            "window_width": 1600,
            "window_height": 900,
            "auto_refresh_seconds": 2,
            "recovery_interval_seconds": 30,
            "stale_timeout_seconds": 90,
            "focus_execution_tab": True,
            "show_onboarding": True,
        }
        self.db_runtime = db_runtime
        self.log_file = log_file
        self.device_service = DeviceService(config, db_runtime)
        self.workflow_service = WorkflowService(db_runtime)
        self.execution_service = ExecutionService(config, db_runtime)
        self.settings = SettingsService(db_runtime)
        self.selected_workflow_id: int | None = None
        self.selected_step_id: int | None = None
        self.workflow_cache: list[Workflow] = []
        self.execution_cache: list[ExecutionListItem] = []
        self.execution_step_run_cache: list[ExecutionStepRunItem] = []
        self.execution_log_cache: list[ExecutionLogItem] = []
        self.execution_artifact_cache: list[ArtifactItem] = []
        self.selected_execution_id: int | None = None
        self.session_recovery_stats = {
            "recovered": 0,
            "cancelled": 0,
            "stale_seen": 0,
            "last_scan": None,
        }
        self.pinned_compare_target_id: int | None = None
        self.current_step_graph_steps: list[WorkflowStep] = []
        self.current_graph_layout_overrides: dict[str, dict[str, float]] = {}
        self.graph_edit_undo_stack: list[dict[str, object]] = []
        self.graph_edit_redo_stack: list[dict[str, object]] = []
        self.execution_auto_refresh_enabled = True
        self.execution_focus_on_run = True
        self.show_onboarding_on_startup = True
        self._execution_preset_syncing = False
        self.active_runtime_thread: QThread | None = None
        self.active_runtime_worker: BackgroundTaskWorker | None = None
        self.active_runtime_success_handler = None
        self.active_runtime_error_label = ""
        self.active_runtime_label = ""
        self.execution_auto_refresh_timer = QTimer(self)
        self.execution_auto_refresh_timer.setInterval(2000)
        self.execution_auto_refresh_timer.timeout.connect(self._on_execution_auto_refresh_tick)
        self.execution_recovery_timer = QTimer(self)
        self.execution_recovery_timer.setInterval(30000)
        self.execution_recovery_timer.timeout.connect(self._on_execution_recovery_tick)
        self.setWindowTitle(config.app_name)
        self.default_window_width = 1600
        self.default_window_height = 900
        self.resize(self.default_window_width, self.default_window_height)
        self.setMinimumSize(1440, 840)

        self._load_preferences()
        self._build_menu()
        self._build_toolbar()
        self._build_content()
        self._build_statusbar()
        self._set_runtime_banner("No active run", state="Idle", progress_value=0)
        QTimer.singleShot(0, self._apply_initial_layout_defaults)
        self._load_initial_devices()
        self._load_workflows()
        self._load_executions()
        self._run_execution_recovery_scan(notify=False)
        self._update_execution_auto_refresh_button()
        self._sync_execution_auto_refresh_timer()
        self.execution_recovery_timer.start()
        QTimer.singleShot(0, self._restore_ui_state)
        QTimer.singleShot(0, self._maybe_show_welcome_dialog)

    def _build_menu(self) -> None:
        file_menu = self.menuBar().addMenu("File")
        self.refresh_devices_action = QAction("Refresh Devices", self)
        self.refresh_devices_action.setShortcut("Ctrl+R")
        self.refresh_devices_action.triggered.connect(self._on_refresh_devices)
        file_menu.addAction(self.refresh_devices_action)

        self.refresh_executions_action = QAction("Refresh Executions", self)
        self.refresh_executions_action.setShortcut("Ctrl+Shift+R")
        self.refresh_executions_action.triggered.connect(self._on_refresh_executions)
        file_menu.addAction(self.refresh_executions_action)

        self.run_workflow_action = QAction("Run Selected Workflow", self)
        self.run_workflow_action.setShortcut("F5")
        self.run_workflow_action.triggered.connect(self._on_run_workflow)
        file_menu.addAction(self.run_workflow_action)

        file_menu.addSeparator()
        settings_action = QAction("Settings", self)
        settings_action.triggered.connect(self._show_settings_dialog)
        file_menu.addAction(settings_action)

        file_menu.addSeparator()
        exit_action = QAction("Exit", self)
        exit_action.setShortcut("Ctrl+Q")
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

        edit_menu = self.menuBar().addMenu("Edit")
        create_workflow_action = QAction("Create Workflow", self)
        create_workflow_action.setShortcut("Ctrl+N")
        create_workflow_action.triggered.connect(self._on_create_workflow)
        edit_menu.addAction(create_workflow_action)

        edit_workflow_action = QAction("Edit Selected Workflow", self)
        edit_workflow_action.setShortcut("Ctrl+E")
        edit_workflow_action.triggered.connect(self._on_update_workflow)
        edit_menu.addAction(edit_workflow_action)

        add_step_action = QAction("Add Step", self)
        add_step_action.setShortcut("Ctrl+Shift+N")
        add_step_action.triggered.connect(self._on_add_step)
        edit_menu.addAction(add_step_action)

        edit_menu.addSeparator()
        self.undo_graph_action = QAction("Undo Graph Edit", self)
        self.undo_graph_action.setShortcut("Ctrl+Z")
        self.undo_graph_action.triggered.connect(self._on_undo_graph_edit)
        edit_menu.addAction(self.undo_graph_action)

        self.redo_graph_action = QAction("Redo Graph Edit", self)
        self.redo_graph_action.setShortcut("Ctrl+Y")
        self.redo_graph_action.triggered.connect(self._on_redo_graph_edit)
        edit_menu.addAction(self.redo_graph_action)

        self.delete_graph_connection_action = QAction("Delete Graph Connection", self)
        self.delete_graph_connection_action.setShortcut("Del")
        self.delete_graph_connection_action.triggered.connect(self._on_delete_selected_graph_connection)
        edit_menu.addAction(self.delete_graph_connection_action)

        self.copy_error_summary_action = QAction("Copy Error Summary", self)
        self.copy_error_summary_action.setShortcut("Ctrl+Shift+C")
        self.copy_error_summary_action.triggered.connect(self._on_copy_error_summary)
        edit_menu.addAction(self.copy_error_summary_action)

        self.copy_diagnostics_path_action = QAction("Copy Diagnostics Path", self)
        self.copy_diagnostics_path_action.setShortcut("Ctrl+Shift+P")
        self.copy_diagnostics_path_action.triggered.connect(self._on_copy_diagnostics_path)
        edit_menu.addAction(self.copy_diagnostics_path_action)

        self.copy_full_diagnostics_action = QAction("Copy Full Diagnostics JSON", self)
        self.copy_full_diagnostics_action.setShortcut("Ctrl+Shift+J")
        self.copy_full_diagnostics_action.triggered.connect(self._on_copy_full_diagnostics_json)
        edit_menu.addAction(self.copy_full_diagnostics_action)

        self.open_latest_diagnostics_action = QAction("Open Latest Diagnostics JSON", self)
        self.open_latest_diagnostics_action.setShortcut("Ctrl+Shift+O")
        self.open_latest_diagnostics_action.triggered.connect(self._on_open_latest_diagnostics_json)
        edit_menu.addAction(self.open_latest_diagnostics_action)

        help_menu = self.menuBar().addMenu("Help")
        quick_start_action = QAction("Quick Start", self)
        quick_start_action.triggered.connect(self._show_welcome_dialog)
        help_menu.addAction(quick_start_action)
        about_action = QAction("About", self)
        about_action.triggered.connect(self._show_about)
        help_menu.addAction(about_action)

    def _build_toolbar(self) -> None:
        toolbar = QToolBar("Main Toolbar", self)
        toolbar.setMovable(False)
        self.addToolBar(toolbar)

        toolbar.addAction(self.refresh_devices_action)
        toolbar.addAction(self.refresh_executions_action)
        toolbar.addAction(self.run_workflow_action)

        settings_action = QAction("Settings", self)
        settings_action.triggered.connect(self._show_settings_dialog)
        toolbar.addAction(settings_action)

    def _build_content(self) -> None:
        container = QWidget(self)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(6)

        header_card = QFrame(container)
        header_card.setObjectName("heroCard")
        header_layout = QHBoxLayout(header_card)
        header_layout.setContentsMargins(14, 10, 14, 10)
        header_layout.setSpacing(10)

        title_stack = QVBoxLayout()
        title_stack.setSpacing(3)

        self.app_title_label = QLabel(self.config.app_name, header_card)
        self.app_title_label.setObjectName("titleLabel")
        self.app_title_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)

        subtitle = QLabel(
            "Single-machine Android automation with local ADB, workflow editing, and run inspection.",
            header_card,
        )
        subtitle.setObjectName("mutedLabel")
        subtitle.setWordWrap(False)

        meta_row = QHBoxLayout()
        meta_row.setSpacing(6)
        self.env_chip = QLabel(f"Environment: {self.config.app_env}", header_card)
        self.env_chip.setObjectName("chipLabel")
        self.db_chip = QLabel(f"Database: {Path(self.db_runtime.path).name}", header_card)
        self.db_chip.setObjectName("chipLabel")
        self.adb_chip = QLabel(f"ADB: {Path(self.config.adb_path).name}", header_card)
        self.adb_chip.setObjectName("chipLabel")
        meta_row.addWidget(self.env_chip)
        meta_row.addWidget(self.db_chip)
        meta_row.addWidget(self.adb_chip)
        meta_row.addStretch(1)

        runtime_row = QHBoxLayout()
        runtime_row.setSpacing(6)
        self.runtime_state_chip = QLabel("Idle", header_card)
        self.runtime_state_chip.setObjectName("statusBadge")
        self.runtime_progress_label = QLabel("No active run", header_card)
        self.runtime_progress_label.setObjectName("mutedBodyLabel")
        self.runtime_progress_bar = QProgressBar(header_card)
        self.runtime_progress_bar.setTextVisible(False)
        self.runtime_progress_bar.setRange(0, 100)
        self.runtime_progress_bar.setValue(0)
        self.runtime_progress_bar.setFixedWidth(180)
        runtime_row.addWidget(self.runtime_state_chip)
        runtime_row.addWidget(self.runtime_progress_label, 1)
        runtime_row.addWidget(self.runtime_progress_bar)

        title_stack.addWidget(self.app_title_label)
        title_stack.addWidget(subtitle)
        title_stack.addLayout(meta_row)
        title_stack.addLayout(runtime_row)

        self.quick_refresh_devices_button = QPushButton("", header_card)
        self.quick_refresh_devices_button.setIcon(self.style().standardIcon(QStyle.SP_ComputerIcon))
        self.quick_refresh_devices_button.setIconSize(QSize(12, 12))
        self.quick_refresh_devices_button.clicked.connect(self._on_refresh_devices)
        self.quick_refresh_devices_button.setToolTip("Refresh connected devices from ADB. Shortcut: Ctrl+R")
        self.quick_refresh_devices_button.setStyleSheet("min-height: 20px; min-width: 20px; padding: 1px; border-radius: 5px;")
        self.quick_refresh_executions_button = QPushButton("", header_card)
        self.quick_refresh_executions_button.setIcon(self.style().standardIcon(QStyle.SP_BrowserReload))
        self.quick_refresh_executions_button.setIconSize(QSize(12, 12))
        self.quick_refresh_executions_button.clicked.connect(self._on_refresh_executions)
        self.quick_refresh_executions_button.setToolTip("Reload executions from the local database. Shortcut: Ctrl+Shift+R")
        self.quick_refresh_executions_button.setStyleSheet("min-height: 20px; min-width: 20px; padding: 1px; border-radius: 5px;")
        self.quick_run_button = QPushButton("", header_card)
        self.quick_run_button.setIcon(self.style().standardIcon(QStyle.SP_MediaPlay))
        self.quick_run_button.setIconSize(QSize(12, 12))
        self.quick_run_button.setObjectName("primaryButton")
        self.quick_run_button.clicked.connect(self._on_run_workflow)
        self.quick_run_button.setToolTip("Run the currently selected workflow on the selected device. Shortcut: F5")
        self.quick_run_button.setStyleSheet("min-height: 20px; min-width: 20px; padding: 1px; border-radius: 5px;")

        header_layout.addLayout(title_stack, 1)

        quick_actions_card = QWidget(container)
        quick_actions_layout = QHBoxLayout(quick_actions_card)
        quick_actions_layout.setContentsMargins(0, 2, 0, 0)
        quick_actions_layout.setSpacing(2)
        quick_actions_layout.addStretch(1)
        quick_actions_layout.addWidget(self.quick_refresh_devices_button)
        quick_actions_layout.addWidget(self.quick_refresh_executions_button)
        quick_actions_layout.addWidget(self.quick_run_button)

        self.tabs = QTabWidget(container)
        self.tabs.setDocumentMode(True)
        self.tabs.setTabPosition(QTabWidget.North)

        self.devices_tab = self._build_devices_tab()
        self.workflow_tab = self._build_workflow_tab()
        self.executions_tab = self._build_executions_tab()
        self.log_tab = self._build_log_tab()

        self.tabs.addTab(self.devices_tab, "Devices")
        self.tabs.addTab(self.workflow_tab, "Workflow Studio")
        self.tabs.addTab(self.executions_tab, "Executions")
        self.tabs.addTab(self.log_tab, "Activity Log")
        self.tabs.currentChanged.connect(self._on_tab_changed)

        layout.addWidget(header_card)
        layout.addWidget(quick_actions_card)
        layout.addWidget(self.tabs, 1)

        self.setCentralWidget(container)
        self.setStyleSheet(self._stylesheet())

    def _build_devices_tab(self) -> QWidget:
        tab = QWidget(self)
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(9)

        header_row = QHBoxLayout()
        dashboard_label = QLabel("Device Dashboard", tab)
        dashboard_label.setObjectName("sectionLabel")
        self.refresh_devices_button = QPushButton("Refresh Devices", tab)
        self.refresh_devices_button.clicked.connect(self._on_refresh_devices)
        self.refresh_devices_button.setToolTip("Refresh the device inventory from ADB.")
        header_row.addWidget(dashboard_label)
        header_row.addStretch(1)
        header_row.addWidget(self.refresh_devices_button)

        self.device_summary = QLabel("Devices: loading from local database...", tab)
        self.device_summary.setWordWrap(True)
        self.device_summary.setObjectName("infoBox")

        self.device_table = QTableWidget(tab)
        self.device_table.setColumnCount(5)
        self.device_table.setHorizontalHeaderLabels(
            ["Serial", "Name", "Status", "Last Seen", "Current Execution"]
        )
        self.device_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.device_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.device_table.setSelectionMode(QTableWidget.SingleSelection)
        self.device_table.setAlternatingRowColors(True)
        self.device_table.verticalHeader().setVisible(False)
        device_header = self.device_table.horizontalHeader()
        device_header.setSectionResizeMode(0, QHeaderView.Stretch)
        device_header.setSectionResizeMode(1, QHeaderView.Stretch)
        device_header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        device_header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        device_header.setSectionResizeMode(4, QHeaderView.ResizeToContents)

        layout.addLayout(header_row)
        layout.addWidget(self.device_summary)
        layout.addWidget(self.device_table, 1)
        return tab

    def _build_workflow_tab(self) -> QWidget:
        tab = QWidget(self)
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(9)

        workflow_header = QHBoxLayout()
        workflow_label = QLabel("Workflow Studio", tab)
        workflow_label.setObjectName("sectionLabel")
        run_workflow_button = QPushButton("Run Selected Workflow", tab)
        run_workflow_button.clicked.connect(self._on_run_workflow)
        workflow_header.addWidget(workflow_label)
        workflow_header.addStretch(1)
        workflow_header.addWidget(run_workflow_button)

        splitter = QSplitter(Qt.Horizontal, tab)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(10)

        left_host = QWidget(splitter)
        left_layout = QVBoxLayout(left_host)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(9)

        left_splitter = QSplitter(Qt.Horizontal, left_host)
        left_splitter.setChildrenCollapsible(False)
        left_splitter.setHandleWidth(10)
        workflow_panel = self._build_workflow_panel(left_splitter)
        library_panel = self._build_workflow_library_panel(left_splitter)
        left_splitter.addWidget(workflow_panel)
        left_splitter.addWidget(library_panel)
        left_layout.addWidget(left_splitter, 1)

        step_panel = self._build_step_panel(splitter)

        splitter.addWidget(left_host)
        splitter.addWidget(step_panel)
        self.workflow_splitter = splitter
        self.workflow_left_splitter = left_splitter

        layout.addLayout(workflow_header)
        layout.addWidget(splitter, 1)
        return tab

    def _build_workflow_library_panel(self, parent: QWidget) -> QWidget:
        panel = QFrame(parent)
        panel.setObjectName("panelCard")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        library_label = QLabel("Workflow Library", panel)
        library_label.setObjectName("sectionLabel")

        self.workflow_summary = QLabel("0 workflows", panel)
        self.workflow_summary.setObjectName("infoBox")
        self.workflow_summary.setWordWrap(False)
        self.workflow_summary.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.workflow_summary.setStyleSheet(
            "padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 600;"
        )

        self.workflow_search_input = QLineEdit(panel)
        self.workflow_search_input.setPlaceholderText("Search workflows by name or description...")
        self.workflow_search_input.textChanged.connect(self._apply_workflow_filters)
        self.workflow_search_input.setToolTip("Filter workflows by name or description.")

        self.workflow_table = QTableWidget(panel)
        self.workflow_table.setColumnCount(5)
        self.workflow_table.setHorizontalHeaderLabels(["ID", "Name", "Version", "Steps", "Description"])
        self.workflow_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.workflow_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.workflow_table.setSelectionMode(QTableWidget.SingleSelection)
        self.workflow_table.setAlternatingRowColors(True)
        self.workflow_table.verticalHeader().setVisible(False)
        self.workflow_table.verticalHeader().setDefaultSectionSize(26)
        self.workflow_table.verticalHeader().setMinimumSectionSize(24)
        self.workflow_table.itemSelectionChanged.connect(self._on_workflow_selection_changed)
        self.workflow_table.itemDoubleClicked.connect(lambda _item: self._on_update_workflow())
        self.workflow_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.workflow_table.customContextMenuRequested.connect(self._show_workflow_context_menu)
        self.workflow_table.setItemDelegateForColumn(2, ChipDelegate(self.workflow_table))
        self.workflow_table.setItemDelegateForColumn(3, ChipDelegate(self.workflow_table))
        workflow_header = self.workflow_table.horizontalHeader()
        workflow_header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        workflow_header.setSectionResizeMode(1, QHeaderView.Stretch)
        workflow_header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        workflow_header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        workflow_header.setSectionResizeMode(4, QHeaderView.Stretch)

        summary_row = QHBoxLayout()
        summary_row.setContentsMargins(0, 0, 0, 0)
        summary_row.setSpacing(6)
        summary_row.addWidget(library_label)
        summary_row.addWidget(self.workflow_summary, 0, Qt.AlignLeft | Qt.AlignVCenter)
        summary_row.addStretch(1)

        layout.addLayout(summary_row)
        layout.addWidget(self.workflow_search_input)
        layout.addWidget(self.workflow_table, 1)
        panel.setMinimumWidth(340)
        return panel

    def _build_workflow_panel(self, parent: QWidget) -> QWidget:
        panel = QFrame(parent)
        panel.setObjectName("panelCard")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        workflow_label = QLabel("Workflow Details", panel)
        workflow_label.setObjectName("sectionLabel")
        layout.addWidget(workflow_label)

        self.workflow_detail_card = QFrame(panel)
        self.workflow_detail_card.setObjectName("summaryCard")
        detail_layout = QVBoxLayout(self.workflow_detail_card)
        detail_layout.setContentsMargins(8, 8, 8, 8)
        detail_layout.setSpacing(4)

        self.workflow_detail_title = QLabel("No workflow selected", self.workflow_detail_card)
        self.workflow_detail_title.setObjectName("summaryTitle")
        self.workflow_detail_title.setStyleSheet("font-size: 15px; font-weight: 700;")
        self.workflow_detail_meta = QLabel("Choose a workflow from the library or create a new one.", self.workflow_detail_card)
        self.workflow_detail_meta.setObjectName("summaryMeta")
        self.workflow_detail_meta.setStyleSheet("font-size: 11px;")
        self.workflow_detail_meta.setWordWrap(True)
        badge_row = QHBoxLayout()
        badge_row.setSpacing(6)
        self.workflow_version_badge = QLabel("Version -", self.workflow_detail_card)
        self.workflow_version_badge.setObjectName("metricBadge")
        self.workflow_version_badge.setStyleSheet("padding: 2px 7px; font-size: 10px;")
        self.workflow_steps_badge = QLabel("0 Steps", self.workflow_detail_card)
        self.workflow_steps_badge.setProperty("badgeLevel", "idle")
        self.workflow_steps_badge.setStyleSheet("")
        self.workflow_steps_badge.setObjectName("metricBadge")
        self.workflow_steps_badge.setStyleSheet("padding: 2px 7px; font-size: 10px;")
        badge_row.addWidget(self.workflow_version_badge)
        badge_row.addWidget(self.workflow_steps_badge)
        badge_row.addStretch(1)
        self.workflow_detail_description = QLabel(
            "Selected workflow information will appear here, including version, step count, and description.",
            self.workflow_detail_card,
        )
        self.workflow_detail_description.setObjectName("summaryDescription")
        self.workflow_detail_description.setStyleSheet("font-size: 11px;")
        self.workflow_detail_description.setWordWrap(True)

        detail_action_row = QHBoxLayout()
        detail_action_row.setSpacing(6)
        self.workflow_card_edit_button = QPushButton("✎ Edit", self.workflow_detail_card)
        self.workflow_card_edit_button.clicked.connect(self._on_update_workflow)
        self.workflow_card_edit_button.setToolTip("Edit the selected workflow. Shortcut: Ctrl+E")
        self.workflow_card_run_button = QPushButton("⧉ Duplicate", self.workflow_detail_card)
        self.workflow_card_run_button_duplicate = self.workflow_card_run_button
        self.workflow_card_run_button_duplicate.clicked.connect(self._on_duplicate_workflow)
        self.workflow_card_run_button_duplicate.setToolTip("Create a copy of the selected workflow.")
        self.workflow_card_run_primary_button = QPushButton("▶ Run", self.workflow_detail_card)
        self.workflow_card_run_primary_button.clicked.connect(self._on_run_workflow)
        self.workflow_card_run_primary_button.setToolTip("Run the selected workflow. Shortcut: F5")
        for button in (
            self.workflow_card_edit_button,
            self.workflow_card_run_button_duplicate,
        ):
            button.setObjectName("compactActionButton")
            button.setStyleSheet("min-height: 26px; padding: 4px 8px; border-radius: 7px;")
            button.setEnabled(False)
        self.workflow_card_run_primary_button.setObjectName("primaryActionButton")
        self.workflow_card_run_primary_button.setStyleSheet("min-height: 26px; padding: 4px 10px; border-radius: 7px;")
        self.workflow_card_run_primary_button.setEnabled(False)
        detail_action_row.addWidget(self.workflow_card_edit_button)
        detail_action_row.addWidget(self.workflow_card_run_button_duplicate)
        detail_action_row.addWidget(self.workflow_card_run_primary_button)
        detail_action_row.addStretch(1)

        detail_layout.addWidget(self.workflow_detail_title)
        detail_layout.addWidget(self.workflow_detail_meta)
        detail_layout.addLayout(badge_row)
        detail_layout.addWidget(self.workflow_detail_description)
        detail_layout.addLayout(detail_action_row)

        self.workflow_empty_actions = QWidget(self.workflow_detail_card)
        workflow_empty_actions_row = QHBoxLayout(self.workflow_empty_actions)
        workflow_empty_actions_row.setContentsMargins(0, 0, 0, 0)
        workflow_empty_actions_row.setSpacing(6)
        self.workflow_empty_create_button = QPushButton("Create Workflow", self.workflow_empty_actions)
        self.workflow_empty_create_button.setObjectName("compactActionButton")
        self.workflow_empty_create_button.clicked.connect(self._on_create_workflow)
        self.workflow_empty_import_button = QPushButton("Import Workflow", self.workflow_empty_actions)
        self.workflow_empty_import_button.setObjectName("compactActionButton")
        self.workflow_empty_import_button.clicked.connect(self._on_import_workflow)
        self.workflow_empty_create_button.setStyleSheet("min-height: 26px; padding: 4px 8px; border-radius: 6px;")
        self.workflow_empty_import_button.setStyleSheet("min-height: 26px; padding: 4px 8px; border-radius: 6px;")
        workflow_empty_actions_row.addWidget(self.workflow_empty_create_button)
        workflow_empty_actions_row.addWidget(self.workflow_empty_import_button)
        workflow_empty_actions_row.addStretch(1)
        detail_layout.addWidget(self.workflow_empty_actions)

        helper_hint = QLabel(
            "Use the actions below to create, edit, duplicate, export, import, or clear the current workflow selection.",
            panel,
        )
        helper_hint.setObjectName("mutedBodyLabel")
        helper_hint.setWordWrap(True)

        button_grid_widget = QWidget(panel)
        button_row = QGridLayout(button_grid_widget)
        button_row.setContentsMargins(0, 0, 0, 0)
        button_row.setHorizontalSpacing(6)
        button_row.setVerticalSpacing(6)
        self.create_workflow_button = QPushButton("Create Workflow", panel)
        self.create_workflow_button.clicked.connect(self._on_create_workflow)
        self.update_workflow_button = QPushButton("Edit Selected", panel)
        self.update_workflow_button.clicked.connect(self._on_update_workflow)
        self.delete_workflow_button = QPushButton("Delete Selected", panel)
        self.delete_workflow_button.clicked.connect(self._on_delete_workflow)
        self.duplicate_workflow_button = QPushButton("Duplicate Workflow", panel)
        self.duplicate_workflow_button.clicked.connect(self._on_duplicate_workflow)
        self.export_workflow_button = QPushButton("Export Workflow", panel)
        self.export_workflow_button.clicked.connect(self._on_export_workflow)
        self.import_workflow_button = QPushButton("Import Workflow", panel)
        self.import_workflow_button.clicked.connect(self._on_import_workflow)
        self.clear_workflow_button = QPushButton("Clear Selection", panel)
        self.clear_workflow_button.clicked.connect(self._clear_workflow_form)
        for button in (
            self.create_workflow_button,
            self.update_workflow_button,
            self.delete_workflow_button,
            self.duplicate_workflow_button,
            self.export_workflow_button,
            self.import_workflow_button,
            self.clear_workflow_button,
        ):
            button.setStyleSheet("min-height: 26px; padding: 4px 8px; border-radius: 6px;")

        button_row.addWidget(self.create_workflow_button, 0, 0)
        button_row.addWidget(self.update_workflow_button, 0, 1)
        button_row.addWidget(self.delete_workflow_button, 0, 2)
        button_row.addWidget(self.duplicate_workflow_button, 1, 0)
        button_row.addWidget(self.export_workflow_button, 1, 1)
        button_row.addWidget(self.import_workflow_button, 1, 2)
        button_row.addWidget(self.clear_workflow_button, 2, 0, 1, 3)

        layout.addWidget(self.workflow_detail_card)
        layout.addWidget(helper_hint)
        layout.addWidget(button_grid_widget)
        layout.addStretch(1)
        panel.setMinimumWidth(340)
        return panel

    def _build_step_panel(self, parent: QWidget) -> QWidget:
        panel = QFrame(parent)
        panel.setObjectName("panelCard")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        header_row = QHBoxLayout()
        header_row.setSpacing(6)

        step_label = QLabel("Step Editor", panel)
        step_label.setObjectName("sectionLabel")

        self.add_step_button = QPushButton("Add Step", panel)
        self.add_step_button.clicked.connect(self._on_add_step)
        self.add_step_button.setToolTip("Add a step to the active workflow. Shortcut: Ctrl+Shift+N")
        self.edit_step_button = QPushButton("Edit Selected Step", panel)
        self.edit_step_button.clicked.connect(self._on_update_step)
        self.edit_step_button.setToolTip("Edit the selected step.")
        self.run_selected_step_button = QPushButton("Run Selected Step", panel)
        self.run_selected_step_button.clicked.connect(self._on_run_selected_step)
        self.run_selected_step_button.setToolTip("Run only the selected step on the selected device.")
        for button in (
            self.add_step_button,
            self.edit_step_button,
            self.run_selected_step_button,
        ):
            button.setStyleSheet("min-height: 26px; padding: 4px 8px; border-radius: 6px;")

        header_row.addWidget(step_label)
        header_row.addStretch(1)
        header_row.addWidget(self.add_step_button)
        header_row.addWidget(self.edit_step_button)
        header_row.addWidget(self.run_selected_step_button)

        action_widget = QWidget(panel)
        action_grid = QGridLayout(action_widget)
        action_grid.setContentsMargins(0, 0, 0, 0)
        action_grid.setHorizontalSpacing(6)
        action_grid.setVerticalSpacing(6)
        self.delete_step_button = QPushButton("Delete Selected Step", panel)
        self.delete_step_button.clicked.connect(self._on_delete_step)
        self.move_step_up_button = QPushButton("Move Up", panel)
        self.move_step_up_button.clicked.connect(lambda: self._move_selected_step("up"))
        self.move_step_down_button = QPushButton("Move Down", panel)
        self.move_step_down_button.clicked.connect(lambda: self._move_selected_step("down"))
        for button in (
            self.delete_step_button,
            self.move_step_up_button,
            self.move_step_down_button,
        ):
            button.setStyleSheet("min-height: 26px; padding: 4px 8px; border-radius: 6px;")
        action_grid.addWidget(self.move_step_up_button, 0, 0)
        action_grid.addWidget(self.move_step_down_button, 0, 1)
        action_grid.addWidget(self.delete_step_button, 0, 2)

        self.step_summary = QLabel("0 steps", panel)
        self.step_summary.setObjectName("infoBox")
        self.step_summary.setWordWrap(False)
        self.step_summary.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.step_summary.setStyleSheet(
            "padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 600;"
        )

        header_row.insertWidget(1, self.step_summary, 0, Qt.AlignLeft | Qt.AlignVCenter)

        helper_hint = QLabel(
            "Use Add Step to open a popup form. Flow hints show run_if, branch, goto, and explicit next targets at a glance.",
            panel,
        )
        helper_hint.setObjectName("mutedBodyLabel")
        helper_hint.setWordWrap(True)

        graph_row = QHBoxLayout()
        graph_row.setContentsMargins(0, 0, 0, 0)
        graph_row.setSpacing(6)
        graph_label = QLabel("Mini Graph", panel)
        graph_label.setObjectName("sectionLabel")
        graph_label.setStyleSheet("font-size: 11px;")
        self.step_graph_link_mode = QComboBox(panel)
        self.step_graph_link_mode.addItems(
            [
                "Next On Success",
                "Next On Failure",
                "Next On Skip",
                "Branch True",
                "Branch False",
                "Goto Target",
            ]
        )
        self.step_graph_link_mode.setToolTip("Choose which flow target will be updated when you drag from one node to another.")
        self.graph_undo_button = QPushButton("Undo", panel)
        self.graph_undo_button.clicked.connect(self._on_undo_graph_edit)
        self.graph_undo_button.setToolTip("Undo the latest graph reconnect or auto-branch edit. Shortcut: Ctrl+Z")
        self.graph_redo_button = QPushButton("Redo", panel)
        self.graph_redo_button.clicked.connect(self._on_redo_graph_edit)
        self.graph_redo_button.setToolTip("Redo the latest undone graph edit. Shortcut: Ctrl+Y")
        self.graph_fit_button = QPushButton("Fit", panel)
        self.graph_fit_button.clicked.connect(self._fit_step_graph_view)
        self.graph_fit_button.setToolTip("Fit the full graph into view. Double-click the graph to fit. Ctrl + mouse wheel to zoom, middle-drag to pan.")
        self.graph_reset_button = QPushButton("Reset Target", panel)
        self.graph_reset_button.clicked.connect(self._on_reset_selected_graph_target)
        self.graph_reset_button.setToolTip("Clear the selected flow target on the currently selected step using the active graph link mode.")
        self.graph_branch_wizard_button = QPushButton("Branch Wizard", panel)
        self.graph_branch_wizard_button.clicked.connect(self._on_branch_wizard_for_selected_step)
        self.graph_branch_wizard_button.setToolTip("Create or edit a branch step using a guided dialog.")
        self.step_graph_pin_focus = QCheckBox("Pin Focus", panel)
        self.step_graph_pin_focus.setChecked(True)
        self.step_graph_pin_focus.setToolTip("Keep the selected step centered in the graph after selection or refresh.")
        self.step_graph_layout_mode = QCheckBox("Layout Mode", panel)
        self.step_graph_layout_mode.setChecked(False)
        self.step_graph_layout_mode.setToolTip("Drag nodes to reposition the visual graph layout instead of reconnecting them.")
        self.step_graph_layout_mode.toggled.connect(self._on_graph_layout_mode_toggled)
        for button in (self.graph_undo_button, self.graph_redo_button, self.graph_fit_button, self.graph_reset_button, self.graph_branch_wizard_button):
            button.setStyleSheet("min-height: 24px; padding: 3px 8px; border-radius: 6px;")
        self.step_graph_link_hint = QLabel(
            "Click a node to select it. Drag between nodes to reconnect the selected path. Ctrl + wheel to zoom, middle-drag to pan, double-click to fit.",
            panel,
        )
        self.step_graph_link_hint.setObjectName("mutedBodyLabel")
        self.step_graph_link_hint.setWordWrap(True)
        graph_row.addWidget(graph_label)
        graph_row.addStretch(1)
        graph_row.addWidget(self.step_graph_link_mode)
        graph_row.addWidget(self.step_graph_layout_mode)
        graph_row.addWidget(self.step_graph_pin_focus)
        graph_row.addWidget(self.graph_undo_button)
        graph_row.addWidget(self.graph_redo_button)
        graph_row.addWidget(self.graph_branch_wizard_button)
        graph_row.addWidget(self.graph_reset_button)
        graph_row.addWidget(self.graph_fit_button)

        legend_row = QHBoxLayout()
        legend_row.setContentsMargins(0, 0, 0, 0)
        legend_row.setSpacing(6)
        legend_row.addStretch(1)
        legend_card = QFrame(panel)
        legend_card.setObjectName("legendCard")
        legend_card.setStyleSheet(
            "QFrame#legendCard {"
            " background: rgba(255, 255, 255, 0.75);"
            " border: 1px solid rgba(110, 118, 129, 0.22);"
            " border-radius: 10px;"
            "}"
        )
        legend_shadow = QGraphicsDropShadowEffect(legend_card)
        legend_shadow.setBlurRadius(14)
        legend_shadow.setOffset(0, 2)
        legend_shadow.setColor(QColor(15, 23, 42, 35))
        legend_card.setGraphicsEffect(legend_shadow)
        legend_layout = QHBoxLayout(legend_card)
        legend_layout.setContentsMargins(8, 4, 8, 4)
        legend_layout.setSpacing(6)
        legend_label = QLabel("Legend", legend_card)
        legend_label.setObjectName("mutedBodyLabel")
        legend_label.setToolTip("Node colors show the role of each step in the workflow graph.")
        legend_layout.addWidget(legend_label)
        for text, bg, fg in (
            ("Branch", "#f5e6c8", "#8a5a10"),
            ("Goto", "#e5def8", "#6d4cb4"),
            ("Guard", "#dcefee", "#2f7f89"),
            ("Default", "#dbe7f6", "#4e6d93"),
        ):
            chip = QLabel(text, legend_card)
            chip.setObjectName("infoBox")
            chip.setStyleSheet(
                f"padding: 2px 8px; border-radius: 10px; font-size: 10px; font-weight: 600; "
                f"background: {bg}; color: {fg}; border: 1px solid {fg};"
            )
            legend_layout.addWidget(chip)
        edge_state_label = QLabel("Edges", legend_card)
        edge_state_label.setObjectName("mutedBodyLabel")
        edge_state_label.setToolTip("Edge styles explain whether a connection is a custom target or the implicit default path.")
        legend_layout.addWidget(edge_state_label)
        deletable_chip = QLabel("Deletable", legend_card)
        deletable_chip.setObjectName("infoBox")
        deletable_chip.setStyleSheet(
            "padding: 2px 8px; border-radius: 10px; font-size: 10px; font-weight: 600; "
            "background: #dcefee; color: #0f766e; border: 1px solid #0f766e;"
        )
        deletable_chip.setToolTip("Custom branch, goto, failure, or skip targets. You can remove these links from the graph.")
        legend_layout.addWidget(deletable_chip)
        default_chip = QLabel("Default Flow", legend_card)
        default_chip.setObjectName("infoBox")
        default_chip.setStyleSheet(
            "padding: 2px 8px; border-radius: 10px; font-size: 10px; font-weight: 600; "
            "background: #e5e7eb; color: #475569; border: 1px solid #94a3b8;"
        )
        default_chip.setToolTip("Implicit next-step path. This is shown for context and is not deleted directly.")
        legend_layout.addWidget(default_chip)
        legend_row.addWidget(legend_card)

        self.step_graph_preview = StepGraphView(panel)
        self.step_graph_preview.setObjectName("previewPanel")
        self.step_graph_preview.setMinimumHeight(120)
        self.step_graph_preview.setMaximumHeight(170)
        self.step_graph_preview.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.step_graph_preview.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.step_graph_preview.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
        self.step_graph_scene = QGraphicsScene(self.step_graph_preview)
        self.step_graph_preview.setScene(self.step_graph_scene)
        self.step_graph_preview.nodeClicked.connect(self._on_step_graph_node_clicked)
        self.step_graph_preview.connectionRequested.connect(self._on_step_graph_connection_requested)
        self.step_graph_preview.graphContextRequested.connect(self._show_step_graph_context_menu)
        self.step_graph_preview.deleteRequested.connect(self._delete_graph_connection_from_edge)
        self.step_graph_preview.nodeMoved.connect(self._on_step_graph_node_moved)
        self._update_graph_history_controls()

        self.step_table = QTableWidget(panel)
        self.step_table.setColumnCount(8)
        self.step_table.setHorizontalHeaderLabels(
            ["Pos", "Key", "Type", "Flow", "Timeout", "Retry", "On Error", "Capture"]
        )
        self.step_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.step_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.step_table.setSelectionMode(QTableWidget.SingleSelection)
        self.step_table.setAlternatingRowColors(True)
        self.step_table.verticalHeader().setVisible(False)
        self.step_table.itemSelectionChanged.connect(self._on_step_selection_changed)
        self.step_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.step_table.customContextMenuRequested.connect(self._show_step_context_menu)
        step_header = self.step_table.horizontalHeader()
        for col in range(8):
            step_header.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        step_header.setSectionResizeMode(1, QHeaderView.Stretch)
        step_header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        step_header.setSectionResizeMode(3, QHeaderView.Stretch)

        layout.addLayout(header_row)
        layout.addWidget(helper_hint)
        layout.addWidget(action_widget)
        layout.addLayout(graph_row)
        layout.addLayout(legend_row)
        layout.addWidget(self.step_graph_link_hint)
        layout.addWidget(self.step_graph_preview)
        layout.addWidget(self.step_table, 1)
        return panel


    def _build_executions_tab(self) -> QWidget:
        tab = QWidget(self)
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        execution_label = QLabel("Execution Dashboard", tab)
        execution_label.setObjectName("sectionLabel")
        header_row = QHBoxLayout()
        header_row.addWidget(execution_label)
        header_row.addStretch(1)
        self.refresh_executions_button = QPushButton("Refresh Executions", tab)
        self.refresh_executions_button.clicked.connect(self._on_refresh_executions)
        self.refresh_executions_button.setToolTip("Reload executions from the local database. Shortcut: Ctrl+Shift+R")
        self.execution_auto_refresh_button = QPushButton("Auto Refresh: On", tab)
        self.execution_auto_refresh_button.setCheckable(True)
        self.execution_auto_refresh_button.setChecked(True)
        self.execution_auto_refresh_button.clicked.connect(self._on_toggle_execution_auto_refresh)
        self.execution_auto_refresh_button.setToolTip("Keep the execution dashboard updated while runs are active.")
        self.refresh_executions_button.setStyleSheet("min-height: 26px; padding: 4px 8px; border-radius: 6px;")
        self.execution_auto_refresh_button.setStyleSheet("min-height: 26px; padding: 4px 8px; border-radius: 6px;")
        header_row.addWidget(self.execution_auto_refresh_button)
        header_row.addWidget(self.refresh_executions_button)

        self.execution_summary = QLabel("Executions: loading...", tab)
        self.execution_summary.setObjectName("infoBox")
        self.execution_summary.setWordWrap(True)
        self.execution_summary.setStyleSheet("padding: 4px 6px; border-radius: 6px;")
        self.execution_recovery_health = QLabel("Recovery Health: no scans yet", tab)
        self.execution_recovery_health.setObjectName("infoBox")
        self.execution_recovery_health.setWordWrap(True)
        self.execution_recovery_health.setStyleSheet("padding: 4px 6px; border-radius: 6px;")
        self.execution_error_mix = QLabel("Error Mix: no session data yet", tab)
        self.execution_error_mix.setObjectName("infoBox")
        self.execution_error_mix.setWordWrap(True)
        self.execution_error_mix.setTextFormat(Qt.RichText)
        self.execution_error_mix.setStyleSheet("padding: 4px 6px; border-radius: 6px;")
        self.execution_error_quick_filters: dict[str, QPushButton] = {}
        execution_error_quick_row = QWidget(tab)
        execution_error_quick_layout = QHBoxLayout(execution_error_quick_row)
        execution_error_quick_layout.setContentsMargins(0, 0, 0, 0)
        execution_error_quick_layout.setSpacing(6)
        for label, category in [
            ("Timeout", "timeout"),
            ("Device", "device"),
            ("Config", "configuration"),
            ("Runtime", "runtime"),
        ]:
            button = QPushButton(label, execution_error_quick_row)
            button.clicked.connect(lambda checked=False, value=category: self._apply_execution_error_quick_filter(value))
            button.setStyleSheet(
                "min-height: 24px; padding: 3px 10px; border-radius: 12px; "
                "background: #efe8de; color: #54493d; border: 1px solid #d8cbbc;"
            )
            button.setToolTip(f"Quick filter executions by error category: {category}.")
            self.execution_error_quick_filters[category] = button
            execution_error_quick_layout.addWidget(button)
        execution_error_quick_layout.addStretch(1)

        filter_widget = QFrame(tab)
        filter_widget.setObjectName("panelCard")
        filter_row = QGridLayout(filter_widget)
        filter_row.setContentsMargins(8, 8, 8, 8)
        filter_row.setHorizontalSpacing(8)
        filter_row.setVerticalSpacing(6)

        self.execution_status_filter = QComboBox(tab)
        self.execution_status_filter.addItem("All statuses")
        self.execution_status_filter.currentIndexChanged.connect(self._apply_execution_filters)
        self.execution_status_filter.setMinimumWidth(180)
        self.execution_status_filter.setToolTip("Filter the run history by execution status.")

        self.execution_workflow_filter = QComboBox(tab)
        self.execution_workflow_filter.addItem("All workflows")
        self.execution_workflow_filter.currentIndexChanged.connect(self._apply_execution_filters)
        self.execution_workflow_filter.setMinimumWidth(260)
        self.execution_workflow_filter.setToolTip("Filter the run history by workflow.")

        self.execution_device_filter = QComboBox(tab)
        self.execution_device_filter.addItem("All devices")
        self.execution_device_filter.currentIndexChanged.connect(self._apply_execution_filters)
        self.execution_device_filter.setMinimumWidth(220)
        self.execution_device_filter.setToolTip("Filter the run history by device serial.")

        self.execution_error_category_filter = QComboBox(tab)
        self.execution_error_category_filter.addItem("All error categories")
        self.execution_error_category_filter.currentIndexChanged.connect(self._apply_execution_filters)
        self.execution_error_category_filter.setMinimumWidth(220)
        self.execution_error_category_filter.setToolTip("Filter the run history by error category.")
        self.execution_error_code_filter = QComboBox(tab)
        self.execution_error_code_filter.addItem("All error codes")
        self.execution_error_code_filter.currentIndexChanged.connect(self._apply_execution_filters)
        self.execution_error_code_filter.setMinimumWidth(220)
        self.execution_error_code_filter.setToolTip("Filter the run history by structured error code.")
        self.execution_filter_chip_buttons: dict[str, QPushButton] = {}
        execution_preset_row = QWidget(tab)
        execution_preset_layout = QHBoxLayout(execution_preset_row)
        execution_preset_layout.setContentsMargins(0, 0, 0, 0)
        execution_preset_layout.setSpacing(6)
        for preset_name in ["Custom", "Failures only", "Timeouts only", "Recovery issues"]:
            button = QPushButton(preset_name, execution_preset_row)
            button.setCheckable(True)
            button.clicked.connect(lambda checked=False, name=preset_name: self._on_execution_filter_preset_clicked(name))
            button.setToolTip("Apply a saved filter preset for common execution failure scenarios.")
            self.execution_filter_chip_buttons[preset_name] = button
            execution_preset_layout.addWidget(button)
        execution_preset_layout.addStretch(1)

        filter_row.addWidget(QLabel("Status", tab), 0, 0)
        filter_row.addWidget(self.execution_status_filter, 0, 1)
        filter_row.addWidget(QLabel("Workflow", tab), 0, 2)
        filter_row.addWidget(self.execution_workflow_filter, 0, 3)
        filter_row.addWidget(QLabel("Device", tab), 1, 0)
        filter_row.addWidget(self.execution_device_filter, 1, 1)
        filter_row.addWidget(QLabel("Error Code", tab), 1, 2)
        filter_row.addWidget(self.execution_error_code_filter, 1, 3)
        filter_row.addWidget(QLabel("Error Category", tab), 2, 0)
        filter_row.addWidget(self.execution_error_category_filter, 2, 1)
        filter_row.addWidget(QLabel("Preset", tab), 3, 0)
        filter_row.addWidget(execution_preset_row, 3, 1, 1, 3)
        self.clear_execution_filters_button = QPushButton("Clear Filters", tab)
        self.clear_execution_filters_button.clicked.connect(self._on_clear_execution_filters)
        self.clear_execution_filters_button.setStyleSheet("min-height: 26px; padding: 4px 8px; border-radius: 6px;")
        filter_row.addWidget(self.clear_execution_filters_button, 4, 0, 1, 4)
        filter_row.setColumnStretch(1, 3)
        filter_row.setColumnStretch(3, 4)
        self._update_execution_filter_preset_chips()

        execution_splitter = QSplitter(Qt.Horizontal, tab)
        execution_splitter.setChildrenCollapsible(False)
        execution_splitter.setHandleWidth(10)
        self.execution_splitter = execution_splitter

        table_panel = QFrame(tab)
        table_panel.setObjectName("panelCard")
        table_layout = QVBoxLayout(table_panel)
        table_layout.setContentsMargins(10, 10, 10, 10)
        table_layout.setSpacing(8)

        table_title = QLabel("Run History", table_panel)
        table_title.setObjectName("sectionLabel")

        self.execution_table = QTableWidget(table_panel)
        self.execution_table.setColumnCount(11)
        self.execution_table.setHorizontalHeaderLabels(
            [
                "ID",
                "Status",
                "Workflow",
                "Version",
                "Device",
                "Trigger",
                "Step",
                "Error Code",
                "Created",
                "Finished",
                "Error",
            ]
        )
        self.execution_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.execution_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.execution_table.setSelectionMode(QTableWidget.SingleSelection)
        self.execution_table.setAlternatingRowColors(True)
        self.execution_table.verticalHeader().setVisible(False)
        self.execution_table.verticalHeader().setDefaultSectionSize(26)
        self.execution_table.verticalHeader().setMinimumSectionSize(24)
        self.execution_table.itemSelectionChanged.connect(self._on_execution_selection_changed)
        self.execution_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.execution_table.customContextMenuRequested.connect(self._show_execution_context_menu)
        self.execution_table.setItemDelegateForColumn(1, ChipDelegate(self.execution_table))
        execution_header = self.execution_table.horizontalHeader()
        execution_header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        execution_header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        execution_header.setSectionResizeMode(2, QHeaderView.Stretch)
        execution_header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        execution_header.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        execution_header.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        execution_header.setSectionResizeMode(6, QHeaderView.ResizeToContents)
        execution_header.setSectionResizeMode(7, QHeaderView.ResizeToContents)
        execution_header.setSectionResizeMode(8, QHeaderView.ResizeToContents)
        execution_header.setSectionResizeMode(9, QHeaderView.ResizeToContents)
        execution_header.setSectionResizeMode(10, QHeaderView.Stretch)

        self.execution_detail_card = QFrame(tab)
        self.execution_detail_card.setObjectName("summaryCard")
        execution_detail_layout = QVBoxLayout(self.execution_detail_card)
        execution_detail_layout.setContentsMargins(8, 8, 8, 8)
        execution_detail_layout.setSpacing(4)

        self.execution_detail_title = QLabel("No execution selected", self.execution_detail_card)
        self.execution_detail_title.setObjectName("summaryTitle")
        self.execution_detail_title.setStyleSheet("font-size: 15px; font-weight: 700;")
        self.execution_detail_meta = QLabel(
            "Select an execution from the run history to inspect its details.",
            self.execution_detail_card,
        )
        self.execution_detail_meta.setObjectName("summaryMeta")
        self.execution_detail_meta.setStyleSheet("font-size: 11px;")
        self.execution_detail_meta.setWordWrap(True)
        execution_badge_row = QHBoxLayout()
        execution_badge_row.setSpacing(6)
        self.execution_status_badge = QLabel("Status -", self.execution_detail_card)
        self.execution_status_badge.setObjectName("metricBadge")
        self.execution_status_badge.setStyleSheet("padding: 2px 7px; font-size: 10px;")
        self.execution_progress_badge = QLabel("0/0 Steps", self.execution_detail_card)
        self.execution_progress_badge.setObjectName("metricBadge")
        self.execution_progress_badge.setStyleSheet("padding: 2px 7px; font-size: 10px;")
        execution_badge_row.addWidget(self.execution_status_badge)
        execution_badge_row.addWidget(self.execution_progress_badge)
        self.execution_error_code_badge = QLabel("Code -", self.execution_detail_card)
        self.execution_error_code_badge.setObjectName("metricBadge")
        self.execution_error_code_badge.setStyleSheet("padding: 2px 7px; font-size: 10px;")
        self.execution_error_category_badge = QLabel("Category -", self.execution_detail_card)
        self.execution_error_category_badge.setObjectName("metricBadge")
        self.execution_error_category_badge.setStyleSheet("padding: 2px 7px; font-size: 10px;")
        execution_badge_row.addWidget(self.execution_error_code_badge)
        execution_badge_row.addWidget(self.execution_error_category_badge)
        execution_badge_row.addStretch(1)
        self.execution_detail_description = QLabel(
            "Workflow, device, trigger, and timing information will appear here.",
            self.execution_detail_card,
        )
        self.execution_detail_description.setObjectName("summaryDescription")
        self.execution_detail_description.setStyleSheet("font-size: 11px;")
        self.execution_detail_description.setWordWrap(True)
        self.execution_last_error_summary = QLabel("Last error: -", self.execution_detail_card)
        self.execution_last_error_summary.setObjectName("infoBox")
        self.execution_last_error_summary.setStyleSheet("padding: 4px 6px; border-radius: 6px;")
        self.execution_last_error_summary.setToolTip("Shows the most recent structured execution error code and category.")
        self.execution_compare_target_summary = QLabel("Compare target: auto", self.execution_detail_card)
        self.execution_compare_target_summary.setObjectName("infoBox")
        self.execution_compare_target_summary.setStyleSheet("padding: 4px 6px; border-radius: 6px;")
        self.execution_compare_target_summary.setToolTip("Shows the currently pinned compare target, if any.")
        self.execution_compare_target_summary.setContextMenuPolicy(Qt.CustomContextMenu)
        self.execution_compare_target_summary.customContextMenuRequested.connect(self._show_compare_target_context_menu)
        self.execution_compare_history_summary = QLabel("Compare history: -", self.execution_detail_card)
        self.execution_compare_history_summary.setObjectName("infoBox")
        self.execution_compare_history_summary.setStyleSheet("padding: 4px 6px; border-radius: 6px;")
        self.execution_compare_history_summary.setToolTip("Summarizes available previous failed runs for compare.")
        compare_filter_row = QHBoxLayout()
        compare_filter_row.setContentsMargins(0, 0, 0, 0)
        compare_filter_row.setSpacing(6)
        self.execution_compare_history_search = QLineEdit(self.execution_detail_card)
        self.execution_compare_history_search.setPlaceholderText("Search compare history...")
        self.execution_compare_history_search.textChanged.connect(self._apply_compare_history_filters)
        self.execution_compare_history_status_filter = QComboBox(self.execution_detail_card)
        self.execution_compare_history_status_filter.addItem("All statuses")
        self.execution_compare_history_status_filter.currentIndexChanged.connect(self._apply_compare_history_filters)
        self.execution_compare_history_sort_filter = QComboBox(self.execution_detail_card)
        self.execution_compare_history_sort_filter.addItems(["Newest first", "Closest first", "Severity first"])
        self.execution_compare_history_sort_filter.currentIndexChanged.connect(self._apply_compare_history_filters)
        self.clear_compare_history_filters_button = QPushButton("Clear", self.execution_detail_card)
        self.clear_compare_history_filters_button.clicked.connect(self._clear_compare_history_filters)
        self.clear_compare_history_filters_button.setToolTip("Reset compare history search and status filters.")
        clear_compare_history_filters_action = QAction("Clear Compare History Filters", self)
        clear_compare_history_filters_action.setShortcut(QKeySequence("Ctrl+Shift+K"))
        clear_compare_history_filters_action.triggered.connect(self._clear_compare_history_filters)
        self.execution_compare_history_search.addAction(clear_compare_history_filters_action)
        compare_filter_row.addWidget(self.execution_compare_history_search, 1)
        compare_filter_row.addWidget(self.execution_compare_history_status_filter)
        compare_filter_row.addWidget(self.execution_compare_history_sort_filter)
        compare_filter_row.addWidget(self.clear_compare_history_filters_button)
        compare_action_row = QHBoxLayout()
        compare_action_row.setContentsMargins(0, 0, 0, 0)
        compare_action_row.setSpacing(6)
        self.clear_compare_pin_button = QPushButton("Clear Compare Pin", self.execution_detail_card)
        self.clear_compare_pin_button.clicked.connect(self._on_clear_compare_pin)
        self.open_latest_compare_report_button = QPushButton("Open Latest Compare Report", self.execution_detail_card)
        self.open_latest_compare_report_button.clicked.connect(self._on_open_latest_compare_report)
        self.copy_compare_history_button = QPushButton("Copy Compare History", self.execution_detail_card)
        self.copy_compare_history_button.clicked.connect(self._on_copy_compare_history)
        self.compare_selected_history_button = QPushButton("Compare Selected", self.execution_detail_card)
        self.compare_selected_history_button.clicked.connect(self._on_compare_selected_history_entry)
        self.previous_compare_history_button = QPushButton("Previous", self.execution_detail_card)
        self.previous_compare_history_button.clicked.connect(lambda: self._move_compare_history_selection(-1))
        self.next_compare_history_button = QPushButton("Next", self.execution_detail_card)
        self.next_compare_history_button.clicked.connect(lambda: self._move_compare_history_selection(1))
        self.open_selected_history_diagnostics_button = QPushButton("Open Selected Diagnostics", self.execution_detail_card)
        self.open_selected_history_diagnostics_button.clicked.connect(self._on_open_selected_compare_history_diagnostics)
        self.open_selected_history_artifact_button = QPushButton("Open Selected Artifact", self.execution_detail_card)
        self.open_selected_history_artifact_button.clicked.connect(self._on_open_selected_compare_history_artifact)
        self.copy_selected_history_diagnostics_path_button = QPushButton("Copy Selected Diagnostics Path", self.execution_detail_card)
        self.copy_selected_history_diagnostics_path_button.clicked.connect(self._on_copy_selected_compare_history_diagnostics_path)
        self.open_selected_history_folder_button = QPushButton("Open Selected Folder", self.execution_detail_card)
        self.open_selected_history_folder_button.clicked.connect(self._on_open_selected_compare_history_folder)
        self.select_selected_history_run_button = QPushButton("Select In Run History", self.execution_detail_card)
        self.select_selected_history_run_button.clicked.connect(self._on_select_compare_history_in_run_history)
        self.copy_selected_history_button = QPushButton("Copy Selected Entry", self.execution_detail_card)
        self.copy_selected_history_button.clicked.connect(self._on_copy_selected_compare_history_entry)
        for button in (
            self.clear_compare_pin_button,
            self.open_latest_compare_report_button,
            self.copy_compare_history_button,
            self.compare_selected_history_button,
            self.previous_compare_history_button,
            self.next_compare_history_button,
            self.open_selected_history_diagnostics_button,
            self.open_selected_history_artifact_button,
            self.copy_selected_history_diagnostics_path_button,
            self.open_selected_history_folder_button,
            self.select_selected_history_run_button,
            self.copy_selected_history_button,
        ):
            button.setStyleSheet("min-height: 24px; padding: 3px 8px; border-radius: 6px;")
            compare_action_row.addWidget(button)
        compare_action_row.addStretch(1)
        self.execution_compare_history_list = QListWidget(self.execution_detail_card)
        self.execution_compare_history_list.setObjectName("panelCard")
        self.execution_compare_history_list.setMinimumHeight(92)
        self.execution_compare_history_list.setAlternatingRowColors(True)
        self.execution_compare_history_list.setMouseTracking(True)
        self.execution_compare_history_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.execution_compare_history_list.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.execution_compare_history_list.setUniformItemSizes(True)
        self.execution_compare_history_list.setStyleSheet(
            """
            QListWidget#panelCard {
                padding: 4px;
                border-radius: 8px;
            }
            QListWidget#panelCard::item {
                padding: 6px 8px;
                margin: 1px 0;
                border-radius: 6px;
            }
            QListWidget#panelCard::item:hover {
                background: rgba(45, 126, 138, 0.12);
                border: 1px solid rgba(45, 126, 138, 0.22);
            }
            QListWidget#panelCard::item:selected {
                background: rgba(45, 126, 138, 0.20);
                border: 1px solid rgba(45, 126, 138, 0.32);
                color: #163a42;
            }
            """
        )
        self.execution_compare_history_list.itemDoubleClicked.connect(self._on_compare_history_item_double_clicked)
        self.execution_compare_history_list.itemSelectionChanged.connect(self._update_compare_history_actions)
        self.execution_compare_history_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.execution_compare_history_list.customContextMenuRequested.connect(self._show_compare_history_context_menu)
        self.execution_compare_history_list.setToolTip("Shows previous failed runs available for compare.")
        self.execution_compare_history_list.addAction(clear_compare_history_filters_action)
        compare_selected_action = QAction("Compare Selected History", self)
        compare_selected_action.setShortcut(QKeySequence("Return"))
        compare_selected_action.triggered.connect(self._on_compare_selected_history_entry)
        self.execution_compare_history_list.addAction(compare_selected_action)
        previous_history_action = QAction("Previous Compare History Entry", self)
        previous_history_action.setShortcut(QKeySequence("Alt+Up"))
        previous_history_action.triggered.connect(lambda: self._move_compare_history_selection(-1))
        self.execution_compare_history_list.addAction(previous_history_action)
        next_history_action = QAction("Next Compare History Entry", self)
        next_history_action.setShortcut(QKeySequence("Alt+Down"))
        next_history_action.triggered.connect(lambda: self._move_compare_history_selection(1))
        self.execution_compare_history_list.addAction(next_history_action)
        open_selected_diagnostics_action = QAction("Open Selected History Diagnostics", self)
        open_selected_diagnostics_action.setShortcut(QKeySequence("Ctrl+Shift+O"))
        open_selected_diagnostics_action.triggered.connect(self._on_open_selected_compare_history_diagnostics)
        self.execution_compare_history_list.addAction(open_selected_diagnostics_action)
        open_selected_artifact_action = QAction("Open Selected History Artifact", self)
        open_selected_artifact_action.setShortcut(QKeySequence("Ctrl+Shift+A"))
        open_selected_artifact_action.triggered.connect(self._on_open_selected_compare_history_artifact)
        self.execution_compare_history_list.addAction(open_selected_artifact_action)
        copy_selected_diagnostics_path_action = QAction("Copy Selected History Diagnostics Path", self)
        copy_selected_diagnostics_path_action.setShortcut(QKeySequence("Ctrl+Shift+D"))
        copy_selected_diagnostics_path_action.triggered.connect(self._on_copy_selected_compare_history_diagnostics_path)
        self.execution_compare_history_list.addAction(copy_selected_diagnostics_path_action)
        open_selected_folder_action = QAction("Open Selected History Folder", self)
        open_selected_folder_action.setShortcut(QKeySequence("Ctrl+Shift+F"))
        open_selected_folder_action.triggered.connect(self._on_open_selected_compare_history_folder)
        self.execution_compare_history_list.addAction(open_selected_folder_action)
        select_in_run_history_action = QAction("Select Compare History In Run History", self)
        select_in_run_history_action.setShortcut(QKeySequence("Ctrl+Shift+G"))
        select_in_run_history_action.triggered.connect(self._on_select_compare_history_in_run_history)
        self.execution_compare_history_list.addAction(select_in_run_history_action)
        copy_selected_history_action = QAction("Copy Selected History Entry", self)
        copy_selected_history_action.setShortcut(QKeySequence("Ctrl+Shift+L"))
        copy_selected_history_action.triggered.connect(self._on_copy_selected_compare_history_entry)
        self.execution_compare_history_list.addAction(copy_selected_history_action)
        pin_selected_history_action = QAction("Pin Selected History Target", self)
        pin_selected_history_action.setShortcut(QKeySequence("Ctrl+Shift+I"))
        pin_selected_history_action.triggered.connect(self._on_pin_selected_compare_history_target)
        self.execution_compare_history_list.addAction(pin_selected_history_action)
        clear_pin_history_action = QAction("Clear Compare Pin", self)
        clear_pin_history_action.setShortcut(QKeySequence("Ctrl+Shift+U"))
        clear_pin_history_action.triggered.connect(self._on_clear_compare_pin)
        self.execution_compare_history_list.addAction(clear_pin_history_action)
        self.execution_compare_history_preview = QLabel("Selected compare run: -", self.execution_detail_card)
        self.execution_compare_history_preview.setObjectName("infoBox")
        self.execution_compare_history_preview.setWordWrap(True)
        self.execution_compare_history_preview.setStyleSheet("padding: 4px 6px; border-radius: 6px;")
        self.execution_compare_history_preview.setToolTip("Shows a short preview of the compare history run that is currently selected.")
        self.execution_failure_timeline = QLabel("Failure timeline: -", self.execution_detail_card)
        self.execution_failure_timeline.setObjectName("infoBox")
        self.execution_failure_timeline.setWordWrap(True)
        self.execution_failure_timeline.setStyleSheet("padding: 4px 6px; border-radius: 6px;")
        self.execution_failure_timeline.setToolTip("Summarizes the most relevant failure-related steps and logs for the selected execution.")
        execution_detail_layout.addWidget(self.execution_detail_title)
        execution_detail_layout.addWidget(self.execution_detail_meta)
        execution_detail_layout.addLayout(execution_badge_row)
        execution_detail_layout.addWidget(self.execution_detail_description)
        execution_detail_layout.addWidget(self.execution_last_error_summary)
        execution_detail_layout.addWidget(self.execution_compare_target_summary)
        execution_detail_layout.addWidget(self.execution_compare_history_summary)
        execution_detail_layout.addLayout(compare_filter_row)
        execution_detail_layout.addLayout(compare_action_row)
        execution_detail_layout.addWidget(self.execution_compare_history_list)
        execution_detail_layout.addWidget(self.execution_compare_history_preview)
        execution_detail_layout.addWidget(self.execution_failure_timeline)

        self.execution_empty_actions = QWidget(self.execution_detail_card)
        execution_empty_actions_row = QHBoxLayout(self.execution_empty_actions)
        execution_empty_actions_row.setContentsMargins(0, 0, 0, 0)
        execution_empty_actions_row.setSpacing(6)
        self.execution_empty_refresh_button = QPushButton("Refresh Executions", self.execution_empty_actions)
        self.execution_empty_refresh_button.setObjectName("compactActionButton")
        self.execution_empty_refresh_button.clicked.connect(self._on_refresh_executions)
        self.execution_empty_clear_filters_button = QPushButton("Clear Filters", self.execution_empty_actions)
        self.execution_empty_clear_filters_button.setObjectName("compactActionButton")
        self.execution_empty_clear_filters_button.clicked.connect(self._on_clear_execution_filters)
        self.execution_empty_refresh_button.setStyleSheet("min-height: 26px; padding: 4px 8px; border-radius: 6px;")
        self.execution_empty_clear_filters_button.setStyleSheet("min-height: 26px; padding: 4px 8px; border-radius: 6px;")
        execution_empty_actions_row.addWidget(self.execution_empty_refresh_button)
        execution_empty_actions_row.addWidget(self.execution_empty_clear_filters_button)
        execution_empty_actions_row.addStretch(1)
        execution_detail_layout.addWidget(self.execution_empty_actions)

        self.execution_step_summary = QLabel("Step runs: select an execution to inspect", tab)
        self.execution_step_summary.setObjectName("infoBox")
        self.execution_step_summary.setWordWrap(True)
        self.execution_step_summary.setStyleSheet("padding: 4px 6px; border-radius: 6px;")

        step_filter_widget = QWidget(tab)
        step_filter_row = QGridLayout(step_filter_widget)
        step_filter_row.setContentsMargins(0, 0, 0, 0)
        step_filter_row.setHorizontalSpacing(6)
        step_filter_row.setVerticalSpacing(6)
        self.execution_step_search_input = QLineEdit(tab)
        self.execution_step_search_input.setPlaceholderText("Search step key, type, or error...")
        self.execution_step_search_input.textChanged.connect(self._apply_execution_detail_filters)
        self.execution_step_search_input.setToolTip("Filter step runs by key, type, or error text.")
        self.execution_step_status_filter = QComboBox(tab)
        self.execution_step_status_filter.addItems(["All step statuses", "pending", "running", "succeeded", "failed", "cancelled"])
        self.execution_step_status_filter.currentIndexChanged.connect(self._apply_execution_detail_filters)
        self.execution_step_error_code_filter = QComboBox(tab)
        self.execution_step_error_code_filter.addItem("All step error codes")
        self.execution_step_error_code_filter.currentIndexChanged.connect(self._apply_execution_detail_filters)
        self.execution_step_error_category_filter = QComboBox(tab)
        self.execution_step_error_category_filter.addItem("All step error categories")
        self.execution_step_error_category_filter.currentIndexChanged.connect(self._apply_execution_detail_filters)
        step_filter_row.addWidget(QLabel("Step Search", tab), 0, 0)
        step_filter_row.addWidget(self.execution_step_search_input, 0, 1)
        step_filter_row.addWidget(QLabel("Status", tab), 0, 2)
        step_filter_row.addWidget(self.execution_step_status_filter, 0, 3)
        step_filter_row.addWidget(QLabel("Error Code", tab), 1, 0)
        step_filter_row.addWidget(self.execution_step_error_code_filter, 1, 1)
        step_filter_row.addWidget(QLabel("Error Category", tab), 1, 2)
        step_filter_row.addWidget(self.execution_step_error_category_filter, 1, 3)
        step_filter_row.setColumnStretch(1, 1)

        self.execution_step_table = QTableWidget(tab)
        self.execution_step_table.setColumnCount(9)
        self.execution_step_table.setHorizontalHeaderLabels(
            ["Step", "Key", "Type", "Status", "Retry", "Error Code", "Started", "Finished", "Error"]
        )
        self.execution_step_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.execution_step_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.execution_step_table.setSelectionMode(QTableWidget.SingleSelection)
        self.execution_step_table.setAlternatingRowColors(True)
        self.execution_step_table.verticalHeader().setVisible(False)
        self.execution_step_table.setItemDelegateForColumn(3, ChipDelegate(self.execution_step_table))
        step_run_header = self.execution_step_table.horizontalHeader()
        step_run_header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        step_run_header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        step_run_header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        step_run_header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        step_run_header.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        step_run_header.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        step_run_header.setSectionResizeMode(6, QHeaderView.ResizeToContents)
        step_run_header.setSectionResizeMode(7, QHeaderView.ResizeToContents)
        step_run_header.setSectionResizeMode(8, QHeaderView.Stretch)

        self.execution_log_summary = QLabel("Execution logs: select an execution to inspect", tab)
        self.execution_log_summary.setObjectName("infoBox")
        self.execution_log_summary.setWordWrap(True)
        self.execution_log_summary.setStyleSheet("padding: 4px 6px; border-radius: 6px;")

        log_filter_widget = QWidget(tab)
        log_filter_row = QGridLayout(log_filter_widget)
        log_filter_row.setContentsMargins(0, 0, 0, 0)
        log_filter_row.setHorizontalSpacing(6)
        log_filter_row.setVerticalSpacing(6)
        self.execution_log_search_input = QLineEdit(tab)
        self.execution_log_search_input.setPlaceholderText("Search log messages...")
        self.execution_log_search_input.textChanged.connect(self._apply_execution_detail_filters)
        self.execution_log_search_input.setToolTip("Filter log entries by message text.")
        self.execution_log_level_filter = QComboBox(tab)
        self.execution_log_level_filter.addItems(["All log levels", "INFO", "WARNING", "ERROR"])
        self.execution_log_level_filter.currentIndexChanged.connect(self._apply_execution_detail_filters)
        self.execution_log_error_code_filter = QComboBox(tab)
        self.execution_log_error_code_filter.addItem("All log error codes")
        self.execution_log_error_code_filter.currentIndexChanged.connect(self._apply_execution_detail_filters)
        self.execution_log_error_category_filter = QComboBox(tab)
        self.execution_log_error_category_filter.addItem("All log error categories")
        self.execution_log_error_category_filter.currentIndexChanged.connect(self._apply_execution_detail_filters)
        log_filter_row.addWidget(QLabel("Log Search", tab), 0, 0)
        log_filter_row.addWidget(self.execution_log_search_input, 0, 1)
        log_filter_row.addWidget(QLabel("Level", tab), 0, 2)
        log_filter_row.addWidget(self.execution_log_level_filter, 0, 3)
        log_filter_row.addWidget(QLabel("Error Code", tab), 1, 0)
        log_filter_row.addWidget(self.execution_log_error_code_filter, 1, 1)
        log_filter_row.addWidget(QLabel("Error Category", tab), 1, 2)
        log_filter_row.addWidget(self.execution_log_error_category_filter, 1, 3)
        log_filter_row.setColumnStretch(1, 1)

        self.execution_log_view = QTextEdit(tab)
        self.execution_log_view.setReadOnly(True)
        self.execution_log_view.setPlaceholderText("Execution logs will appear here when you select a row.")
        self.execution_log_view.setMinimumHeight(180)

        self.execution_artifact_summary = QLabel("Artifacts: select an execution to inspect", tab)
        self.execution_artifact_summary.setObjectName("infoBox")
        self.execution_artifact_summary.setWordWrap(True)
        self.execution_artifact_summary.setStyleSheet("padding: 4px 6px; border-radius: 6px;")

        artifact_filter_widget = QWidget(tab)
        artifact_filter_row = QGridLayout(artifact_filter_widget)
        artifact_filter_row.setContentsMargins(0, 0, 0, 0)
        artifact_filter_row.setHorizontalSpacing(6)
        artifact_filter_row.setVerticalSpacing(6)
        self.execution_artifact_search_input = QLineEdit(tab)
        self.execution_artifact_search_input.setPlaceholderText("Search artifact name or type...")
        self.execution_artifact_search_input.textChanged.connect(self._apply_execution_detail_filters)
        self.execution_artifact_search_input.setToolTip("Filter artifacts by file name or artifact type.")
        self.execution_artifact_type_filter = QComboBox(tab)
        self.execution_artifact_type_filter.addItems(["All artifact types", "screenshot", "report", "file"])
        self.execution_artifact_type_filter.currentIndexChanged.connect(self._apply_execution_detail_filters)
        artifact_filter_row.addWidget(QLabel("Artifact Search", tab), 0, 0)
        artifact_filter_row.addWidget(self.execution_artifact_search_input, 0, 1)
        artifact_filter_row.addWidget(QLabel("Type", tab), 0, 2)
        artifact_filter_row.addWidget(self.execution_artifact_type_filter, 0, 3)
        artifact_filter_row.setColumnStretch(1, 1)

        execution_action_widget = QWidget(tab)
        execution_action_row = QGridLayout(execution_action_widget)
        execution_action_row.setContentsMargins(0, 0, 0, 0)
        execution_action_row.setHorizontalSpacing(6)
        execution_action_row.setVerticalSpacing(6)
        self.rerun_execution_button = QPushButton("Re-run Execution", tab)
        self.rerun_execution_button.clicked.connect(self._on_rerun_execution)
        self.retry_failed_execution_button = QPushButton("Retry Failed", tab)
        self.retry_failed_execution_button.clicked.connect(self._on_retry_failed_execution)
        self.resume_execution_button = QPushButton("Resume Execution", tab)
        self.resume_execution_button.clicked.connect(self._on_resume_execution)
        self.cancel_execution_button = QPushButton("Cancel Execution", tab)
        self.cancel_execution_button.setObjectName("primaryButton")
        self.cancel_execution_button.clicked.connect(self._on_cancel_execution)
        self.recover_stale_button = QPushButton("Recover Stale", tab)
        self.recover_stale_button.clicked.connect(lambda: self._run_execution_recovery_scan(notify=True))
        self.export_execution_report_button = QPushButton("Export Report", tab)
        self.export_execution_report_button.clicked.connect(self._on_export_execution_report)
        self.export_failure_diagnostics_button = QPushButton("Export Diagnostics", tab)
        self.export_failure_diagnostics_button.clicked.connect(self._on_export_failure_diagnostics)
        self.copy_error_summary_button = QPushButton("Copy Error Summary", tab)
        self.copy_error_summary_button.clicked.connect(self._on_copy_error_summary)
        self.copy_diagnostics_path_button = QPushButton("Copy Diagnostics Path", tab)
        self.copy_diagnostics_path_button.clicked.connect(self._on_copy_diagnostics_path)
        self.copy_full_diagnostics_button = QPushButton("Copy Full Diagnostics JSON", tab)
        self.copy_full_diagnostics_button.clicked.connect(self._on_copy_full_diagnostics_json)
        self.open_latest_diagnostics_button = QPushButton("Open Latest Diagnostics JSON", tab)
        self.open_latest_diagnostics_button.clicked.connect(self._on_open_latest_diagnostics_json)
        self.compare_failed_run_button = QPushButton("Compare Previous Failed Run", tab)
        self.compare_failed_run_button.clicked.connect(self._on_compare_previous_failed_run)
        self.open_latest_artifact_button = QPushButton("Open Latest Artifact", tab)
        self.open_latest_artifact_button.clicked.connect(self._on_open_latest_artifact)
        self.open_execution_folder_button = QPushButton("Open Execution Folder", tab)
        self.open_execution_folder_button.clicked.connect(self._on_open_execution_folder)
        for button in (
            self.rerun_execution_button,
            self.retry_failed_execution_button,
            self.resume_execution_button,
            self.cancel_execution_button,
            self.recover_stale_button,
            self.export_execution_report_button,
            self.export_failure_diagnostics_button,
            self.copy_error_summary_button,
            self.copy_diagnostics_path_button,
            self.copy_full_diagnostics_button,
            self.open_latest_diagnostics_button,
            self.compare_failed_run_button,
            self.open_latest_artifact_button,
            self.open_execution_folder_button,
        ):
            button.setStyleSheet("min-height: 26px; padding: 4px 8px; border-radius: 6px;")
        execution_action_row.addWidget(self.rerun_execution_button, 0, 0)
        execution_action_row.addWidget(self.retry_failed_execution_button, 0, 1)
        execution_action_row.addWidget(self.resume_execution_button, 1, 0)
        execution_action_row.addWidget(self.cancel_execution_button, 1, 1)
        execution_action_row.addWidget(self.recover_stale_button, 2, 0)
        execution_action_row.addWidget(self.export_execution_report_button, 2, 1)
        execution_action_row.addWidget(self.export_failure_diagnostics_button, 3, 0, 1, 2)
        execution_action_row.addWidget(self.copy_error_summary_button, 4, 0)
        execution_action_row.addWidget(self.copy_diagnostics_path_button, 4, 1)
        execution_action_row.addWidget(self.copy_full_diagnostics_button, 5, 0, 1, 2)
        execution_action_row.addWidget(self.open_latest_diagnostics_button, 6, 0, 1, 2)
        execution_action_row.addWidget(self.compare_failed_run_button, 7, 0, 1, 2)
        execution_action_row.addWidget(self.open_latest_artifact_button, 8, 0)
        execution_action_row.addWidget(self.open_execution_folder_button, 8, 1)

        artifact_widget = QWidget(tab)
        artifact_row = QGridLayout(artifact_widget)
        artifact_row.setContentsMargins(0, 0, 0, 0)
        artifact_row.setHorizontalSpacing(6)
        artifact_row.setVerticalSpacing(6)
        self.open_artifact_button = QPushButton("Open Selected Artifact", tab)
        self.open_artifact_button.clicked.connect(self._on_open_selected_artifact)
        self.open_artifact_folder_button = QPushButton("Open Artifact Folder", tab)
        self.open_artifact_folder_button.clicked.connect(self._on_open_artifact_folder)
        self.open_artifact_button.setStyleSheet("min-height: 26px; padding: 4px 8px; border-radius: 6px;")
        self.open_artifact_folder_button.setStyleSheet("min-height: 26px; padding: 4px 8px; border-radius: 6px;")
        artifact_row.addWidget(self.open_artifact_button, 0, 0)
        artifact_row.addWidget(self.open_artifact_folder_button, 1, 0)

        self.execution_artifact_list = QListWidget(tab)
        self.execution_artifact_list.setMinimumHeight(140)
        self.execution_artifact_list.itemDoubleClicked.connect(lambda _item: self._on_open_selected_artifact())
        self.execution_artifact_list.itemSelectionChanged.connect(self._update_artifact_preview)
        self.execution_artifact_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.execution_artifact_list.customContextMenuRequested.connect(self._show_artifact_context_menu)

        self.execution_artifact_preview = QLabel("Image preview will appear here when you select a screenshot artifact.", tab)
        self.execution_artifact_preview.setObjectName("previewPanel")
        self.execution_artifact_preview.setAlignment(Qt.AlignCenter)
        self.execution_artifact_preview.setWordWrap(True)
        self.execution_artifact_preview.setMinimumHeight(180)

        table_layout.addWidget(table_title)
        table_layout.addWidget(self.execution_table, 1)

        log_panel = QFrame(tab)
        log_panel.setObjectName("panelCard")
        log_layout = QVBoxLayout(log_panel)
        log_layout.setContentsMargins(10, 10, 10, 10)
        log_layout.setSpacing(8)
        detail_title = QLabel("Execution Inspector", log_panel)
        detail_title.setObjectName("sectionLabel")
        log_layout.addWidget(detail_title)
        log_layout.addWidget(self.execution_detail_card)
        log_layout.addWidget(execution_action_widget)
        log_layout.addWidget(self.execution_step_summary)
        log_layout.addWidget(step_filter_widget)
        log_layout.addWidget(self.execution_step_table, 1)
        log_layout.addWidget(self.execution_log_summary)
        log_layout.addWidget(log_filter_widget)
        log_layout.addWidget(self.execution_log_view, 1)
        log_layout.addWidget(self.execution_artifact_summary)
        log_layout.addWidget(artifact_filter_widget)
        log_layout.addWidget(artifact_widget)
        log_layout.addWidget(self.execution_artifact_list, 1)
        log_layout.addWidget(self.execution_artifact_preview)

        log_scroll = QScrollArea(tab)
        log_scroll.setWidgetResizable(True)
        log_scroll.setFrameShape(QFrame.NoFrame)
        log_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        log_scroll.setWidget(log_panel)

        execution_splitter.addWidget(table_panel)
        execution_splitter.addWidget(log_scroll)

        layout.addLayout(header_row)
        layout.addWidget(self.execution_summary)
        layout.addWidget(self.execution_recovery_health)
        layout.addWidget(self.execution_error_mix)
        layout.addWidget(execution_error_quick_row)
        layout.addWidget(filter_widget)
        layout.addWidget(execution_splitter, 1)
        return tab
    def _build_log_tab(self) -> QWidget:

        tab = QWidget(self)
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        log_label = QLabel("Activity Log", tab)
        log_label.setObjectName("sectionLabel")

        log_panel = QFrame(tab)
        log_panel.setObjectName("panelCard")
        log_panel_layout = QVBoxLayout(log_panel)
        log_panel_layout.setContentsMargins(10, 10, 10, 10)
        log_panel_layout.setSpacing(8)

        self.log_view = QTextEdit(tab)
        self.log_view.setReadOnly(True)
        self.log_view.setPlaceholderText(
            "Application log output will appear here in a later step."
        )
        self.log_view.append("Desktop UI bootstrap complete.")
        self.log_view.append(f"Environment: {self.config.app_env}")
        self.log_view.append(f"Database: {self.db_runtime.path}")
        self.log_view.append(f"Log file: {self.log_file}")
        self.log_view.append(f"Artifacts: {self.config.artifact_dir}")
        self.log_view.append(f"ADB path: {self.config.adb_path}")
        self.log_view.append("Next step: wire workflow execution services.")

        log_panel_layout.addWidget(self.log_view, 1)

        layout.addWidget(log_label)
        layout.addWidget(log_panel, 1)
        return tab

    def _stylesheet(self) -> str:
        return """
            QMainWindow { background: #f4efe6; }
            QWidget {
                color: #223246;
                font-family: 'Segoe UI', 'Noto Sans Thai', sans-serif;
                font-size: 12px;
            }
            QFrame#heroCard {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                    stop:0 #1f2a44, stop:1 #2f5d62);
                border-radius: 10px;
            }
            QFrame#panelCard {
                background: #faf7f0;
                border: 1px solid #ded5c6;
                border-radius: 8px;
            }
            QFrame#summaryCard {
                background: #fffaf1;
                border: 1px solid #dfd4c2;
                border-radius: 7px;
            }
            QLabel#titleLabel {
                font-size: 22px; font-weight: 700; color: #ffffff;
            }
            QLabel#mutedLabel {
                color: rgba(255, 255, 255, 0.84);
                font-size: 11px;
                line-height: 1.3;
            }
            QLabel#summaryTitle {
                color: #1f2a44;
                font-size: 17px;
                font-weight: 700;
            }
            QLabel#summaryMeta {
                color: #5b6a7f;
                font-size: 12px;
                font-weight: 600;
            }
            QLabel#metricBadge {
                color: #214f57;
                background: #dcefee;
                border: 1px solid #bddedb;
                border-radius: 999px;
                padding: 2px 7px;
                font-size: 10px;
                font-weight: 700;
            }
            QLabel#summaryDescription, QLabel#mutedBodyLabel {
                color: #516174;
                font-size: 11px;
            }
            QLabel#validationLabel {
                color: #b91c1c;
                font-size: 11px;
            }
            QLabel#validationLabel[state="success"] {
                color: #0f766e;
            }
            QLineEdit[fieldState="idle"], QSpinBox[fieldState="idle"], QCheckBox[fieldState="idle"] {
                background: #fffdf8;
            }
            QLineEdit[fieldState="changed"], QSpinBox[fieldState="changed"] {
                background: #fff7db;
                border: 1px solid #e6cf9b;
            }
            QCheckBox[fieldState="changed"] {
                color: #7a5a1f;
                font-weight: 700;
            }
            QLineEdit[fieldState="valid"], QSpinBox[fieldState="valid"],
            QLineEdit[fieldState="success"], QSpinBox[fieldState="success"] {
                background: #edf9f6;
                border: 1px solid #9fd5cb;
            }
            QCheckBox[fieldState="valid"], QCheckBox[fieldState="success"] {
                color: #0f766e;
                font-weight: 700;
            }
            QLineEdit[fieldState="error"], QSpinBox[fieldState="error"] {
                background: #fff0ef;
                border: 1px solid #e4a5a1;
            }
            QCheckBox[fieldState="error"] {
                color: #b91c1c;
                font-weight: 700;
            }
            QLabel#previewPanel {
                background: #f6f1e7;
                border: 1px dashed #d8ccba;
                border-radius: 8px;
                color: #6a6055;
                padding: 8px;
                font-size: 11px;
            }
            QLabel#chipLabel {
                color: #f8f4ea;
                background: rgba(255, 255, 255, 0.12);
                border: 1px solid rgba(255, 255, 255, 0.18);
                border-radius: 999px;
                padding: 4px 8px;
                font-size: 10px;
            }
            QLabel#statusBadge {
                background: #e5e7eb;
                color: #374151;
                border-radius: 999px;
                padding: 3px 7px;
                font-size: 10px;
                font-weight: 700;
            }
            QLabel#sectionLabel {
                font-size: 14px; font-weight: 700; color: #31435f; margin-top: 1px;
            }
            QLabel#infoBox {
                color: #31435f; background: #efe7d9; border: 1px solid #d9d1c3;
                border-radius: 7px; padding: 5px 7px;
            }
            QTextEdit, QTableWidget, QLineEdit, QPlainTextEdit, QSpinBox, QTabWidget::pane {
                background: #fffdf8; border: 1px solid #d9d1c3; border-radius: 7px;
                font-size: 12px;
            }
            QTextEdit, QLineEdit, QPlainTextEdit, QSpinBox, QTableWidget { padding: 6px; }
            QLineEdit, QComboBox { min-height: 32px; }
            QTabBar::tab {
                min-height: 24px;
                padding: 4px 10px;
                margin-right: 2px;
            }
            QTabBar::tab:selected {
                font-weight: 700;
            }
            QTextEdit { font-family: Consolas, 'Courier New', monospace; }
            QTableWidget { gridline-color: #e8e0d4; }
            QHeaderView::section {
                background: #e7e0d3; color: #1f2a44; padding: 7px; border: none;
                border-bottom: 1px solid #d9d1c3; font-weight: 600;
            }
            QPushButton {
                background: #1f6f78; color: white; border: none; border-radius: 8px;
                min-height: 30px; padding: 6px 10px; font-weight: 600;
            }
            QPushButton:hover { background: #195c64; }
            QPushButton:checked { background: #31435f; }
            QPushButton#primaryButton {
                background: #b8583c;
                color: white;
                border: none;
                border-radius: 9px;
                min-height: 30px;
                padding: 6px 12px;
                font-weight: 700;
            }
            QPushButton#primaryButton:hover {
                background: #9e4a31;
            }
            QPushButton#compactActionButton {
                background: #f2eadc;
                color: #21404d;
                border: 1px solid #d8ccba;
                border-radius: 999px;
                min-height: 28px;
                padding: 4px 10px;
                font-size: 11px;
                font-weight: 700;
            }
            QPushButton#compactActionButton:hover {
                background: #eadfcf;
            }
            QPushButton#primaryActionButton {
                background: #1f6f78;
                color: white;
                border: none;
                border-radius: 999px;
                min-height: 30px;
                padding: 5px 14px;
                font-size: 11px;
                font-weight: 700;
            }
            QPushButton#primaryActionButton:hover {
                background: #195c64;
            }
            QToolBar {
                background: #e7e0d3;
                spacing: 8px;
                padding: 6px 8px;
                border: none;
            }
            QMenuBar { background: #e7e0d3; }
            QMenu {
                background: #fffaf1;
                border: 1px solid #d8ccba;
                padding: 6px;
            }
            QMenu::item {
                padding: 7px 16px;
                border-radius: 8px;
            }
            QMenu::item:selected {
                background: #efe7d9;
            }
            QTabBar::tab {
                background: #e7e0d3; color: #1f2a44; padding: 10px 14px; margin-right: 6px;
                border-top-left-radius: 10px; border-top-right-radius: 10px;
            }
            QTabBar::tab:selected { background: #fffdf8; }
            QScrollArea { background: transparent; border: none; }
            QProgressBar {
                background: rgba(255, 255, 255, 0.16);
                border: 1px solid rgba(255, 255, 255, 0.18);
                border-radius: 8px;
                min-height: 12px;
            }
            QProgressBar::chunk {
                background: #f4c95d;
                border-radius: 7px;
            }
        """

    def _apply_initial_layout_defaults(self) -> None:
        screen = self.screen() or QApplication.primaryScreen()
        available_height = screen.availableGeometry().height() if screen is not None else self.height()
        available_width = screen.availableGeometry().width() if screen is not None else self.width()
        target_height = min(max(available_height, 840), 900)
        target_width = min(max(available_width, 1440), 1600)
        if hasattr(self, "workflow_splitter"):
            library_width = int(target_width * 0.5)
            editor_width = max(target_width - library_width, 600)
            self.workflow_splitter.setSizes([library_width, editor_width])
        if hasattr(self, "workflow_left_splitter"):
            details_width = int(library_width * 0.54)
            browser_width = max(library_width - details_width, 320)
            self.workflow_left_splitter.setSizes([details_width, browser_width])
        if hasattr(self, "execution_splitter"):
            runs_width = int(target_width * 0.5)
            detail_width = max(target_width - runs_width, 420)
            self.execution_splitter.setSizes([runs_width, detail_width])

    def _save_ui_state(self) -> None:
        self.settings.setValue("window/geometry", self.saveGeometry())
        self.settings.setValue("tabs/current_index", self.tabs.currentIndex())
        self.settings.setValue("splitters/workflow", self.workflow_splitter.sizes())
        self.settings.setValue("splitters/workflow_left", self.workflow_left_splitter.sizes())
        self.settings.setValue("splitters/execution", self.execution_splitter.sizes())
        self.settings.setValue("filters/workflow_search", self.workflow_search_input.text())
        self.settings.setValue("filters/execution_status", self.execution_status_filter.currentText())
        self.settings.setValue("filters/execution_workflow", self.execution_workflow_filter.currentText())
        self.settings.setValue("filters/execution_device", self.execution_device_filter.currentText())
        self.settings.setValue("filters/execution_error_code", self.execution_error_code_filter.currentText())
        self.settings.setValue("filters/execution_error_category", self.execution_error_category_filter.currentText())
        self.settings.setValue("filters/execution_preset", self._execution_filter_preset_value())
        self.settings.setValue("filters/step_search", self.execution_step_search_input.text())
        self.settings.setValue("filters/step_status", self.execution_step_status_filter.currentText())
        self.settings.setValue("filters/step_error_code", self.execution_step_error_code_filter.currentText())
        self.settings.setValue("filters/step_error_category", self.execution_step_error_category_filter.currentText())
        self.settings.setValue("filters/log_search", self.execution_log_search_input.text())
        self.settings.setValue("filters/log_level", self.execution_log_level_filter.currentText())
        self.settings.setValue("filters/log_error_code", self.execution_log_error_code_filter.currentText())
        self.settings.setValue("filters/log_error_category", self.execution_log_error_category_filter.currentText())
        self.settings.setValue("filters/compare_history_search", self.execution_compare_history_search.text())
        self.settings.setValue("filters/compare_history_status", self.execution_compare_history_status_filter.currentText())
        self.settings.setValue("filters/compare_history_sort", self.execution_compare_history_sort_filter.currentText())
        self.settings.setValue("filters/artifact_search", self.execution_artifact_search_input.text())
        self.settings.setValue("filters/artifact_type", self.execution_artifact_type_filter.currentText())
        self.settings.setValue("executions/auto_refresh", self.execution_auto_refresh_enabled)
        self.settings.setValue("executions/pinned_compare_target_id", self.pinned_compare_target_id if self.pinned_compare_target_id is not None else "")

    def _restore_ui_state(self) -> None:
        geometry = self.settings.value("window/geometry")
        if geometry is not None:
            if isinstance(geometry, (bytes, bytearray)):
                geometry = QByteArray(geometry)
            self.restoreGeometry(geometry)

        self._restore_splitter_sizes(self.workflow_splitter, self.settings.value("splitters/workflow"))
        self._restore_splitter_sizes(self.workflow_left_splitter, self.settings.value("splitters/workflow_left"))
        self._restore_splitter_sizes(self.execution_splitter, self.settings.value("splitters/execution"))

        tab_index = self.settings.value("tabs/current_index")
        if tab_index is not None:
            try:
                self.tabs.setCurrentIndex(int(tab_index))
            except (TypeError, ValueError):
                pass

        self.workflow_search_input.setText(str(self.settings.value("filters/workflow_search", "")))

        self.execution_auto_refresh_enabled = str(self.settings.value("executions/auto_refresh", "true")).lower() in {"true", "1"}
        self._update_execution_auto_refresh_button()
        pinned_compare_target_id = self.settings.value("executions/pinned_compare_target_id", "")
        try:
            self.pinned_compare_target_id = int(pinned_compare_target_id) if str(pinned_compare_target_id).strip() else None
        except (TypeError, ValueError):
            self.pinned_compare_target_id = None

        self._restore_combo_text(self.execution_status_filter, str(self.settings.value("filters/execution_status", "All statuses")))
        self._restore_combo_text(self.execution_workflow_filter, str(self.settings.value("filters/execution_workflow", "All workflows")))
        self._restore_combo_text(self.execution_device_filter, str(self.settings.value("filters/execution_device", "All devices")))
        self._restore_combo_text(
            self.execution_error_code_filter,
            str(self.settings.value("filters/execution_error_code", "All error codes")),
        )
        self._restore_combo_text(
            self.execution_error_category_filter,
            str(self.settings.value("filters/execution_error_category", "All error categories")),
        )
        self._set_execution_filter_preset(
            str(self.settings.value("filters/execution_preset", "Custom")),
            sync_controls=False,
            apply_filters=False,
        )

        self._apply_workflow_filters()
        self._apply_execution_filters()

        self._restore_combo_text(self.execution_step_status_filter, str(self.settings.value("filters/step_status", "All step statuses")))
        self._restore_combo_text(
            self.execution_step_error_code_filter,
            str(self.settings.value("filters/step_error_code", "All step error codes")),
        )
        self._restore_combo_text(
            self.execution_step_error_category_filter,
            str(self.settings.value("filters/step_error_category", "All step error categories")),
        )
        self._restore_combo_text(self.execution_log_level_filter, str(self.settings.value("filters/log_level", "All log levels")))
        self._restore_combo_text(
            self.execution_log_error_code_filter,
            str(self.settings.value("filters/log_error_code", "All log error codes")),
        )
        self._restore_combo_text(
            self.execution_log_error_category_filter,
            str(self.settings.value("filters/log_error_category", "All log error categories")),
        )
        self._restore_combo_text(self.execution_artifact_type_filter, str(self.settings.value("filters/artifact_type", "All artifact types")))
        self.execution_step_search_input.setText(str(self.settings.value("filters/step_search", "")))
        self.execution_log_search_input.setText(str(self.settings.value("filters/log_search", "")))
        self.execution_compare_history_search.setText(str(self.settings.value("filters/compare_history_search", "")))
        self._pending_compare_history_status = str(self.settings.value("filters/compare_history_status", "All statuses"))
        self._pending_compare_history_sort = str(self.settings.value("filters/compare_history_sort", "Newest first"))
        self.execution_artifact_search_input.setText(str(self.settings.value("filters/artifact_search", "")))
        self._sync_execution_auto_refresh_timer()

    def _restore_splitter_sizes(self, splitter: QSplitter, value) -> None:
        if value is None:
            return
        try:
            sizes = [int(item) for item in value]
        except TypeError:
            return
        if sizes:
            splitter.setSizes(sizes)

    def _restore_combo_text(self, combo: QComboBox, text: str) -> None:
        index = combo.findText(text)
        if index >= 0:
            combo.setCurrentIndex(index)

    def closeEvent(self, event) -> None:
        if self.active_runtime_thread is not None and not self._confirm_action(
            "Execution In Progress",
            "A workflow is still running. Close the app anyway?",
        ):
            event.ignore()
            return
        self._save_ui_state()
        super().closeEvent(event)

    def _build_statusbar(self) -> None:
        statusbar = QStatusBar(self)
        statusbar.showMessage("Ready")
        self.setStatusBar(statusbar)

    def _load_preferences(self) -> None:
        migrated = self.settings.migrate_from_legacy_qsettings()
        if migrated:
            logger.info("Migrated legacy QSettings into SQLite-backed settings store")
        self.execution_auto_refresh_enabled = str(
            self.settings.value("executions/auto_refresh", "true")
        ).lower() in {"true", "1"}
        interval_seconds = int(self.settings.value("executions/auto_refresh_seconds", self.default_runtime_settings["auto_refresh_seconds"]) or self.default_runtime_settings["auto_refresh_seconds"])
        self.execution_auto_refresh_timer.setInterval(max(1, interval_seconds) * 1000)
        recovery_interval_seconds = int(self.settings.value("executions/recovery_interval_seconds", self.default_runtime_settings["recovery_interval_seconds"]) or self.default_runtime_settings["recovery_interval_seconds"])
        self.execution_recovery_timer.setInterval(max(5, recovery_interval_seconds) * 1000)
        self.execution_focus_on_run = str(
            self.settings.value("ui/focus_execution_tab_on_run", "true")
        ).lower() in {"true", "1"}
        self.show_onboarding_on_startup = str(
            self.settings.value("ui/show_onboarding_on_startup", "true")
        ).lower() in {"true", "1"}
        self.default_window_width = int(self.settings.value("window/default_width", 1600) or 1600)
        self.default_window_height = int(self.settings.value("window/default_height", 900) or 900)
        self.resize(self.default_window_width, self.default_window_height)
        self.config.apply_overrides(
            {
                "app_name": self.settings.value("runtime/app_name", self.config.app_name),
                "app_env": self.settings.value("runtime/app_env", self.config.app_env),
                "adb_path": self.settings.value("runtime/adb_path", self.config.adb_path),
                "data_dir": self.settings.value("runtime/data_dir", str(self.config.data_dir.relative_to(self.config.project_root))),
                "log_dir": self.settings.value("runtime/log_dir", str(self.config.log_dir.relative_to(self.config.project_root))),
                "artifact_dir": self.settings.value("runtime/artifact_dir", str(self.config.artifact_dir.relative_to(self.config.project_root))),
            }
        )
        self.setWindowTitle(self.config.app_name)

    def _show_message(self, icon, title: str, message: str, *, detail: str | None = None) -> None:
        dialog = QMessageBox(self)
        dialog.setIcon(icon)
        dialog.setWindowTitle(title)
        dialog.setText(message)
        if detail:
            dialog.setDetailedText(detail)
        dialog.exec()

    def _show_info(self, title: str, message: str) -> None:
        self._show_message(QMessageBox.Information, title, message)

    def _show_warning(self, title: str, message: str, *, detail: str | None = None) -> None:
        self._show_message(QMessageBox.Warning, title, message, detail=detail)

    def _show_error(self, title: str, message: str, *, detail: str | None = None) -> None:
        self._show_message(QMessageBox.Critical, title, message, detail=detail)

    def _confirm_action(self, title: str, message: str) -> bool:
        answer = QMessageBox.question(self, title, message)
        return answer == QMessageBox.Yes

    def _set_runtime_banner(
        self,
        label: str,
        *,
        state: str,
        progress_value: int,
        progress_max: int = 100,
    ) -> None:
        self.active_runtime_label = label
        self.runtime_state_chip.setText(state)
        self.runtime_progress_label.setText(label)
        self.runtime_progress_bar.setMaximum(max(0, progress_max))
        self.runtime_progress_bar.setValue(max(0, progress_value))
        state_key = state.strip().lower()
        if state_key in {"running", "starting"}:
            self.runtime_state_chip.setStyleSheet("background:#dbeafe;color:#1d4ed8;border-radius:12px;padding:5px 10px;font-weight:600;")
        elif state_key in {"cancel requested", "cancel_requested"}:
            self.runtime_state_chip.setStyleSheet("background:#fef3c7;color:#92400e;border-radius:12px;padding:5px 10px;font-weight:600;")
        elif state_key in {"succeeded", "completed", "ready"}:
            self.runtime_state_chip.setStyleSheet("background:#dcfce7;color:#0f766e;border-radius:12px;padding:5px 10px;font-weight:600;")
        elif state_key in {"succeeded_with_errors", "completed_with_errors"}:
            self.runtime_state_chip.setStyleSheet("background:#f5e6c8;color:#7a5a1f;border-radius:12px;padding:5px 10px;font-weight:600;")
        elif state_key in {"cancelled"}:
            self.runtime_state_chip.setStyleSheet("background:#fee2e2;color:#b91c1c;border-radius:12px;padding:5px 10px;font-weight:600;")
        elif state_key in {"failed", "error"}:
            self.runtime_state_chip.setStyleSheet("background:#fee2e2;color:#b91c1c;border-radius:12px;padding:5px 10px;font-weight:600;")
        else:
            self.runtime_state_chip.setStyleSheet("background:#e5e7eb;color:#374151;border-radius:12px;padding:5px 10px;font-weight:600;")

    def _set_running_ui_state(self, active: bool, *, label: str = "") -> None:
        controls = [
            getattr(self, "quick_refresh_devices_button", None),
            getattr(self, "quick_refresh_executions_button", None),
            getattr(self, "quick_run_button", None),
            getattr(self, "run_selected_step_button", None),
            getattr(self, "refresh_executions_button", None),
            getattr(self, "refresh_devices_button", None),
            getattr(self, "execution_auto_refresh_button", None),
        ]
        actions = [
            getattr(self, "run_workflow_action", None),
            getattr(self, "refresh_devices_action", None),
            getattr(self, "refresh_executions_action", None),
        ]
        for widget in controls:
            if widget is not None:
                widget.setEnabled(not active)
        for action in actions:
            if action is not None:
                action.setEnabled(not active)

        if active:
            QApplication.setOverrideCursor(QCursor(Qt.WaitCursor))
        else:
            while QApplication.overrideCursor() is not None:
                QApplication.restoreOverrideCursor()
        if active:
            self._set_runtime_banner(label or "Running execution...", state="Running", progress_value=10, progress_max=0)
            self.statusBar().showMessage(label or "Running execution...")

    def _run_background_task(self, *, label: str, task_callable, on_success) -> None:
        if self.active_runtime_thread is not None:
            self._show_info("Execution Runner", "A run is already in progress. Please wait for it to finish.")
            return

        thread = QThread(self)
        worker = BackgroundTaskWorker(task_callable)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_execution_progress_event, Qt.QueuedConnection)
        worker.finished.connect(self._on_background_task_finished, Qt.QueuedConnection)
        worker.failed.connect(self._on_background_task_failed, Qt.QueuedConnection)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)

        self.active_runtime_thread = thread
        self.active_runtime_worker = worker
        self.active_runtime_success_handler = on_success
        self.active_runtime_error_label = label
        self._set_running_ui_state(True, label=label)
        thread.start()

    def _on_background_task_finished(self, result) -> None:
        on_success = self.active_runtime_success_handler
        self._cleanup_background_task()
        try:
            if on_success is not None:
                on_success(result)
        finally:
            self._set_running_ui_state(False)

    def _on_background_task_failed(self, error: str) -> None:
        label = self.active_runtime_error_label or "Execution Runner"
        self._cleanup_background_task()
        self._set_running_ui_state(False)
        self._load_executions()
        self._set_runtime_banner(f"{label} failed: {error}", state="Error", progress_value=0)
        self._show_error("Execution Runner", f"{label} failed.", detail=error)
        self.statusBar().showMessage(f"{label} failed", 5000)
        self.log_view.append(f"[runner] {label} failed: {error}")

    def _cleanup_background_task(self) -> None:
        thread = self.active_runtime_thread
        try:
            if thread is not None:
                thread.quit()
                if QThread.currentThread() != thread:
                    thread.wait(2000)
        finally:
            self.active_runtime_thread = None
            self.active_runtime_worker = None
            self.active_runtime_success_handler = None
            self.active_runtime_error_label = ""

    def _show_settings_dialog(self) -> None:
        dialog = SettingsDialog(
            self,
            config=self.config,
            db_path=Path(self.db_runtime.path),
            log_file=self.log_file,
            auto_refresh_seconds=max(1, self.execution_auto_refresh_timer.interval() // 1000),
            recovery_interval_seconds=max(5, self.execution_recovery_timer.interval() // 1000),
            stale_timeout_seconds=int(self.settings.value("executions/stale_timeout_seconds", self.default_runtime_settings["stale_timeout_seconds"]) or self.default_runtime_settings["stale_timeout_seconds"]),
            focus_execution_tab=self.execution_focus_on_run,
            show_onboarding_on_startup=self.show_onboarding_on_startup,
            window_width=self.default_window_width,
            window_height=self.default_window_height,
        )
        dialog.import_button.clicked.connect(lambda: self._on_settings_import(dialog))
        dialog.export_button.clicked.connect(lambda: self._on_settings_export(dialog))
        dialog.reset_defaults_button.clicked.connect(lambda: self._on_settings_reset_defaults(dialog))
        if dialog.exec() != QDialog.Accepted:
            return
        self.execution_auto_refresh_timer.setInterval(dialog.auto_refresh_seconds_input.value() * 1000)
        self.execution_recovery_timer.setInterval(dialog.recovery_interval_seconds_input.value() * 1000)
        self.execution_focus_on_run = dialog.focus_execution_tab_checkbox.isChecked()
        self.show_onboarding_on_startup = dialog.show_onboarding_checkbox.isChecked()
        self.default_window_width = dialog.default_window_width_input.value()
        self.default_window_height = dialog.default_window_height_input.value()
        self.config.apply_overrides(
            {
                "app_name": dialog.app_name_input.text().strip() or self.config.app_name,
                "app_env": dialog.app_env_input.text().strip() or self.config.app_env,
                "adb_path": dialog.adb_path_input.text().strip() or self.config.adb_path,
                "data_dir": dialog.data_dir_input.text().strip() or str(self.config.data_dir.relative_to(self.config.project_root)),
                "log_dir": dialog.log_dir_input.text().strip() or str(self.config.log_dir.relative_to(self.config.project_root)),
                "artifact_dir": dialog.artifact_dir_input.text().strip() or str(self.config.artifact_dir.relative_to(self.config.project_root)),
            }
        )
        self.setWindowTitle(self.config.app_name)
        self.settings.setValue("executions/auto_refresh_seconds", dialog.auto_refresh_seconds_input.value())
        self.settings.setValue("executions/recovery_interval_seconds", dialog.recovery_interval_seconds_input.value())
        self.settings.setValue("executions/stale_timeout_seconds", dialog.stale_timeout_seconds_input.value())
        self.settings.setValue("ui/focus_execution_tab_on_run", self.execution_focus_on_run)
        self.settings.setValue("ui/show_onboarding_on_startup", self.show_onboarding_on_startup)
        self.settings.setValue("window/default_width", self.default_window_width)
        self.settings.setValue("window/default_height", self.default_window_height)
        self.settings.setValue("runtime/app_name", self.config.app_name)
        self.settings.setValue("runtime/app_env", self.config.app_env)
        self.settings.setValue("runtime/adb_path", self.config.adb_path)
        self.settings.setValue("runtime/data_dir", str(self.config.data_dir.relative_to(self.config.project_root)))
        self.settings.setValue("runtime/log_dir", str(self.config.log_dir.relative_to(self.config.project_root)))
        self.settings.setValue("runtime/artifact_dir", str(self.config.artifact_dir.relative_to(self.config.project_root)))
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        self.config.log_dir.mkdir(parents=True, exist_ok=True)
        self.config.artifact_dir.mkdir(parents=True, exist_ok=True)
        self._refresh_header_runtime_chips()
        self._sync_execution_auto_refresh_timer()
        self.runtime_progress_label.setText(f"ADB {Path(self.config.adb_path).name} ready")
        self.statusBar().showMessage("Settings saved", 3000)
        self.log_view.append("[settings] UI settings updated. Some path changes are fully applied on the next launch.")

    def _on_settings_export(self, dialog: SettingsDialog) -> None:
        default_path = str(self.config.artifact_dir / "desktop-settings.json")
        target_path, _ = QFileDialog.getSaveFileName(
            self,
            "Export Settings",
            default_path,
            "JSON Files (*.json);;All Files (*)",
        )
        if not target_path:
            return
        for key, value in dialog.current_values().items():
            self.settings.setValue(key, value)
        output_path = self.settings.export_to_file(target_path)
        self.statusBar().showMessage("Settings exported", 3000)
        self.log_view.append(f"[settings] Exported settings to {output_path}")

    def _on_settings_import(self, dialog: SettingsDialog) -> None:
        source_path, _ = QFileDialog.getOpenFileName(
            self,
            "Import Settings",
            str(self.config.artifact_dir),
            "JSON Files (*.json);;All Files (*)",
        )
        if not source_path:
            return
        try:
            payload = self.settings.import_from_file(source_path)
        except (ValueError, json.JSONDecodeError) as exc:
            self._show_warning("Settings Import", str(exc))
            return
        dialog.apply_values(payload)
        self.statusBar().showMessage("Settings imported into the dialog", 3000)
        self.log_view.append(f"[settings] Imported settings from {source_path}")

    def _on_settings_reset_defaults(self, dialog: SettingsDialog) -> None:
        if not self._confirm_action("Reset Settings", "Reset the settings form back to the app defaults?"):
            return
        dialog.apply_values(
            {
                "executions/auto_refresh_seconds": self.default_runtime_settings["auto_refresh_seconds"],
                "ui/focus_execution_tab_on_run": self.default_runtime_settings["focus_execution_tab"],
                "ui/show_onboarding_on_startup": self.default_runtime_settings["show_onboarding"],
                "window/default_width": self.default_runtime_settings["window_width"],
                "window/default_height": self.default_runtime_settings["window_height"],
                "runtime/app_name": self.default_runtime_settings["app_name"],
                "runtime/app_env": self.default_runtime_settings["app_env"],
                "runtime/adb_path": self.default_runtime_settings["adb_path"],
                "runtime/data_dir": self.default_runtime_settings["data_dir"],
                "runtime/log_dir": self.default_runtime_settings["log_dir"],
                "runtime/artifact_dir": self.default_runtime_settings["artifact_dir"],
            }
        )
        self.statusBar().showMessage("Settings form reset to defaults", 3000)

    def _maybe_show_welcome_dialog(self) -> None:
        if self.show_onboarding_on_startup:
            self._show_welcome_dialog()

    def _refresh_header_runtime_chips(self) -> None:
        self.setWindowTitle(self.config.app_name)
        if hasattr(self, "app_title_label"):
            self.app_title_label.setText(self.config.app_name)
        if hasattr(self, "env_chip"):
            self.env_chip.setText(f"Environment: {self.config.app_env}")
        if hasattr(self, "adb_chip"):
            self.adb_chip.setText(f"ADB: {Path(self.config.adb_path).name}")

    def _show_welcome_dialog(self) -> None:
        dialog = WelcomeDialog(self, show_on_startup=self.show_onboarding_on_startup)
        result = dialog.exec()
        self.show_onboarding_on_startup = dialog.show_on_startup_checkbox.isChecked()
        self.settings.setValue("ui/show_onboarding_on_startup", self.show_onboarding_on_startup)
        if result == 101:
            self.tabs.setCurrentWidget(self.devices_tab)
        elif result == 102:
            self.tabs.setCurrentWidget(self.workflow_tab)

    def _load_initial_devices(self) -> None:
        devices = self.device_service.list_devices()
        self._populate_device_table(devices)
        self._update_device_summary(devices)
        self._refresh_execution_filter_options()
        if devices:
            self.log_view.append(f"[devices] Loaded {len(devices)} device(s) from local database.")
        else:
            self.log_view.append("[devices] No devices stored yet. Use Refresh Devices to query ADB.")

    def _load_workflows(self) -> None:
        workflows = self.workflow_service.list_workflows()
        self.workflow_cache = workflows
        self._apply_workflow_filters()
        self._refresh_execution_filter_options()
        if workflows:
            self.log_view.append(f"[workflows] Loaded {len(workflows)} workflow(s) from local database.")
        else:
            self.log_view.append("[workflows] No workflows stored yet. Use the form below to create one.")
        self._populate_step_table([])
        self.step_summary.setText("0 steps")

    def _apply_workflow_filters(self) -> None:
        if not hasattr(self, "workflow_table"):
            return
        search_text = self.workflow_search_input.text().strip().lower() if hasattr(self, "workflow_search_input") else ""
        filtered = [
            workflow
            for workflow in self.workflow_cache
            if not search_text
            or search_text in workflow.name.lower()
            or search_text in (workflow.description or "").lower()
        ]
        self._populate_workflow_table(filtered)
        if len(filtered) == len(self.workflow_cache):
            self.workflow_summary.setText(f"{len(filtered)} workflows")
        else:
            self.workflow_summary.setText(f"{len(filtered)}/{len(self.workflow_cache)} workflows")


    def _load_executions(self) -> None:
        executions = self.execution_service.list_executions()
        self.execution_cache = executions
        self._refresh_execution_filter_options()
        self._apply_execution_filters()
        self._refresh_runtime_banner_from_execution_cache()
        self._sync_execution_auto_refresh_timer()
        if executions:
            self.log_view.append(f"[executions] Loaded {len(executions)} execution(s) from local database.")
        else:
            self.log_view.append("[executions] No executions stored yet.")

    def _set_combo_items(self, combo: QComboBox, items: list[str], default_label: str) -> None:
        current_text = combo.currentText() if combo.count() else default_label
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(default_label)
        for item in items:
            combo.addItem(item)
        index = combo.findText(current_text)
        combo.setCurrentIndex(index if index >= 0 else 0)
        combo.blockSignals(False)

    def _execution_filter_preset_value(self) -> str:
        for name, button in self.execution_filter_chip_buttons.items():
            if button.isChecked():
                return name
        return "Custom"

    def _update_execution_filter_preset_chips(self) -> None:
        for name, button in self.execution_filter_chip_buttons.items():
            if button.isChecked():
                button.setStyleSheet(
                    "min-height: 26px; padding: 4px 10px; border-radius: 13px; "
                    "background: #2c7a84; color: white; border: 1px solid #25646d; font-weight: 700;"
                )
            else:
                button.setStyleSheet(
                    "min-height: 26px; padding: 4px 10px; border-radius: 13px; "
                    "background: #efe8de; color: #54493d; border: 1px solid #d8cbbc;"
                )

    def _set_execution_filter_preset(
        self,
        preset_name: str,
        *,
        sync_controls: bool,
        apply_filters: bool = True,
    ) -> None:
        normalized = preset_name if preset_name in self.execution_filter_chip_buttons else "Custom"
        self._execution_preset_syncing = True
        for name, button in self.execution_filter_chip_buttons.items():
            button.blockSignals(True)
            button.setChecked(name == normalized)
            button.blockSignals(False)
        self._update_execution_filter_preset_chips()
        if sync_controls:
            self._sync_execution_controls_from_preset(normalized)
        self._execution_preset_syncing = False
        if apply_filters:
            self._apply_execution_filters()

    def _sync_execution_controls_from_preset(self, preset_name: str) -> None:
        status_value = "All statuses"
        code_value = "All error codes"
        category_value = "All error categories"
        if preset_name == "Failures only":
            status_value = "Problem statuses"
        elif preset_name == "Timeouts only":
            status_value = "timed_out"
            code_value = "STEP_TIMEOUT"
            category_value = "timeout"
        elif preset_name == "Recovery issues":
            status_value = "Recovery statuses"
            code_value = "RUNNER_STALE"
            category_value = "recovery"
        self._restore_combo_text(self.execution_status_filter, status_value)
        self._restore_combo_text(self.execution_error_code_filter, code_value)
        self._restore_combo_text(self.execution_error_category_filter, category_value)

    def _on_execution_filter_preset_clicked(self, preset_name: str) -> None:
        self._set_execution_filter_preset(preset_name, sync_controls=True, apply_filters=True)

    def _apply_execution_error_quick_filter(self, category: str) -> None:
        self._set_execution_filter_preset("Custom", sync_controls=False, apply_filters=False)
        self._restore_combo_text(self.execution_status_filter, "All statuses")
        self._restore_combo_text(self.execution_error_code_filter, "All error codes")
        self._restore_combo_text(self.execution_error_category_filter, category)
        self._apply_execution_filters()
        self._select_first_execution_row()

    def _select_first_execution_row(self) -> None:
        if self.execution_table.rowCount() <= 0:
            self._clear_execution_log_view()
            return
        self.execution_table.setCurrentCell(0, 0)
        self.execution_table.selectRow(0)

    def _focus_execution_detail_error(self, *, code: bool = False, category: bool = False) -> None:
        execution = self._execution_cache_item(self._selected_execution_id_from_table() or -1)
        if execution is None:
            return
        if code and execution.error_code:
            self._restore_combo_text(self.execution_step_error_code_filter, execution.error_code)
            self._restore_combo_text(self.execution_log_error_code_filter, execution.error_code)
        if category and execution.error_category:
            self._restore_combo_text(self.execution_step_error_category_filter, execution.error_category)
            self._restore_combo_text(self.execution_log_error_category_filter, execution.error_category)
        self._apply_execution_detail_filters()
        self._focus_first_failed_step_and_log()

    def _infer_execution_filter_preset_from_controls(self) -> str:
        status_value = self.execution_status_filter.currentText() if self.execution_status_filter.count() else "All statuses"
        code_value = self.execution_error_code_filter.currentText() if self.execution_error_code_filter.count() else "All error codes"
        category_value = (
            self.execution_error_category_filter.currentText()
            if self.execution_error_category_filter.count()
            else "All error categories"
        )
        if status_value == "timed_out" and code_value == "STEP_TIMEOUT" and category_value == "timeout":
            return "Timeouts only"
        if status_value == "Recovery statuses" and code_value == "RUNNER_STALE" and category_value == "recovery":
            return "Recovery issues"
        if status_value == "Problem statuses" and code_value == "All error codes" and category_value == "All error categories":
            return "Failures only"
        return "Custom"

    def _refresh_execution_detail_filter_options(self) -> None:
        if not hasattr(self, "execution_step_error_category_filter"):
            return
        step_codes = sorted({item.error_code for item in self.execution_step_run_cache if item.error_code})
        step_categories = sorted({item.error_category for item in self.execution_step_run_cache if item.error_category})
        log_codes = sorted({item.error_code for item in self.execution_log_cache if item.error_code})
        log_categories = sorted({item.error_category for item in self.execution_log_cache if item.error_category})
        self._set_combo_items(
            self.execution_step_error_code_filter,
            step_codes,
            "All step error codes",
        )
        self._set_combo_items(
            self.execution_step_error_category_filter,
            step_categories,
            "All step error categories",
        )
        self._set_combo_items(
            self.execution_log_error_code_filter,
            log_codes,
            "All log error codes",
        )
        self._set_combo_items(
            self.execution_log_error_category_filter,
            log_categories,
            "All log error categories",
        )

    def _refresh_execution_filter_options(self) -> None:
        if not hasattr(self, "execution_status_filter"):
            return
        statuses = ["Problem statuses", "Recovery statuses"] + sorted({item.status for item in self.execution_cache if item.status})
        workflows = [workflow.name for workflow in self.workflow_service.list_workflows()]
        devices = [device.serial for device in self.device_service.list_devices()]
        error_codes = sorted({item.error_code for item in self.execution_cache if item.error_code})
        error_categories = sorted({item.error_category for item in self.execution_cache if item.error_category})
        self._set_combo_items(self.execution_status_filter, statuses, "All statuses")
        self._set_combo_items(self.execution_workflow_filter, workflows, "All workflows")
        self._set_combo_items(self.execution_device_filter, devices, "All devices")
        self._set_combo_items(self.execution_error_code_filter, error_codes, "All error codes")
        self._set_combo_items(self.execution_error_category_filter, error_categories, "All error categories")

    def _apply_execution_filters(self) -> None:
        if not hasattr(self, "execution_table"):
            return
        if not self._execution_preset_syncing:
            inferred = self._infer_execution_filter_preset_from_controls()
            for name, button in self.execution_filter_chip_buttons.items():
                checked = name == inferred
                if button.isChecked() != checked:
                    button.blockSignals(True)
                    button.setChecked(checked)
                    button.blockSignals(False)
            self._update_execution_filter_preset_chips()
        status_filter = self.execution_status_filter.currentText() if self.execution_status_filter.count() else "All statuses"
        workflow_filter = self.execution_workflow_filter.currentText() if self.execution_workflow_filter.count() else "All workflows"
        device_filter = self.execution_device_filter.currentText() if self.execution_device_filter.count() else "All devices"
        error_code_filter = (
            self.execution_error_code_filter.currentText()
            if self.execution_error_code_filter.count()
            else "All error codes"
        )
        error_category_filter = (
            self.execution_error_category_filter.currentText()
            if self.execution_error_category_filter.count()
            else "All error categories"
        )
        preset_filter = self._execution_filter_preset_value()

        filtered = [
            item
            for item in self.execution_cache
            if (
                status_filter == "All statuses"
                or (status_filter == "Problem statuses" and item.status in {"failed", "cancelled", "timed_out", "orphaned"})
                or (status_filter == "Recovery statuses" and item.status in {"orphaned", "cancel_requested"})
                or item.status == status_filter
            )
            and (workflow_filter == "All workflows" or item.workflow_name == workflow_filter)
            and (device_filter == "All devices" or (item.device_serial or "-") == device_filter)
            and (error_code_filter == "All error codes" or (item.error_code or "-") == error_code_filter)
            and (error_category_filter == "All error categories" or (item.error_category or "-") == error_category_filter)
            and self._matches_execution_preset(item, preset_filter)
        ]
        self._populate_execution_table(filtered)
        self._update_execution_summary(filtered)
        self._clear_execution_log_view()
    def _populate_device_table(self, devices: list[Device]) -> None:


        self.device_table.setRowCount(len(devices))
        for row, device in enumerate(devices):
            values = [
                device.serial,
                device.name or "-",
                device.status,
                self._format_datetime(device.last_seen_at),
                str(device.current_execution_id) if device.current_execution_id else "-",
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setTextAlignment(Qt.AlignVCenter | Qt.AlignLeft)
                self.device_table.setItem(row, col, item)
        if not devices:
            self.device_table.clearContents()

    def _populate_workflow_table(self, workflows: list[Workflow]) -> None:
        self.workflow_table.setRowCount(len(workflows))
        for row, workflow in enumerate(workflows):
            version_number = self.workflow_service.get_active_version_number(workflow)
            step_count = len(self.workflow_service.get_workflow_steps(workflow.id))
            values = [
                str(workflow.id),
                workflow.name,
                f"[v{version_number}]" if version_number is not None else "[-]",
                f"[{step_count} steps]",
                workflow.description or "-",
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setTextAlignment(Qt.AlignVCenter | (Qt.AlignCenter if col in {2, 3} else Qt.AlignLeft))
                if col == 2:
                    item.setData(Qt.UserRole, "#dbe7f6")
                    item.setData(Qt.UserRole + 1, "#24476b")
                if col == 3:
                    if step_count <= 3:
                        item.setData(Qt.UserRole, "#dcefee")
                        item.setData(Qt.UserRole + 1, "#214f57")
                    elif step_count <= 8:
                        item.setData(Qt.UserRole, "#f5e6c8")
                        item.setData(Qt.UserRole + 1, "#7a5a1f")
                    else:
                        item.setData(Qt.UserRole, "#f2d6d0")
                        item.setData(Qt.UserRole + 1, "#7c2f23")
                self.workflow_table.setItem(row, col, item)
        if not workflows:
            self.workflow_table.clearContents()

    def _populate_step_table(self, steps: list[WorkflowStep]) -> None:
        self.step_table.setRowCount(len(steps))
        for row, step in enumerate(steps):
            flow_hint = self._step_flow_hint(step)
            values = [
                str(step.position), step.step_key, step.step_type, flow_hint,
                str(step.timeout_seconds) if step.timeout_seconds else "-",
                str(step.retry_limit), step.on_error or "-",
                "yes" if step.capture_on_failure else "no",
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setTextAlignment(Qt.AlignVCenter | Qt.AlignLeft)
                if col == 0:
                    item.setData(Qt.UserRole, step.id)
                self.step_table.setItem(row, col, item)
        if not steps:
            self.step_table.clearContents()
        self._update_step_graph_preview(steps)

    def _step_flow_hint(self, step: WorkflowStep) -> str:
        params: dict[str, object] = {}
        if step.params_json:
            try:
                decoded = json.loads(step.params_json)
                if isinstance(decoded, dict):
                    params = decoded
            except Exception:
                return "invalid params"
        hints: list[str] = []
        if params.get("run_if") is not None:
            hints.append(f"run_if: {self._condition_hint(params.get('run_if'))}")
        if step.step_type == "branch":
            hints.append(
                f"branch: {self._condition_hint(params.get('condition'))} ? "
                f"{params.get('next_if_true') or '-'} : {params.get('next_if_false') or '-'}"
            )
        if step.step_type == "goto":
            hints.append(f"goto: {params.get('target_step') or '-'}")
        if params.get("next_on_success"):
            hints.append(f"success -> {params.get('next_on_success')}")
        if params.get("next_on_failure"):
            hints.append(f"failure -> {params.get('next_on_failure')}")
        if params.get("next_on_skip"):
            hints.append(f"skip -> {params.get('next_on_skip')}")
        return " | ".join(hints) if hints else "-"

    def _condition_hint(self, condition: object) -> str:
        if condition is None:
            return "-"
        if isinstance(condition, bool):
            return "true" if condition else "false"
        if isinstance(condition, str):
            return condition
        if not isinstance(condition, dict):
            return "custom"
        if condition.get("all") is not None:
            items = [self._condition_hint(item) for item in (condition.get("all") or [])]
            return "all(" + ", ".join(items) + ")"
        if condition.get("any") is not None:
            items = [self._condition_hint(item) for item in (condition.get("any") or [])]
            return "any(" + ", ".join(items) + ")"
        if condition.get("not") is not None:
            return "not(" + self._condition_hint(condition.get("not")) + ")"
        if condition.get("step_key"):
            if condition.get("output_key"):
                compare_name = next(
                    (name for name in ("equals", "not_equals", "contains", "truthy", "falsy") if name in condition),
                    "equals",
                )
                if compare_name in {"truthy", "falsy"}:
                    return f"{condition.get('step_key')}.{condition.get('output_key')} {compare_name}"
                return f"{condition.get('step_key')}.{condition.get('output_key')} {compare_name} {condition.get(compare_name)}"
            return f"{condition.get('step_key')} is {condition.get('status', 'succeeded')}"
        if condition.get("status"):
            return f"previous is {condition.get('status')}"
        if condition.get("current_focus_contains"):
            return f"focus has '{condition.get('current_focus_contains')}'"
        if condition.get("app_running"):
            return f"app {condition.get('app_running')} running"
        if condition.get("screen_on") is not None:
            return f"screen_on={condition.get('screen_on')}"
        if condition.get("network_ready") is not None:
            return f"network_ready={condition.get('network_ready')}"
        return "custom"

    def _update_step_graph_preview(self, steps: list[WorkflowStep]) -> None:
        if not hasattr(self, "step_graph_preview") or not hasattr(self, "step_graph_scene"):
            return
        self.current_step_graph_steps = list(steps)
        self.current_graph_layout_overrides = self._load_graph_layout_overrides(self.selected_workflow_id)
        self.step_graph_scene.clear()
        if not steps:
            self.step_graph_preview.set_node_regions({})
            self.step_graph_preview.set_node_tooltips({})
            self.step_graph_preview.set_edge_regions([])
            text_item = self.step_graph_scene.addText("No steps yet.\nAdd steps to see a quick path preview.")
            text_item.setDefaultTextColor(QColor("#6b7280"))
            self.step_graph_scene.setSceneRect(QRectF(0, 0, 420, 90))
            return
        node_width = 172.0
        node_height = 36.0
        gap_x = 42.0
        y = 26.0
        node_centers: list[QPointF] = []
        step_targets: dict[str, int] = {step.step_key: idx for idx, step in enumerate(steps)}
        node_regions: dict[int, QRectF] = {}
        node_tooltips: dict[int, str] = {}
        edge_regions: list[dict[str, object]] = []

        for index, step in enumerate(steps):
            default_x = 24.0 + index * (node_width + gap_x)
            default_y = y
            override = self.current_graph_layout_overrides.get(step.step_key, {})
            x = float(override.get("x", default_x))
            node_y = float(override.get("y", default_y))
            rect = QRectF(x, node_y, node_width, node_height)
            params = self._safe_decode_step_params(step.params_json)
            color = QColor("#dbe7f6")
            border = QColor("#6f8fb2")
            title_color = QColor("#1f2937")
            meta_color = QColor("#6b7280")
            if step.step_type == "branch":
                color = QColor("#f5e6c8")
                border = QColor("#c58d35")
            elif step.step_type == "goto":
                color = QColor("#e5def8")
                border = QColor("#8167bb")
            elif params.get("run_if") is not None:
                color = QColor("#dcefee")
                border = QColor("#3b8b95")
            if self.selected_step_id == getattr(step, "id", None):
                color = color.lighter(112)
                border = QColor("#0f766e")
                title_color = QColor("#0f172a")
                meta_color = QColor("#115e59")
            self.step_graph_scene.addRect(rect, QPen(border, 2.2 if self.selected_step_id == getattr(step, "id", None) else 1.2), color)
            title_item = self.step_graph_scene.addText(f"{step.position}. {step.step_key}")
            title_item.setDefaultTextColor(title_color)
            if self.selected_step_id == getattr(step, "id", None):
                title_font = title_item.font()
                title_font.setBold(True)
                title_item.setFont(title_font)
            title_item.setPos(x + 8, node_y + 3)
            meta_item = self.step_graph_scene.addText(step.step_type)
            meta_item.setDefaultTextColor(meta_color)
            meta_item.setScale(0.9)
            meta_item.setPos(x + 8, node_y + 18)
            node_centers.append(QPointF(rect.center().x(), rect.center().y()))
            if getattr(step, "id", None) is not None:
                step_params = self._safe_decode_step_params(step.params_json)
                flow_hint = self._step_flow_hint(step)
                tooltip_lines = [
                    f"{step.step_key}",
                    f"Type: {step.step_type}",
                    f"Retry: {int(step.retry_limit or 0)}",
                    f"Timeout: {int(step.timeout_seconds or 0)}s" if step.timeout_seconds else "Timeout: -",
                    f"Flow: {flow_hint}",
                ]
                node_regions[int(step.id)] = rect
                node_tooltips[int(step.id)] = "\n".join(tooltip_lines)

        for index, step in enumerate(steps):
            params = self._safe_decode_step_params(step.params_json)
            graph_labels = params.get("graph_labels") if isinstance(params.get("graph_labels"), dict) else {}
            default_target = index + 1 if index + 1 < len(steps) else None
            edges: list[tuple[int | None, str, QColor, str, bool, str]] = []
            if params.get("run_if") is not None:
                label = f"if {self._condition_hint(params.get('run_if'))}"
                edges.append((default_target, label, QColor("#3b8b95"), "Run If", False, "run_if"))
            if step.step_type == "branch":
                edges.append((self._resolve_graph_target(params.get("next_if_true"), step_targets, len(steps), default_target), str(graph_labels.get("next_if_true") or "true"), QColor("#2f7f89"), "Branch True", bool(params.get("next_if_true")), "next_if_true"))
                edges.append((self._resolve_graph_target(params.get("next_if_false"), step_targets, len(steps), default_target), str(graph_labels.get("next_if_false") or "false"), QColor("#b45309"), "Branch False", bool(params.get("next_if_false")), "next_if_false"))
            elif step.step_type == "goto":
                edges.append((self._resolve_graph_target(params.get("target_step"), step_targets, len(steps), default_target), str(graph_labels.get("target_step") or "goto"), QColor("#7c3aed"), "Goto Target", bool(params.get("target_step")), "target_step"))
            else:
                edges.append((self._resolve_graph_target(params.get("next_on_success"), step_targets, len(steps), default_target), str(graph_labels.get("next_on_success") or "ok"), QColor("#64748b"), "Next On Success", bool(params.get("next_on_success")), "next_on_success"))
                if params.get("next_on_failure"):
                    edges.append((self._resolve_graph_target(params.get("next_on_failure"), step_targets, len(steps), default_target), str(graph_labels.get("next_on_failure") or "fail"), QColor("#b91c1c"), "Next On Failure", True, "next_on_failure"))
                if params.get("next_on_skip"):
                    edges.append((self._resolve_graph_target(params.get("next_on_skip"), step_targets, len(steps), default_target), str(graph_labels.get("next_on_skip") or "skip"), QColor("#b45309"), "Next On Skip", True, "next_on_skip"))
            for edge_offset, (target_index, label, color, mode, explicit, param_key) in enumerate(edges):
                if target_index is None:
                    continue
                edge_render = self._draw_graph_edge(node_centers, index, target_index, label, color, edge_offset, explicit=bool(explicit))
                source_step_id = int(getattr(step, "id", 0) or 0)
                target_step_key = steps[target_index].step_key if 0 <= target_index < len(steps) else ""
                edge_regions.append(
                    {
                        "rect": edge_render["rect"].adjusted(-6, -6, 6, 6),
                        "meta": {
                            "source_step_id": source_step_id,
                            "source_step_key": step.step_key,
                            "target_step_key": target_step_key,
                            "mode": mode,
                            "label": label,
                            "explicit": bool(explicit),
                            "param_key": param_key,
                        },
                        "line_items": edge_render["line_items"],
                        "arrow_item": edge_render["arrow_item"],
                        "label_item": edge_render["label_item"],
                        "base_pen": edge_render["base_pen"],
                        "hover_pen": edge_render["hover_pen"],
                        "selected_pen": edge_render["selected_pen"],
                        "base_brush": edge_render["base_brush"],
                        "hover_brush": edge_render["hover_brush"],
                        "selected_brush": edge_render["selected_brush"],
                        "base_text_color": edge_render["base_text_color"],
                        "hover_text_color": edge_render["hover_text_color"],
                        "selected_text_color": edge_render["selected_text_color"],
                    }
                )
        max_x = max((rect.x() + rect.width()) for rect in node_regions.values()) if node_regions else 420.0
        max_y = max((rect.y() + rect.height()) for rect in node_regions.values()) if node_regions else 120.0
        self.step_graph_scene.setSceneRect(QRectF(0, 0, max(max_x + 48.0, 420.0), max(max_y + 54.0, 138.0)))
        self.step_graph_preview.set_node_regions(node_regions)
        self.step_graph_preview.set_node_tooltips(node_tooltips)
        self.step_graph_preview.set_edge_regions(edge_regions)
        self.step_graph_preview.fit_graph()
        self.step_graph_preview.animate_refresh()
        self._focus_selected_step_in_graph()

    def _safe_decode_step_params(self, raw: str | None) -> dict[str, object]:
        if not raw:
            return {}
        try:
            decoded = json.loads(raw)
        except Exception:
            return {}
        return decoded if isinstance(decoded, dict) else {}

    def _resolve_graph_target(
        self,
        target: object,
        step_targets: dict[str, int],
        step_count: int,
        default_target: int | None,
    ) -> int | None:
        if target in (None, "", 0):
            return default_target
        if isinstance(target, (int, float)):
            resolved = int(target) - 1
            return resolved if 0 <= resolved < step_count else default_target
        text = str(target).strip()
        if not text:
            return default_target
        if text.isdigit():
            resolved = int(text) - 1
            return resolved if 0 <= resolved < step_count else default_target
        return step_targets.get(text, default_target)

    def _draw_graph_edge(
        self,
        node_centers: list[QPointF],
        start_index: int,
        target_index: int,
        label: str,
        color: QColor,
        offset_seed: int,
        *,
        explicit: bool,
    ) -> dict[str, object]:
        start = node_centers[start_index]
        end = node_centers[target_index]
        line_items = []
        pen = QPen(color, 1.6)
        hover_color = QColor("#0f766e") if explicit else QColor("#94a3b8")
        hover_pen = QPen(hover_color, 2.4)
        selected_color = QColor("#0b5ed7") if explicit else QColor("#475569")
        selected_pen = QPen(selected_color, 3.0)
        base_brush = QColor(color)
        hover_brush = QColor(hover_color)
        selected_brush = QColor(selected_color)
        base_text_color = QColor(color)
        hover_text_color = QColor("#0f172a") if explicit else QColor("#64748b")
        selected_text_color = QColor("#0b1324")
        min_x = min(start.x(), end.x())
        max_x = max(start.x(), end.x())
        min_y = min(start.y(), end.y())
        max_y = max(start.y(), end.y())
        if target_index == start_index + 1:
            line = self.step_graph_scene.addLine(start.x() + 86, start.y(), end.x() - 86, end.y(), pen)
            line_items.append(line)
            label_item = self.step_graph_scene.addText(label)
            label_item.setDefaultTextColor(color)
            label_item.setScale(0.85)
            label_item.setPos((start.x() + end.x()) / 2 - 14, start.y() - 18 - (offset_seed * 10))
            arrow_x = end.x() - 86
            arrow_y = end.y()
            min_x = min(min_x, start.x() + 86, end.x() - 86)
            max_x = max(max_x, start.x() + 86, end.x() - 86)
            min_y = min(min_y, start.y(), end.y(), start.y() - 18 - (offset_seed * 10))
            max_y = max(max_y, start.y(), end.y())
        else:
            curve_y = 88 + (offset_seed * 12)
            line_items.append(self.step_graph_scene.addLine(start.x(), start.y() + 18, start.x(), curve_y, pen))
            line_items.append(self.step_graph_scene.addLine(start.x(), curve_y, end.x(), curve_y, pen))
            line_items.append(self.step_graph_scene.addLine(end.x(), curve_y, end.x(), end.y() - 18, pen))
            label_item = self.step_graph_scene.addText(label)
            label_item.setDefaultTextColor(color)
            label_item.setScale(0.85)
            label_item.setPos((start.x() + end.x()) / 2 - 16, curve_y - 18)
            arrow_x = end.x()
            arrow_y = end.y() - 18
            min_x = min(min_x, start.x(), end.x())
            max_x = max(max_x, start.x(), end.x())
            min_y = min(min_y, start.y() + 18, end.y() - 18, curve_y - 18)
            max_y = max(max_y, start.y() + 18, end.y() - 18, curve_y)
        arrow = QPolygonF(
            [
                QPointF(arrow_x, arrow_y),
                QPointF(arrow_x - 6, arrow_y - 4),
                QPointF(arrow_x - 6, arrow_y + 4),
            ]
        )
        arrow_item = self.step_graph_scene.addPolygon(arrow, pen, color)
        return {
            "rect": QRectF(min_x, min_y, max_x - min_x, max_y - min_y),
            "line_items": line_items,
            "arrow_item": arrow_item,
            "label_item": label_item,
            "base_pen": pen,
            "hover_pen": hover_pen,
            "selected_pen": selected_pen,
            "base_brush": base_brush,
            "hover_brush": hover_brush,
            "selected_brush": selected_brush,
            "base_text_color": base_text_color,
            "hover_text_color": hover_text_color,
            "selected_text_color": selected_text_color,
        }


    def _populate_execution_table(self, executions: list[ExecutionListItem]) -> None:
        self.execution_table.setRowCount(len(executions))
        for row, execution in enumerate(executions):
            values = [
                str(execution.execution_id),
                execution.status,
                execution.workflow_name,
                str(execution.workflow_version_number) if execution.workflow_version_number is not None else "-",
                execution.device_serial or "-",
                execution.trigger_source,
                f"{execution.current_step_index}/{execution.step_count}",
                execution.error_code or "-",
                self._format_datetime(execution.created_at),
                self._format_datetime(execution.finished_at),
                execution.error_message or "-",
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setTextAlignment(Qt.AlignVCenter | (Qt.AlignCenter if col == 1 else Qt.AlignLeft))
                if col == 7:
                    item.setToolTip(self._error_code_tooltip(execution.error_code))
                if col == 1:
                    status = execution.status.lower()
                    if status in {"running", "claimed", "queued"}:
                        item.setData(Qt.UserRole, "#dbe7f6")
                        item.setData(Qt.UserRole + 1, "#24476b")
                    elif status == "succeeded":
                        item.setData(Qt.UserRole, "#dcefee")
                        item.setData(Qt.UserRole + 1, "#214f57")
                    elif status == "succeeded_with_errors":
                        item.setData(Qt.UserRole, "#f5e6c8")
                        item.setData(Qt.UserRole + 1, "#7a5a1f")
                    elif status in {"failed", "cancelled", "timed_out", "orphaned"}:
                        item.setData(Qt.UserRole, "#f2d6d0")
                        item.setData(Qt.UserRole + 1, "#7c2f23")
                    else:
                        item.setData(Qt.UserRole, "#ece4d8")
                        item.setData(Qt.UserRole + 1, "#6c6257")
                self.execution_table.setItem(row, col, item)
        if not executions:
            self.execution_table.clearContents()

    def _populate_execution_step_table(self, step_runs: list[ExecutionStepRunItem]) -> None:
        self.execution_step_table.setRowCount(len(step_runs))
        for row, step_run in enumerate(step_runs):
            values = [
                str(step_run.step_index),
                step_run.step_key or "-",
                step_run.step_type,
                step_run.status,
                str(step_run.retry_count),
                step_run.error_code or "-",
                self._format_datetime(step_run.started_at),
                self._format_datetime(step_run.finished_at),
                step_run.error_message or "-",
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setTextAlignment(Qt.AlignVCenter | (Qt.AlignCenter if col == 3 else Qt.AlignLeft))
                if col == 5:
                    item.setToolTip(self._error_code_tooltip(step_run.error_code))
                if col == 3:
                    status = step_run.status.lower()
                    if status in {"running"}:
                        item.setData(Qt.UserRole, "#dbe7f6")
                        item.setData(Qt.UserRole + 1, "#24476b")
                    elif status in {"succeeded"}:
                        item.setData(Qt.UserRole, "#dcefee")
                        item.setData(Qt.UserRole + 1, "#214f57")
                    elif status in {"failed", "cancelled", "timed_out"}:
                        item.setData(Qt.UserRole, "#f2d6d0")
                        item.setData(Qt.UserRole + 1, "#7c2f23")
                    else:
                        item.setData(Qt.UserRole, "#ece4d8")
                        item.setData(Qt.UserRole + 1, "#6c6257")
                self.execution_step_table.setItem(row, col, item)
        if not step_runs:
            self.execution_step_table.clearContents()
    def _update_device_summary(self, devices: list[Device]) -> None:


        total = len(devices)
        online = sum(1 for item in devices if item.status != "offline")
        offline = sum(1 for item in devices if item.status == "offline")
        busy = sum(1 for item in devices if item.status == "busy")
        self.device_summary.setText(f"Devices: {total} total, {online} online, {offline} offline, {busy} busy")


    def _update_execution_summary(self, executions: list[ExecutionListItem]) -> None:
        total = len(executions)
        overall_total = len(self.execution_cache)
        running = sum(1 for item in executions if item.status in {"running", "claimed", "queued"})
        succeeded = sum(1 for item in executions if item.status in {"succeeded", "succeeded_with_errors"})
        failed = sum(1 for item in executions if item.status in {"failed", "cancelled", "timed_out", "orphaned"})
        timeouts = sum(1 for item in executions if (item.error_category or "") == "timeout")
        devices = sum(1 for item in executions if (item.error_category or "") == "device")
        configs = sum(1 for item in executions if (item.error_category or "") == "configuration")
        runtimes = sum(1 for item in executions if (item.error_category or "") == "runtime")
        summary = f"Executions: {total} shown of {overall_total}, {running} active, {succeeded} succeeded, {failed} failed/cancelled"
        selected = None
        if getattr(self, "selected_execution_id", None) is not None:
            selected = self._execution_cache_item(self.selected_execution_id)
        if selected is not None and (selected.error_code or selected.error_category):
            summary += f"  |  Last error: {selected.error_code or '-'} / {selected.error_category or '-'}"
        self.execution_summary.setText(summary)
        last_scan = self.session_recovery_stats.get("last_scan")
        last_scan_text = self._format_datetime(last_scan) if isinstance(last_scan, datetime) else "not yet"
        self.execution_recovery_health.setText(
            "  |  ".join(
                [
                    f"Recovery Health: timeouts {timeouts}",
                    f"device {devices}",
                    f"config {configs}",
                    f"runtime {runtimes}",
                    f"recovered {self.session_recovery_stats['recovered']}",
                    f"cancelled {self.session_recovery_stats['cancelled']}",
                    f"stale seen {self.session_recovery_stats['stale_seen']}",
                    f"last scan {last_scan_text}",
                ]
            )
        )
        self.execution_error_mix.setText(self._build_execution_error_mix_html(executions))
        self.execution_error_mix.setToolTip(
            "Shows the error category mix for the executions currently visible in the run history."
        )

    def _has_active_executions(self) -> bool:
        return any(item.status in {"running", "claimed", "queued"} for item in self.execution_cache)

    def _sync_execution_auto_refresh_timer(self) -> None:
        if not hasattr(self, "tabs"):
            return
        on_execution_tab = self.tabs.currentWidget() is self.executions_tab
        should_run = self.execution_auto_refresh_enabled and on_execution_tab and self._has_active_executions()
        if should_run and not self.execution_auto_refresh_timer.isActive():
            self.execution_auto_refresh_timer.start()
        elif not should_run and self.execution_auto_refresh_timer.isActive():
            self.execution_auto_refresh_timer.stop()

    def _update_execution_auto_refresh_button(self) -> None:
        if not hasattr(self, "execution_auto_refresh_button"):
            return
        state_text = "On" if self.execution_auto_refresh_enabled else "Off"
        self.execution_auto_refresh_button.setText(f"Auto Refresh: {state_text}")
        self.execution_auto_refresh_button.setChecked(self.execution_auto_refresh_enabled)
    def _clear_workflow_form(self) -> None:

        self.selected_workflow_id = None
        self.workflow_table.clearSelection()
        self._clear_step_form()
        self._populate_step_table([])
        self.step_summary.setText("0 steps")
        self.workflow_detail_title.setText("No workflow selected")
        self.workflow_detail_meta.setText("Choose a workflow from the library or create a new one.")
        self.workflow_version_badge.setText("Version -")
        self.workflow_steps_badge.setText("0 Steps")
        self._set_workflow_steps_badge_style(0)
        self.workflow_detail_description.setText(
            "Selected workflow information will appear here, including version, step count, and description."
        )
        self.workflow_empty_actions.setVisible(True)
        self.workflow_card_edit_button.setEnabled(False)
        self.workflow_card_run_button_duplicate.setEnabled(False)
        self.workflow_card_run_primary_button.setEnabled(False)
        self.statusBar().showMessage("Workflow form cleared", 3000)

    def _clear_step_form(self) -> None:
        self.selected_step_id = None
        self.step_table.clearSelection()
        self.statusBar().showMessage("Step selection cleared", 3000)

    def _next_step_key_suggestion(self, prefix: str) -> str:
        base = prefix.strip() or "step"
        if self.selected_workflow_id is None:
            return f"{base}_1"
        steps = self.workflow_service.get_workflow_steps(self.selected_workflow_id)
        existing = {step.step_key for step in steps}
        candidate_index = 1
        candidate = f"{base}_{candidate_index}"
        while candidate in existing:
            candidate_index += 1
            candidate = f"{base}_{candidate_index}"
        return candidate

    def _match_step_preset(self, step: WorkflowStep) -> str:
        normalized_params = (step.params_json or "").strip()
        for preset_name, preset in STEP_PRESETS.items():
            if preset_name == "Custom":
                continue
            preset_type = str(preset["step_type"])
            preset_params = json.dumps(preset["params"], indent=2, ensure_ascii=False).strip()
            if step.step_type == preset_type and normalized_params == preset_params:
                return preset_name
        return "Custom"

    def _selected_step_id_from_table(self) -> int | None:
        row = self.step_table.currentRow()
        if row < 0:
            return None
        item = self.step_table.item(row, 0)
        if item is None:
            return None
        value = item.data(Qt.UserRole)
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _fit_step_graph_view(self) -> None:
        self.step_graph_preview.fit_graph()

    def _focus_selected_step_in_graph(self) -> None:
        if not hasattr(self, "step_graph_preview") or not hasattr(self, "step_graph_pin_focus"):
            return
        if not self.step_graph_pin_focus.isChecked():
            return
        self.step_graph_preview.focus_step(self.selected_step_id)

    def _graph_layout_settings_key(self, workflow_id: int) -> str:
        return f"workflow_graph_layout/{workflow_id}"

    def _load_graph_layout_overrides(self, workflow_id: int | None) -> dict[str, dict[str, float]]:
        if workflow_id is None:
            return {}
        raw = self.settings.value(self._graph_layout_settings_key(workflow_id), {})
        if not isinstance(raw, dict):
            return {}
        normalized: dict[str, dict[str, float]] = {}
        for step_key, coords in raw.items():
            if not isinstance(step_key, str) or not isinstance(coords, dict):
                continue
            try:
                normalized[step_key] = {
                    "x": float(coords.get("x", 0.0)),
                    "y": float(coords.get("y", 0.0)),
                }
            except (TypeError, ValueError):
                continue
        return normalized

    def _save_graph_layout_overrides(self, workflow_id: int | None) -> None:
        if workflow_id is None:
            return
        self.settings.setValue(self._graph_layout_settings_key(workflow_id), self.current_graph_layout_overrides)

    def _on_graph_layout_mode_toggled(self, enabled: bool) -> None:
        self.step_graph_preview.set_layout_mode(enabled)
        hint = (
            "Layout Mode is on. Drag nodes to reposition them. Turn it off to reconnect nodes again."
            if enabled
            else "Click a node to select it. Drag between nodes to reconnect the selected path. Ctrl + wheel to zoom, middle-drag to pan, double-click to fit."
        )
        self.step_graph_link_hint.setText(hint)

    def _on_step_graph_node_moved(self, step_id: int, scene_pos: object) -> None:
        step = self._step_by_id_from_graph(step_id) or self.workflow_service.get_workflow_step(step_id)
        if step is None or self.selected_workflow_id is None:
            return
        if not isinstance(scene_pos, QPointF):
            return
        self.current_graph_layout_overrides[step.step_key] = {
            "x": float(max(24.0, scene_pos.x() - 86.0)),
            "y": float(max(24.0, scene_pos.y() - 18.0)),
        }
        self._save_graph_layout_overrides(self.selected_workflow_id)
        self._refresh_selected_workflow_steps()
        self._select_step_row_by_id(step.id)
        self.statusBar().showMessage(f"Moved {step.step_key} in graph layout.", 2500)

    def _capture_workflow_graph_snapshot(self, workflow_id: int) -> list[dict[str, object]]:
        return [
            {
                "id": int(step.id),
                "step_key": step.step_key,
                "position": int(step.position),
                "step_type": step.step_type,
                "params_json": step.params_json or "",
                "timeout_seconds": int(step.timeout_seconds or 0),
                "retry_limit": int(step.retry_limit or 0),
                "on_error": step.on_error or "",
                "capture_on_failure": bool(step.capture_on_failure),
            }
            for step in self.workflow_service.get_workflow_steps(workflow_id)
        ]

    def _restore_workflow_graph_snapshot(self, workflow_id: int, snapshot: list[dict[str, object]]) -> None:
        with self.db_runtime.session_factory() as session:
            workflow = session.get(Workflow, workflow_id)
            if workflow is None or workflow.active_version_id is None:
                raise ValueError("Active workflow version not found")
            current_steps = [
                step
                for step in session.query(WorkflowStep)
                .filter(WorkflowStep.workflow_version_id == workflow.active_version_id)
                .order_by(WorkflowStep.position.asc())
            ]
            current_by_id = {int(step.id): step for step in current_steps}
            snapshot_ids = {int(item["id"]) for item in snapshot}

            for step in current_steps:
                if int(step.id) not in snapshot_ids:
                    session.delete(step)
            session.flush()

            parking_position = -1
            for step in current_steps:
                if int(step.id) in snapshot_ids:
                    step.position = parking_position
                    parking_position -= 1
            session.flush()

            for item in snapshot:
                step_id = int(item["id"])
                step = current_by_id.get(step_id)
                if step is None:
                    step = WorkflowStep(
                        id=step_id,
                        workflow_version_id=workflow.active_version_id,
                    )
                    session.add(step)
                step.step_key = str(item["step_key"])
                step.position = int(item["position"])
                step.step_type = str(item["step_type"])
                params_text = str(item.get("params_json") or "").strip()
                step.params_json = params_text or None
                timeout_value = int(item.get("timeout_seconds") or 0)
                step.timeout_seconds = timeout_value or None
                step.retry_limit = int(item.get("retry_limit") or 0)
                step.on_error = str(item.get("on_error") or "").strip() or None
                step.capture_on_failure = 1 if bool(item.get("capture_on_failure")) else 0
            session.commit()

    def _record_graph_edit(
        self,
        *,
        workflow_id: int,
        label: str,
        before_snapshot: list[dict[str, object]],
        after_snapshot: list[dict[str, object]],
        selected_step_id: int | None = None,
    ) -> None:
        if before_snapshot == after_snapshot:
            return
        self.graph_edit_undo_stack.append(
            {
                "workflow_id": workflow_id,
                "label": label,
                "before": before_snapshot,
                "after": after_snapshot,
                "selected_step_id": selected_step_id,
            }
        )
        self.graph_edit_redo_stack.clear()
        self._update_graph_history_controls()

    def _update_graph_history_controls(self) -> None:
        undo_enabled = bool(getattr(self, "graph_edit_undo_stack", []))
        redo_enabled = bool(getattr(self, "graph_edit_redo_stack", []))
        if hasattr(self, "graph_undo_button"):
            self.graph_undo_button.setEnabled(undo_enabled)
        if hasattr(self, "graph_redo_button"):
            self.graph_redo_button.setEnabled(redo_enabled)
        if hasattr(self, "undo_graph_action"):
            self.undo_graph_action.setEnabled(undo_enabled)
        if hasattr(self, "redo_graph_action"):
            self.redo_graph_action.setEnabled(redo_enabled)
        if hasattr(self, "graph_reset_button"):
            self.graph_reset_button.setEnabled(self.selected_step_id is not None)

    def _graph_mode_to_param_key(self, mode: str) -> tuple[str, bool]:
        key_map = {
            "Next On Success": ("next_on_success", False),
            "Next On Failure": ("next_on_failure", False),
            "Next On Skip": ("next_on_skip", False),
            "Branch True": ("next_if_true", True),
            "Branch False": ("next_if_false", True),
            "Goto Target": ("target_step", False),
        }
        if mode not in key_map:
            raise ValueError(f"Unsupported graph mode: {mode}")
        return key_map[mode]

    def _clear_graph_connection(self, source_step: WorkflowStep, mode: str) -> WorkflowStep:
        if self.selected_workflow_id is None:
            raise ValueError("Select a workflow before editing graph connections.")
        param_key, branch_only = self._graph_mode_to_param_key(mode)
        params = self._safe_decode_step_params(source_step.params_json)
        if branch_only and source_step.step_type != "branch":
            raise ValueError("Branch True/False targets can only be cleared on a branch step.")
        if mode == "Goto Target" and source_step.step_type != "goto":
            raise ValueError("Goto Target can only be cleared on a goto step.")
        explicit_target = str(params.get(param_key) or "").strip()
        if not explicit_target:
            raise ValueError("This connection is implicit in the default flow and cannot be removed directly.")
        params.pop(param_key, None)
        payload = WorkflowStepPayload(
            step_key=source_step.step_key,
            step_type=source_step.step_type,
            params_json=json.dumps(params, indent=2, ensure_ascii=False),
            timeout_seconds=source_step.timeout_seconds,
            retry_limit=source_step.retry_limit,
            on_error=source_step.on_error or "",
            capture_on_failure=bool(source_step.capture_on_failure),
        )
        return self.workflow_service.update_step(self.selected_workflow_id, source_step.id, payload)

    def _set_graph_edge_label(self, source_step: WorkflowStep, param_key: str, label_text: str) -> WorkflowStep:
        if self.selected_workflow_id is None:
            raise ValueError("Select a workflow before editing graph connections.")
        params = self._safe_decode_step_params(source_step.params_json)
        graph_labels = params.get("graph_labels")
        if not isinstance(graph_labels, dict):
            graph_labels = {}
        label_text = label_text.strip()
        if label_text:
            graph_labels[param_key] = label_text
        else:
            graph_labels.pop(param_key, None)
        if graph_labels:
            params["graph_labels"] = graph_labels
        else:
            params.pop("graph_labels", None)
        payload = WorkflowStepPayload(
            step_key=source_step.step_key,
            step_type=source_step.step_type,
            params_json=json.dumps(params, indent=2, ensure_ascii=False),
            timeout_seconds=source_step.timeout_seconds,
            retry_limit=source_step.retry_limit,
            on_error=source_step.on_error or "",
            capture_on_failure=bool(source_step.capture_on_failure),
        )
        return self.workflow_service.update_step(self.selected_workflow_id, source_step.id, payload)

    def _apply_graph_history_record(self, record: dict[str, object], *, use_after: bool) -> None:
        workflow_id = int(record["workflow_id"])
        self._select_workflow_row_by_id(workflow_id)
        self.selected_workflow_id = workflow_id
        snapshot = record["after" if use_after else "before"]
        if not isinstance(snapshot, list):
            raise ValueError("Invalid graph history snapshot")
        self._restore_workflow_graph_snapshot(workflow_id, snapshot)
        self._refresh_selected_workflow_steps()
        selected_step_id = record.get("selected_step_id")
        if isinstance(selected_step_id, int):
            self._select_step_row_by_id(selected_step_id)

    def _on_undo_graph_edit(self) -> None:
        if not self.graph_edit_undo_stack:
            self.statusBar().showMessage("No graph edit to undo.", 2500)
            return
        record = self.graph_edit_undo_stack.pop()
        self._apply_graph_history_record(record, use_after=False)
        self.graph_edit_redo_stack.append(record)
        self._update_graph_history_controls()
        self.statusBar().showMessage(f"Undid graph edit: {record.get('label', 'Graph edit')}", 3000)
        self.log_view.append(f"[steps] Undo graph edit: {record.get('label', 'Graph edit')}")

    def _on_redo_graph_edit(self) -> None:
        if not self.graph_edit_redo_stack:
            self.statusBar().showMessage("No graph edit to redo.", 2500)
            return
        record = self.graph_edit_redo_stack.pop()
        self._apply_graph_history_record(record, use_after=True)
        self.graph_edit_undo_stack.append(record)
        self._update_graph_history_controls()
        self.statusBar().showMessage(f"Redid graph edit: {record.get('label', 'Graph edit')}", 3000)
        self.log_view.append(f"[steps] Redo graph edit: {record.get('label', 'Graph edit')}")

    def _show_step_graph_context_menu(self, step_id: object, edge_meta: object, global_pos: object) -> None:
        menu = QMenu(self)
        undo_action = menu.addAction("Undo Graph Edit")
        redo_action = menu.addAction("Redo Graph Edit")
        menu.addSeparator()
        delete_connection_action = menu.addAction("Delete Connection")
        edit_edge_label_action = menu.addAction("Edit Edge Label")
        create_branch_action = menu.addAction("Branch Wizard")
        select_step_action = menu.addAction("Select Step")

        undo_action.setEnabled(bool(self.graph_edit_undo_stack))
        redo_action.setEnabled(bool(self.graph_edit_redo_stack))

        edge_dict = edge_meta if isinstance(edge_meta, dict) else None
        delete_connection_action.setEnabled(bool(edge_dict and edge_dict.get("explicit")))
        edit_edge_label_action.setEnabled(bool(edge_dict))
        create_branch_action.setEnabled(isinstance(step_id, int))
        select_step_action.setEnabled(isinstance(step_id, int))

        chosen = menu.exec(global_pos)
        if chosen is undo_action:
            self._on_undo_graph_edit()
            return
        if chosen is redo_action:
            self._on_redo_graph_edit()
            return
        if chosen is edit_edge_label_action and isinstance(edge_dict, dict):
            self._edit_graph_edge_label(edge_dict)
            return
        if chosen is create_branch_action and isinstance(step_id, int):
            self._open_branch_wizard(step_id)
            return
        if chosen is select_step_action and isinstance(step_id, int):
            self._on_step_graph_node_clicked(step_id)
            return
        if chosen is delete_connection_action and isinstance(edge_dict, dict):
            self._delete_graph_connection_from_edge(edge_dict)

    def _delete_graph_connection_from_edge(self, edge_meta: dict[str, object]) -> None:
        if self.selected_workflow_id is None:
            self._show_warning("Graph Link", "Select a workflow before editing graph connections.")
            return
        source_step_id = edge_meta.get("source_step_id")
        if not isinstance(source_step_id, int):
            self._show_warning("Graph Link", "Could not resolve the source step for this connection.")
            return
        source_step = self._step_by_id_from_graph(source_step_id) or self.workflow_service.get_workflow_step(source_step_id)
        if source_step is None:
            self._show_warning("Graph Link", "Could not resolve the source step for this connection.")
            return
        mode = str(edge_meta.get("mode") or "")
        before_snapshot = self._capture_workflow_graph_snapshot(self.selected_workflow_id)
        try:
            updated_step = self._clear_graph_connection(source_step, mode)
        except ValueError as exc:
            self._show_warning("Graph Link", str(exc))
            return
        after_snapshot = self._capture_workflow_graph_snapshot(self.selected_workflow_id)
        target_step_key = str(edge_meta.get("target_step_key") or "-")
        self._record_graph_edit(
            workflow_id=self.selected_workflow_id,
            label=f"{source_step.step_key}: clear {mode} -> {target_step_key}",
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            selected_step_id=updated_step.id,
        )
        self._refresh_selected_workflow_steps()
        self._select_step_row_by_id(updated_step.id)
        self.statusBar().showMessage(f"Removed graph connection from {source_step.step_key}: {mode}", 3500)
        self.log_view.append(f"[steps] Graph link cleared {source_step.step_key}: {mode} -> {target_step_key}")

    def _edit_graph_edge_label(self, edge_meta: dict[str, object]) -> None:
        if self.selected_workflow_id is None:
            self._show_warning("Graph Link", "Select a workflow before editing graph connections.")
            return
        source_step_id = edge_meta.get("source_step_id")
        param_key = str(edge_meta.get("param_key") or "").strip()
        if not isinstance(source_step_id, int) or not param_key:
            self._show_warning("Graph Link", "This edge does not support a custom label.")
            return
        source_step = self._step_by_id_from_graph(source_step_id) or self.workflow_service.get_workflow_step(source_step_id)
        if source_step is None:
            self._show_warning("Graph Link", "Could not resolve the source step for this edge.")
            return
        params = self._safe_decode_step_params(source_step.params_json)
        graph_labels = params.get("graph_labels") if isinstance(params.get("graph_labels"), dict) else {}
        current_label = str(graph_labels.get(param_key) or edge_meta.get("label") or "")
        new_label, accepted = QInputDialog.getText(
            self,
            "Edit Edge Label",
            f"Label for {source_step.step_key} ({edge_meta.get('mode') or param_key})",
            text=current_label,
        )
        if not accepted:
            return
        before_snapshot = self._capture_workflow_graph_snapshot(self.selected_workflow_id)
        updated_step = self._set_graph_edge_label(source_step, param_key, new_label)
        after_snapshot = self._capture_workflow_graph_snapshot(self.selected_workflow_id)
        self._record_graph_edit(
            workflow_id=self.selected_workflow_id,
            label=f"{source_step.step_key}: label {param_key}",
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            selected_step_id=updated_step.id,
        )
        self._refresh_selected_workflow_steps()
        self._select_step_row_by_id(updated_step.id)
        self.statusBar().showMessage(f"Updated edge label on {source_step.step_key}.", 2500)

    def _insert_branch_step_after_source(
        self,
        source_step: WorkflowStep,
        *,
        branch_key: str,
        params_json: str,
    ) -> WorkflowStep:
        if self.selected_workflow_id is None:
            raise ValueError("Select a workflow before editing graph connections.")
        branch_step = self.workflow_service.add_step_to_active_version(
            self.selected_workflow_id,
            WorkflowStepPayload(
                step_key=branch_key,
                step_type="branch",
                params_json=params_json,
                timeout_seconds=5,
                retry_limit=0,
                on_error="stop",
                capture_on_failure=False,
            ),
        )
        target_position = source_step.position + 1
        while branch_step.position > target_position:
            branch_step = self.workflow_service.move_step(self.selected_workflow_id, branch_step.id, "up")
        return branch_step

    def _on_branch_wizard_for_selected_step(self) -> None:
        if self.selected_step_id is None:
            self._show_warning("Branch Wizard", "Select a step first.")
            return
        self._open_branch_wizard(self.selected_step_id)

    def _open_branch_wizard(self, source_step_id: int) -> None:
        if self.selected_workflow_id is None:
            self._show_warning("Branch Wizard", "Select a workflow first.")
            return
        source_step = self.workflow_service.get_workflow_step(source_step_id)
        if source_step is None:
            self._show_warning("Branch Wizard", "Could not load the selected step.")
            return
        steps = self.workflow_service.get_workflow_steps(self.selected_workflow_id)
        existing_branch = source_step if source_step.step_type == "branch" else None
        dialog = BranchWizardDialog(self, source_step=source_step, available_steps=steps, existing_branch=existing_branch)
        if dialog.exec() != QDialog.Accepted:
            return
        try:
            branch_key, params_json = dialog.payload()
        except ValueError as exc:
            self._show_warning("Branch Wizard", str(exc))
            return
        before_snapshot = self._capture_workflow_graph_snapshot(self.selected_workflow_id)
        if existing_branch is not None:
            updated_step = self.workflow_service.update_step(
                self.selected_workflow_id,
                existing_branch.id,
                WorkflowStepPayload(
                    step_key=branch_key,
                    step_type="branch",
                    params_json=params_json,
                    timeout_seconds=existing_branch.timeout_seconds,
                    retry_limit=existing_branch.retry_limit,
                    on_error=existing_branch.on_error or "",
                    capture_on_failure=bool(existing_branch.capture_on_failure),
                ),
            )
        else:
            updated_step = self._insert_branch_step_after_source(source_step, branch_key=branch_key, params_json=params_json)
            source_params = self._safe_decode_step_params(source_step.params_json)
            source_params["next_on_success"] = updated_step.step_key
            self.workflow_service.update_step(
                self.selected_workflow_id,
                source_step.id,
                WorkflowStepPayload(
                    step_key=source_step.step_key,
                    step_type=source_step.step_type,
                    params_json=json.dumps(source_params, indent=2, ensure_ascii=False),
                    timeout_seconds=source_step.timeout_seconds,
                    retry_limit=source_step.retry_limit,
                    on_error=source_step.on_error or "",
                    capture_on_failure=bool(source_step.capture_on_failure),
                ),
            )
        after_snapshot = self._capture_workflow_graph_snapshot(self.selected_workflow_id)
        self._record_graph_edit(
            workflow_id=self.selected_workflow_id,
            label=f"Branch wizard: {updated_step.step_key}",
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            selected_step_id=updated_step.id,
        )
        self._refresh_selected_workflow_steps()
        self._select_step_row_by_id(updated_step.id)
        self.statusBar().showMessage(f"Updated branch flow for {updated_step.step_key}.", 3000)

    def _on_reset_selected_graph_target(self) -> None:
        if self.selected_workflow_id is None or self.selected_step_id is None:
            self._show_warning("Reset Target", "Select a workflow step before clearing a graph target.")
            return
        source_step = self.workflow_service.get_workflow_step(self.selected_step_id)
        if source_step is None:
            self._show_warning("Reset Target", "Could not load the selected step.")
            return
        mode = self.step_graph_link_mode.currentText()
        before_snapshot = self._capture_workflow_graph_snapshot(self.selected_workflow_id)
        try:
            updated_step = self._clear_graph_connection(source_step, mode)
        except ValueError as exc:
            self._show_warning("Reset Target", str(exc))
            return
        after_snapshot = self._capture_workflow_graph_snapshot(self.selected_workflow_id)
        self._record_graph_edit(
            workflow_id=self.selected_workflow_id,
            label=f"{source_step.step_key}: reset {mode}",
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            selected_step_id=updated_step.id,
        )
        self._refresh_selected_workflow_steps()
        self._select_step_row_by_id(updated_step.id)
        self.statusBar().showMessage(f"Cleared {mode} on {source_step.step_key}", 3000)
        self.log_view.append(f"[steps] Reset graph target on {source_step.step_key}: {mode}")

    def _on_delete_selected_graph_connection(self) -> None:
        selected_edge = self.step_graph_preview.selected_edge_meta() if hasattr(self, "step_graph_preview") else None
        if selected_edge is not None:
            self._delete_graph_connection_from_edge(selected_edge)
            return
        if self.selected_step_id is not None:
            self._on_reset_selected_graph_target()
            return
        self.statusBar().showMessage("No graph connection or step selected to delete.", 2500)

    def _generate_unique_step_key(self, base_key: str, existing_keys: set[str]) -> str:
        candidate = base_key
        suffix = 1
        while candidate in existing_keys:
            suffix += 1
            candidate = f"{base_key}_{suffix}"
        return candidate

    def _create_branch_step_from_graph(
        self,
        source_step: WorkflowStep,
        target_step: WorkflowStep,
        mode: str,
    ) -> WorkflowStep:
        if self.selected_workflow_id is None:
            raise ValueError("Select a workflow before editing graph connections.")
        steps = self.workflow_service.get_workflow_steps(self.selected_workflow_id)
        ordered_steps = sorted(steps, key=lambda step: step.position)
        source_index = next((index for index, step in enumerate(ordered_steps) if step.id == source_step.id), -1)
        next_default_target = ""
        if source_index >= 0 and source_index + 1 < len(ordered_steps):
            next_default_target = ordered_steps[source_index + 1].step_key

        source_params = self._safe_decode_step_params(source_step.params_json)
        existing_success_target = str(source_params.get("next_on_success") or "").strip()
        fallback_target = existing_success_target or next_default_target
        existing_keys = {step.step_key for step in ordered_steps}
        branch_key = self._generate_unique_step_key(f"branch_after_{source_step.step_key}", existing_keys)
        branch_params: dict[str, object] = {
            "condition": {"step_key": source_step.step_key, "status": "succeeded"},
        }
        if mode == "Branch True":
            branch_params["next_if_true"] = target_step.step_key
            if fallback_target:
                branch_params["next_if_false"] = fallback_target
        else:
            branch_params["next_if_false"] = target_step.step_key
            if fallback_target:
                branch_params["next_if_true"] = fallback_target

        branch_step = self.workflow_service.add_step_to_active_version(
            self.selected_workflow_id,
            WorkflowStepPayload(
                step_key=branch_key,
                step_type="branch",
                params_json=json.dumps(branch_params, indent=2, ensure_ascii=False),
                timeout_seconds=5,
                retry_limit=0,
                on_error="stop",
                capture_on_failure=False,
            ),
        )
        target_position = source_step.position + 1
        while branch_step.position > target_position:
            branch_step = self.workflow_service.move_step(self.selected_workflow_id, branch_step.id, "up")

        source_params["next_on_success"] = branch_key
        self.workflow_service.update_step(
            self.selected_workflow_id,
            source_step.id,
            WorkflowStepPayload(
                step_key=source_step.step_key,
                step_type=source_step.step_type,
                params_json=json.dumps(source_params, indent=2, ensure_ascii=False),
                timeout_seconds=source_step.timeout_seconds,
                retry_limit=source_step.retry_limit,
                on_error=source_step.on_error or "",
                capture_on_failure=bool(source_step.capture_on_failure),
            ),
        )
        updated_branch = self.workflow_service.get_workflow_step(branch_step.id)
        if updated_branch is None:
            raise ValueError("Created branch step could not be reloaded.")
        return updated_branch

    def _step_by_id_from_graph(self, step_id: int) -> WorkflowStep | None:
        for step in getattr(self, "current_step_graph_steps", []):
            if getattr(step, "id", None) == step_id:
                return step
        return None

    def _on_step_graph_node_clicked(self, step_id: int) -> None:
        self._select_step_row_by_id(step_id)
        step = self._step_by_id_from_graph(step_id)
        if getattr(self, "current_step_graph_steps", None):
            self._update_step_graph_preview(self.current_step_graph_steps)
        self._focus_selected_step_in_graph()
        if step is not None:
            self.statusBar().showMessage(f"Selected step from graph: {step.step_key}", 3000)

    def _on_step_graph_connection_requested(self, source_step_id: int, target_step_id: int) -> None:
        if self.selected_workflow_id is None:
            self._show_warning("Graph Link", "Select a workflow before editing graph connections.")
            return
        source_step = self._step_by_id_from_graph(source_step_id) or self.workflow_service.get_workflow_step(source_step_id)
        target_step = self._step_by_id_from_graph(target_step_id) or self.workflow_service.get_workflow_step(target_step_id)
        if source_step is None or target_step is None:
            self._show_warning("Graph Link", "Could not resolve the selected graph nodes.")
            return
        mode = self.step_graph_link_mode.currentText()
        before_snapshot = self._capture_workflow_graph_snapshot(self.selected_workflow_id)
        try:
            updated_step = self._apply_graph_connection(source_step, target_step, mode)
        except ValueError as exc:
            self._show_warning("Graph Link", str(exc))
            return
        after_snapshot = self._capture_workflow_graph_snapshot(self.selected_workflow_id)
        self._record_graph_edit(
            workflow_id=self.selected_workflow_id,
            label=f"{source_step.step_key}: {mode} -> {target_step.step_key}",
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            selected_step_id=updated_step.id,
        )
        self._refresh_selected_workflow_steps()
        self._select_step_row_by_id(updated_step.id)
        self.statusBar().showMessage(f"Updated {source_step.step_key} via graph: {mode} -> {target_step.step_key}", 4000)
        self.log_view.append(f"[steps] Graph link updated {source_step.step_key}: {mode} -> {target_step.step_key}")

    def _apply_graph_connection(self, source_step: WorkflowStep, target_step: WorkflowStep, mode: str) -> WorkflowStep:
        params = self._safe_decode_step_params(source_step.params_json)
        step_type = source_step.step_type
        flow_key_map = {
            "Next On Success": "next_on_success",
            "Next On Failure": "next_on_failure",
            "Next On Skip": "next_on_skip",
            "Branch True": "next_if_true",
            "Branch False": "next_if_false",
        }
        if mode == "Goto Target":
            step_type = "goto"
            params.clear()
            params["target_step"] = target_step.step_key
        elif mode in {"Branch True", "Branch False"}:
            if source_step.step_type != "branch":
                return self._create_branch_step_from_graph(source_step, target_step, mode)
            params[flow_key_map[mode]] = target_step.step_key
        else:
            params[flow_key_map[mode]] = target_step.step_key

        payload = WorkflowStepPayload(
            step_key=source_step.step_key,
            step_type=step_type,
            params_json=json.dumps(params, indent=2, ensure_ascii=False),
            timeout_seconds=source_step.timeout_seconds,
            retry_limit=source_step.retry_limit,
            on_error=source_step.on_error or "",
            capture_on_failure=bool(source_step.capture_on_failure),
        )
        return self.workflow_service.update_step(self.selected_workflow_id, source_step.id, payload)

    def _select_workflow_row_by_id(self, workflow_id: int) -> None:
        for row in range(self.workflow_table.rowCount()):
            item = self.workflow_table.item(row, 0)
            if item is None:
                continue
            if item.text() == str(workflow_id):
                self.workflow_table.setCurrentCell(row, 0)
                self.workflow_table.selectRow(row)
                return

    def _select_step_row_by_id(self, step_id: int) -> None:
        for row in range(self.step_table.rowCount()):
            item = self.step_table.item(row, 0)
            if item is None:
                continue
            if item.data(Qt.UserRole) == step_id:
                self.step_table.setCurrentCell(row, 0)
                self.step_table.selectRow(row)
                return

    def _show_workflow_context_menu(self, position) -> None:
        menu = QMenu(self)
        create_action = menu.addAction("Create Workflow")
        edit_action = menu.addAction("Edit Selected")
        duplicate_action = menu.addAction("Duplicate")
        run_action = menu.addAction("Run Selected Workflow")
        export_action = menu.addAction("Export")
        delete_action = menu.addAction("Delete")

        has_selection = self._selected_workflow() is not None
        for action in (edit_action, duplicate_action, run_action, export_action, delete_action):
            action.setEnabled(has_selection)

        chosen = menu.exec(self.workflow_table.viewport().mapToGlobal(position))
        if chosen is create_action:
            self._on_create_workflow()
        elif chosen is edit_action:
            self._on_update_workflow()
        elif chosen is duplicate_action:
            self._on_duplicate_workflow()
        elif chosen is run_action:
            self._on_run_workflow()
        elif chosen is export_action:
            self._on_export_workflow()
        elif chosen is delete_action:
            self._on_delete_workflow()

    def _show_step_context_menu(self, position) -> None:
        menu = QMenu(self)
        add_action = menu.addAction("Add Step")
        edit_action = menu.addAction("Edit Selected Step")
        run_action = menu.addAction("Run Selected Step")
        move_up_action = menu.addAction("Move Up")
        move_down_action = menu.addAction("Move Down")
        delete_action = menu.addAction("Delete Selected Step")

        has_selection = self.selected_step_id is not None
        for action in (edit_action, run_action, move_up_action, move_down_action, delete_action):
            action.setEnabled(has_selection)

        chosen = menu.exec(self.step_table.viewport().mapToGlobal(position))
        if chosen is add_action:
            self._on_add_step()
        elif chosen is edit_action:
            self._on_update_step()
        elif chosen is run_action:
            self._on_run_selected_step()
        elif chosen is move_up_action:
            self._move_selected_step("up")
        elif chosen is move_down_action:
            self._move_selected_step("down")
        elif chosen is delete_action:
            self._on_delete_step()

    def _show_execution_context_menu(self, position) -> None:
        menu = QMenu(self)
        rerun_action = menu.addAction("Re-run Execution")
        retry_action = menu.addAction("Retry Failed")
        resume_action = menu.addAction("Resume Execution")
        cancel_action = menu.addAction("Cancel Execution")
        recover_action = menu.addAction("Recover Stale")
        export_action = menu.addAction("Export Report")
        diagnostics_action = menu.addAction("Export Diagnostics")
        copy_summary_action = menu.addAction("Copy Error Summary")
        copy_path_action = menu.addAction("Copy Diagnostics Path")
        copy_full_json_action = menu.addAction("Copy Full Diagnostics JSON")
        open_latest_diagnostics_action = menu.addAction("Open Latest Diagnostics JSON")
        compare_failed_action = menu.addAction("Compare Previous Failed Run")
        open_latest_artifact_action = menu.addAction("Open Latest Artifact")
        open_execution_folder_action = menu.addAction("Open Execution Folder")
        refresh_action = menu.addAction("Refresh Executions")

        selected_execution = self._execution_cache_item(self._selected_execution_id_from_table() or -1)
        has_selection = selected_execution is not None
        for action in (
            rerun_action,
            retry_action,
            export_action,
            diagnostics_action,
            copy_summary_action,
            copy_path_action,
            copy_full_json_action,
            open_latest_diagnostics_action,
            open_execution_folder_action,
        ):
            action.setEnabled(has_selection)
        compare_failed_action.setEnabled(has_selection and self._find_previous_failed_execution(selected_execution) is not None)
        open_latest_artifact_action.setEnabled(has_selection and bool(self.execution_artifact_cache))
        resume_action.setEnabled(has_selection and selected_execution.status in {"failed", "timed_out", "orphaned", "cancel_requested"})
        cancel_action.setEnabled(has_selection and selected_execution.status in {"created", "running", "cancel_requested"})
        recover_action.setEnabled(True)

        chosen = menu.exec(self.execution_table.viewport().mapToGlobal(position))
        if chosen is rerun_action:
            self._on_rerun_execution()
        elif chosen is retry_action:
            self._on_retry_failed_execution()
        elif chosen is resume_action:
            self._on_resume_execution()
        elif chosen is cancel_action:
            self._on_cancel_execution()
        elif chosen is recover_action:
            self._run_execution_recovery_scan(notify=True)
        elif chosen is export_action:
            self._on_export_execution_report()
        elif chosen is diagnostics_action:
            self._on_export_failure_diagnostics()
        elif chosen is copy_summary_action:
            self._on_copy_error_summary()
        elif chosen is copy_path_action:
            self._on_copy_diagnostics_path()
        elif chosen is copy_full_json_action:
            self._on_copy_full_diagnostics_json()
        elif chosen is open_latest_diagnostics_action:
            self._on_open_latest_diagnostics_json()
        elif chosen is compare_failed_action:
            self._on_compare_previous_failed_run()
        elif chosen is open_latest_artifact_action:
            self._on_open_latest_artifact()
        elif chosen is open_execution_folder_action:
            self._on_open_execution_folder()
        elif chosen is refresh_action:
            self._on_refresh_executions()

    def _show_artifact_context_menu(self, position) -> None:
        menu = QMenu(self)
        open_action = menu.addAction("Open Artifact")
        open_folder_action = menu.addAction("Open Artifact Folder")
        has_selection = self.execution_artifact_list.currentItem() is not None
        open_action.setEnabled(has_selection)
        open_folder_action.setEnabled(has_selection or self.selected_execution_id is not None)

        chosen = menu.exec(self.execution_artifact_list.viewport().mapToGlobal(position))
        if chosen is open_action:
            self._on_open_selected_artifact()
        elif chosen is open_folder_action:
            self._on_open_artifact_folder()


    def _clear_execution_log_view(self) -> None:
        self.selected_execution_id = None
        self.execution_step_run_cache = []
        self.execution_log_cache = []
        self.execution_artifact_cache = []
        self.execution_detail_title.setText("No execution selected")
        self.execution_detail_meta.setText("Select an execution from the run history to inspect its details.")
        self.execution_status_badge.setText("Status -")
        self.execution_progress_badge.setText("0/0 Steps")
        self.execution_error_code_badge.setText("Code -")
        self.execution_error_category_badge.setText("Category -")
        self._set_execution_error_badge_style(self.execution_error_code_badge, "")
        self._set_execution_error_badge_style(self.execution_error_category_badge, "")
        self.execution_error_code_badge.setToolTip(self._error_code_tooltip(None))
        self.execution_error_category_badge.setToolTip(self._error_category_tooltip(None))
        self.execution_error_code_badge.setCursor(Qt.PointingHandCursor)
        self.execution_error_category_badge.setCursor(Qt.PointingHandCursor)
        self.execution_error_code_badge.mousePressEvent = lambda _event: self._focus_execution_detail_error(code=True)
        self.execution_error_category_badge.mousePressEvent = lambda _event: self._focus_execution_detail_error(category=True)
        self._set_execution_status_badge_style("")
        self.execution_detail_description.setText(
            "Workflow, device, trigger, and timing information will appear here."
        )
        self.execution_last_error_summary.setText("Last error: -")
        self.execution_last_error_summary.setToolTip("No structured execution error is available for the selected run.")
        self.execution_empty_actions.setVisible(True)
        self.resume_execution_button.setEnabled(False)
        self.cancel_execution_button.setEnabled(False)
        self.cancel_execution_button.setEnabled(False)
        self.copy_error_summary_button.setEnabled(False)
        self.copy_diagnostics_path_button.setEnabled(False)
        self.open_latest_artifact_button.setEnabled(False)
        self.execution_step_summary.setText("Step runs: select an execution to inspect")
        self.execution_log_summary.setText("Execution logs: select an execution to inspect")
        self.execution_artifact_summary.setText("Artifacts: select an execution to inspect")
        self.execution_step_search_input.blockSignals(True)
        self.execution_step_search_input.clear()
        self.execution_step_search_input.blockSignals(False)
        self.execution_step_status_filter.blockSignals(True)
        self.execution_step_status_filter.setCurrentIndex(0)
        self.execution_step_status_filter.blockSignals(False)
        self.execution_step_error_code_filter.blockSignals(True)
        self.execution_step_error_code_filter.setCurrentIndex(0)
        self.execution_step_error_code_filter.blockSignals(False)
        self.execution_step_error_category_filter.blockSignals(True)
        self.execution_step_error_category_filter.setCurrentIndex(0)
        self.execution_step_error_category_filter.blockSignals(False)
        self.execution_log_search_input.blockSignals(True)
        self.execution_log_search_input.clear()
        self.execution_log_search_input.blockSignals(False)
        self.execution_log_level_filter.blockSignals(True)
        self.execution_log_level_filter.setCurrentIndex(0)
        self.execution_log_level_filter.blockSignals(False)
        self.execution_log_error_code_filter.blockSignals(True)
        self.execution_log_error_code_filter.setCurrentIndex(0)
        self.execution_log_error_code_filter.blockSignals(False)
        self.execution_log_error_category_filter.blockSignals(True)
        self.execution_log_error_category_filter.setCurrentIndex(0)
        self.execution_log_error_category_filter.blockSignals(False)
        self.execution_artifact_search_input.blockSignals(True)
        self.execution_artifact_search_input.clear()
        self.execution_artifact_search_input.blockSignals(False)
        self.execution_artifact_type_filter.blockSignals(True)
        self.execution_artifact_type_filter.setCurrentIndex(0)
        self.execution_artifact_type_filter.blockSignals(False)
        self.execution_step_table.setRowCount(0)
        self.execution_log_view.clear()
        self.execution_log_view.setToolTip("No structured error details are available in the execution logs.")
        self.execution_artifact_list.clear()
        self.execution_artifact_preview.clear()
        self.execution_artifact_preview.setText("Image preview will appear here when you select a screenshot artifact.")
        self._refresh_execution_detail_filter_options()

    def _selected_execution_id_from_table(self) -> int | None:
        row = self.execution_table.currentRow()
        if row < 0:
            return None
        item = self.execution_table.item(row, 0)
        if item is None:
            return None
        try:
            return int(item.text())
        except ValueError:
            return None

    def _failure_diagnostics_path_for_execution(self, execution_id: int) -> Path:
        return self.config.artifact_dir / f"execution_{execution_id}" / f"failure-diagnostics-{execution_id}.json"

    def _latest_artifact_path_for_selected_execution(self) -> Path | None:
        if not self.execution_artifact_cache:
            return None
        latest = max(
            self.execution_artifact_cache,
            key=lambda item: (item.created_at or datetime.min, item.artifact_id),
        )
        return Path(latest.file_path)

    def _execution_folder_path(self, execution_id: int) -> Path:
        return self.config.artifact_dir / f"execution_{execution_id}"

    def _latest_compare_report_path(self, execution_id: int) -> Path | None:
        folder = self._execution_folder_path(execution_id)
        if not folder.exists():
            return None
        reports = sorted(folder.glob("compare-report-*.md"), key=lambda path: path.stat().st_mtime, reverse=True)
        return reports[0] if reports else None

    def _delete_compare_reports(self, execution_id: int) -> int:
        folder = self._execution_folder_path(execution_id)
        if not folder.exists():
            return 0
        removed = 0
        for path in folder.glob("compare-report-*.md"):
            path.unlink(missing_ok=True)
            removed += 1
        return removed

    def _latest_diagnostics_path_for_selected_execution(self) -> Path | None:
        execution_id = self._selected_execution_id_from_table()
        if execution_id is None:
            return None
        path = self._failure_diagnostics_path_for_execution(execution_id)
        if path.exists():
            return path
        return None

    def _find_previous_failed_execution(self, execution: ExecutionListItem) -> ExecutionListItem | None:
        candidates = [
            item
            for item in self.execution_cache
            if item.execution_id < execution.execution_id
            and item.workflow_name == execution.workflow_name
            and item.status in {"failed", "timed_out", "cancelled", "orphaned", "succeeded_with_errors"}
        ]
        if execution.device_serial:
            same_device = [item for item in candidates if item.device_serial == execution.device_serial]
            if same_device:
                candidates = same_device
        if not candidates:
            return None
        return max(candidates, key=lambda item: item.execution_id)

    def _artifact_path_for_execution(self, execution_id: int) -> str | None:
        artifacts = self.execution_service.list_execution_artifacts(execution_id)
        if not artifacts:
            return None
        latest = max(artifacts, key=lambda item: (item.created_at or datetime.min, item.artifact_id))
        return latest.file_path

    def _export_compare_report(self, current: ExecutionListItem, previous: ExecutionListItem) -> Path:
        report_dir = self._execution_folder_path(current.execution_id)
        report_dir.mkdir(parents=True, exist_ok=True)
        report_path = report_dir / f"compare-report-{current.execution_id}-vs-{previous.execution_id}.md"
        lines = [
            f"# Compare Report: Execution #{current.execution_id} vs #{previous.execution_id}",
            "",
            "## Diff Summary",
            self._build_failed_run_comparison(current, previous),
            "",
            "## Current",
            self._build_execution_compare_column(current),
            "",
            "## Previous",
            self._build_execution_compare_column(previous),
            "",
            f"- Current artifact: `{self._artifact_path_for_execution(current.execution_id) or '-'}`",
            f"- Previous artifact: `{self._artifact_path_for_execution(previous.execution_id) or '-'}`",
        ]
        report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return report_path

    def _failed_execution_history(self, execution: ExecutionListItem) -> list[ExecutionListItem]:
        candidates = [
            item
            for item in self.execution_cache
            if item.execution_id < execution.execution_id
            and item.workflow_name == execution.workflow_name
            and item.status in {"failed", "timed_out", "cancelled", "orphaned", "succeeded_with_errors"}
        ]
        if execution.device_serial:
            same_device = [item for item in candidates if item.device_serial == execution.device_serial]
            if same_device:
                candidates = same_device
        return sorted(candidates, key=lambda item: item.execution_id, reverse=True)

    def _compare_history_summary_text(self, execution: ExecutionListItem) -> str:
        history = self._failed_execution_history(execution)
        if not history:
            return "Compare history: no previous failed runs"
        preview = ", ".join(f"#{item.execution_id}" for item in history[:5])
        if len(history) > 5:
            preview += ", ..."
        pin_suffix = ""
        if self.pinned_compare_target_id is not None:
            pin_suffix = f"  |  pinned #{self.pinned_compare_target_id}"
        return f"Compare history: {len(history)} previous failed run(s) available ({preview}){pin_suffix}"

    def _compare_history_status_colors(self, status: str) -> tuple[str, str]:
        if status in {"timed_out"}:
            return "#fdecc8", "#7a5400"
        if status in {"failed", "orphaned", "cancelled"}:
            return "#f8d7dc", "#7a2430"
        if status == "succeeded_with_errors":
            return "#d8edf0", "#1f5d64"
        return "#e6ecef", "#45545b"

    def _compare_history_status_icon(self, status: str) -> QIcon:
        style = self.style()
        if status in {"timed_out"}:
            return style.standardIcon(QStyle.SP_MessageBoxWarning)
        if status in {"failed", "orphaned", "cancelled"}:
            return style.standardIcon(QStyle.SP_MessageBoxCritical)
        if status == "succeeded_with_errors":
            return style.standardIcon(QStyle.SP_MessageBoxInformation)
        return style.standardIcon(QStyle.SP_FileDialogInfoView)

    def _compare_history_severity_rank(self, item: ExecutionListItem) -> tuple[int, int]:
        if item.status == "timed_out" or item.error_category == "timeout":
            return (0, -item.execution_id)
        if item.error_category == "device" or item.error_code in {"DEVICE_NOT_READY", "ADB_TIMEOUT", "ADB_COMMAND_FAILED"}:
            return (1, -item.execution_id)
        if item.error_category == "config" or item.error_code == "STEP_CONFIG_ERROR":
            return (2, -item.execution_id)
        if item.status in {"failed", "orphaned", "cancelled"}:
            return (3, -item.execution_id)
        if item.status == "succeeded_with_errors":
            return (4, -item.execution_id)
        return (5, -item.execution_id)

    def _sort_compare_history(
        self, history: list[ExecutionListItem], current_execution: ExecutionListItem | None
    ) -> list[ExecutionListItem]:
        mode = self.execution_compare_history_sort_filter.currentText()
        if mode == "Closest first" and current_execution is not None:
            return sorted(history, key=lambda item: (abs(current_execution.execution_id - item.execution_id), -item.execution_id))
        if mode == "Severity first":
            return sorted(history, key=self._compare_history_severity_rank)
        return sorted(history, key=lambda item: item.execution_id, reverse=True)

    def _populate_compare_history_list(self, execution: ExecutionListItem | None) -> None:
        self.compare_history_cache = []
        self.execution_compare_history_list.clear()
        if execution is None:
            self.execution_compare_history_list.addItem("No compare history available.")
            self.execution_compare_history_list.setEnabled(False)
            self.execution_compare_history_summary.setText("Compare history: -")
            self.execution_compare_history_summary.setToolTip("No compare history is available until an execution is selected.")
            self.execution_compare_history_status_filter.blockSignals(True)
            self.execution_compare_history_status_filter.clear()
            self.execution_compare_history_status_filter.addItem("All statuses")
            self.execution_compare_history_status_filter.blockSignals(False)
            self.execution_compare_history_sort_filter.blockSignals(True)
            self.execution_compare_history_sort_filter.setCurrentText(
                getattr(self, "_pending_compare_history_sort", "Newest first")
            )
            self.execution_compare_history_sort_filter.blockSignals(False)
            self._update_compare_history_actions()
            return
        history = self._failed_execution_history(execution)
        self.compare_history_cache = list(history)
        if not history:
            self.execution_compare_history_list.addItem("No previous failed runs for this workflow.")
            self.execution_compare_history_list.setEnabled(False)
            self.execution_compare_history_summary.setText("Compare history: no previous failed runs")
            self.execution_compare_history_summary.setToolTip("No previous failed runs are available for compare.")
            self.execution_compare_history_status_filter.blockSignals(True)
            self.execution_compare_history_status_filter.clear()
            self.execution_compare_history_status_filter.addItem("All statuses")
            self.execution_compare_history_status_filter.blockSignals(False)
            self.execution_compare_history_sort_filter.blockSignals(True)
            self.execution_compare_history_sort_filter.setCurrentText(
                getattr(self, "_pending_compare_history_sort", "Newest first")
            )
            self.execution_compare_history_sort_filter.blockSignals(False)
            self._update_compare_history_actions()
            return
        self.execution_compare_history_status_filter.blockSignals(True)
        current_status_value = getattr(self, "_pending_compare_history_status", self.execution_compare_history_status_filter.currentText())
        self.execution_compare_history_status_filter.clear()
        self.execution_compare_history_status_filter.addItem("All statuses")
        for status in sorted({item.status for item in history}):
            self.execution_compare_history_status_filter.addItem(status)
        if current_status_value:
            index = self.execution_compare_history_status_filter.findText(current_status_value)
            self.execution_compare_history_status_filter.setCurrentIndex(index if index >= 0 else 0)
        self.execution_compare_history_status_filter.blockSignals(False)
        self._pending_compare_history_status = self.execution_compare_history_status_filter.currentText()
        self.execution_compare_history_sort_filter.blockSignals(True)
        self.execution_compare_history_sort_filter.setCurrentText(
            getattr(self, "_pending_compare_history_sort", self.execution_compare_history_sort_filter.currentText())
        )
        self.execution_compare_history_sort_filter.blockSignals(False)
        self._apply_compare_history_filters(execution=execution)

    def _apply_compare_history_filters(self, *_args, execution: ExecutionListItem | None = None) -> None:
        current_execution = execution
        if current_execution is None and self.selected_execution_id is not None:
            current_execution = self._execution_cache_item(self.selected_execution_id)
        history = list(self.compare_history_cache)
        self.execution_compare_history_list.clear()
        if current_execution is None or not history:
            self.execution_compare_history_list.setEnabled(False)
            self._update_compare_history_actions()
            return
        search = self.execution_compare_history_search.text().strip().lower()
        status_filter = self.execution_compare_history_status_filter.currentText()
        sort_mode = self.execution_compare_history_sort_filter.currentText()
        self._pending_compare_history_status = status_filter
        self._pending_compare_history_sort = sort_mode
        filtered_history = []
        for item in history:
            haystack = " ".join(
                [
                    str(item.execution_id),
                    item.status,
                    item.error_code or "",
                    item.error_category or "",
                    item.error_message or "",
                    item.device_serial or "",
                ]
            ).lower()
            if status_filter not in {"", "All statuses"} and item.status != status_filter:
                continue
            if search and search not in haystack:
                continue
            filtered_history.append(item)
        filtered_history = self._sort_compare_history(filtered_history, current_execution)
        if not filtered_history:
            self.execution_compare_history_list.addItem("No compare history matches the current filters.")
            self.execution_compare_history_list.setEnabled(False)
            self.execution_compare_history_summary.setText(
                f"Compare history: 0/{len(history)} shown"
            )
            self.execution_compare_history_summary.setToolTip(self._compare_history_summary_text(current_execution))
            self._update_compare_history_actions()
            return
        self.execution_compare_history_list.setEnabled(True)
        summary_text = self._compare_history_summary_text(current_execution)
        self.execution_compare_history_summary.setText(
            f"Compare history: {len(filtered_history)}/{len(history)} shown"
        )
        self.execution_compare_history_summary.setToolTip(summary_text)
        for item in filtered_history:
            pin_prefix = "[PIN] " if self.pinned_compare_target_id == item.execution_id else ""
            label = f"{pin_prefix}#{item.execution_id}  |  {item.status}  |  {item.error_code or '-'}  |  {item.error_category or '-'}"
            list_item = QListWidgetItem(label)
            list_item.setData(Qt.UserRole, item.execution_id)
            bg, fg = self._compare_history_status_colors(item.status)
            list_item.setBackground(QColor(bg))
            list_item.setForeground(QColor(fg))
            list_item.setIcon(self._compare_history_status_icon(item.status))
            list_item.setToolTip(
                "\n".join(
                    [
                        f"Execution #{item.execution_id}",
                        f"Status: {item.status}",
                        f"Error code: {item.error_code or '-'}",
                        f"Error category: {item.error_category or '-'}",
                        f"Message: {item.error_message or '-'}",
                        "",
                        "Double-click to compare with this failed run.",
                    ]
                )
            )
            self.execution_compare_history_list.addItem(list_item)
        preferred_row = 0
        if self.pinned_compare_target_id is not None:
            for row_index in range(self.execution_compare_history_list.count()):
                row_item = self.execution_compare_history_list.item(row_index)
                if row_item is not None and row_item.data(Qt.UserRole) == self.pinned_compare_target_id:
                    preferred_row = row_index
                    break
        if self.execution_compare_history_list.count() > 0:
            self.execution_compare_history_list.setCurrentRow(preferred_row)
        self._update_compare_history_actions()

    def _clear_compare_history_filters(self) -> None:
        self.execution_compare_history_search.blockSignals(True)
        self.execution_compare_history_search.clear()
        self.execution_compare_history_search.blockSignals(False)
        self.execution_compare_history_status_filter.blockSignals(True)
        self.execution_compare_history_status_filter.setCurrentIndex(0)
        self.execution_compare_history_status_filter.blockSignals(False)
        self.execution_compare_history_sort_filter.blockSignals(True)
        self.execution_compare_history_sort_filter.setCurrentText("Newest first")
        self.execution_compare_history_sort_filter.blockSignals(False)
        self._apply_compare_history_filters()

    def _selected_compare_history_execution_id(self) -> int | None:
        item = self.execution_compare_history_list.currentItem()
        if item is None:
            return None
        execution_id = item.data(Qt.UserRole)
        if execution_id is None:
            return None
        try:
            return int(execution_id)
        except (TypeError, ValueError):
            return None

    def _selected_compare_history_item(self) -> QListWidgetItem | None:
        item = self.execution_compare_history_list.currentItem()
        if item is None or item.data(Qt.UserRole) is None:
            return None
        return item

    def _move_compare_history_selection(self, delta: int) -> None:
        if self.execution_compare_history_list.count() <= 0 or not self.execution_compare_history_list.isEnabled():
            return
        current_row = self.execution_compare_history_list.currentRow()
        if current_row < 0:
            current_row = 0
        target_row = max(0, min(self.execution_compare_history_list.count() - 1, current_row + delta))
        self.execution_compare_history_list.setCurrentRow(target_row)
        item = self.execution_compare_history_list.item(target_row)
        if item is not None:
            self.execution_compare_history_list.scrollToItem(item)

    def _render_selected_compare_history_preview(self) -> None:
        selected_execution_id = self._selected_compare_history_execution_id()
        if selected_execution_id is None:
            self.execution_compare_history_preview.setText("Selected compare run: -")
            self.execution_compare_history_preview.setToolTip(
                "Pick a previous failed run to preview its status and error details here."
            )
            return
        execution = self._execution_cache_item(selected_execution_id)
        if execution is None:
            self.execution_compare_history_preview.setText(f"Selected compare run: #{selected_execution_id}")
            self.execution_compare_history_preview.setToolTip("The selected compare run is not currently cached.")
            return
        current_execution = self._execution_cache_item(self.selected_execution_id) if self.selected_execution_id else None
        preview_text = "  -  ".join(
            [
                f"Selected compare run #{execution.execution_id}",
                f"status {execution.status}",
                f"code {execution.error_code or '-'}",
                f"category {execution.error_category or '-'}",
                f"device {execution.device_serial or '-'}",
            ]
        )
        if current_execution is not None and current_execution.execution_id != execution.execution_id:
            diff_bits: list[str] = []
            if current_execution.status != execution.status:
                diff_bits.append(f"status {execution.status} -> {current_execution.status}")
            if current_execution.error_code != execution.error_code:
                diff_bits.append(f"code {execution.error_code or '-'} -> {current_execution.error_code or '-'}")
            if current_execution.error_category != execution.error_category:
                diff_bits.append(
                    f"category {execution.error_category or '-'} -> {current_execution.error_category or '-'}"
                )
            if diff_bits:
                preview_text += "  |  vs current: " + "; ".join(diff_bits[:3])
        self.execution_compare_history_preview.setText(preview_text)
        self.execution_compare_history_preview.setToolTip(
            "\n".join(
                [
                    f"Execution #{execution.execution_id}",
                    f"Workflow: {execution.workflow_name}",
                    f"Status: {execution.status}",
                    f"Error code: {execution.error_code or '-'}",
                    f"Error category: {execution.error_category or '-'}",
                    f"Message: {execution.error_message or '-'}",
                    f"Created: {self._format_datetime(execution.created_at)}",
                    f"Finished: {self._format_datetime(execution.finished_at)}",
                    (
                        f"Diff vs current: {self._build_failed_run_diff_summary(current_execution, execution)}"
                        if current_execution is not None and current_execution.execution_id != execution.execution_id
                        else "Diff vs current: -"
                    ),
                ]
            )
        )

    def _update_compare_history_actions(self) -> None:
        has_selection = self._selected_compare_history_execution_id() is not None
        self.compare_selected_history_button.setEnabled(has_selection)
        self.previous_compare_history_button.setEnabled(has_selection and self.execution_compare_history_list.currentRow() > 0)
        self.next_compare_history_button.setEnabled(
            has_selection and 0 <= self.execution_compare_history_list.currentRow() < self.execution_compare_history_list.count() - 1
        )
        self.open_selected_history_diagnostics_button.setEnabled(has_selection)
        self.open_selected_history_artifact_button.setEnabled(
            has_selection and self._artifact_path_for_execution(self._selected_compare_history_execution_id() or -1) is not None
        )
        self.copy_selected_history_diagnostics_path_button.setEnabled(has_selection)
        self.open_selected_history_folder_button.setEnabled(has_selection)
        self.select_selected_history_run_button.setEnabled(has_selection)
        self.copy_selected_history_button.setEnabled(has_selection)
        self._render_selected_compare_history_preview()

    def _build_failed_run_comparison(self, current: ExecutionListItem, previous: ExecutionListItem) -> str:
        current_steps = self.execution_service.list_execution_step_runs(current.execution_id)
        previous_steps = self.execution_service.list_execution_step_runs(previous.execution_id)
        current_failure = next(
            (item for item in current_steps if item.status in {"failed", "timed_out", "cancelled", "orphaned"} or item.error_code),
            None,
        )
        previous_failure = next(
            (item for item in previous_steps if item.status in {"failed", "timed_out", "cancelled", "orphaned"} or item.error_code),
            None,
        )
        lines = [
            f"Current: #{current.execution_id} status={current.status} code={current.error_code or '-'} category={current.error_category or '-'}",
            f"Previous: #{previous.execution_id} status={previous.status} code={previous.error_code or '-'} category={previous.error_category or '-'}",
            "",
            f"Current error: {current.error_message or '-'}",
            f"Previous error: {previous.error_message or '-'}",
        ]
        if current_failure is not None:
            lines.append(
                f"Current first failed step: {current_failure.step_key or current_failure.step_type} "
                f"[{current_failure.status}] code={current_failure.error_code or '-'}"
            )
        if previous_failure is not None:
            lines.append(
                f"Previous first failed step: {previous_failure.step_key or previous_failure.step_type} "
                f"[{previous_failure.status}] code={previous_failure.error_code or '-'}"
            )
        return "\n".join(lines)

    def _build_failed_run_diff_summary(self, current: ExecutionListItem, previous: ExecutionListItem) -> str:
        parts: list[str] = []
        if current.error_code != previous.error_code:
            parts.append(f"<b>Code changed:</b> {previous.error_code or '-'} -> {current.error_code or '-'}")
        if current.error_category != previous.error_category:
            parts.append(
                f"<b>Category changed:</b> {previous.error_category or '-'} -> {current.error_category or '-'}"
            )
        if current.status != previous.status:
            parts.append(f"<b>Status changed:</b> {previous.status} -> {current.status}")
        if current.error_message != previous.error_message:
            parts.append("<b>Error message changed.</b>")
        if not parts:
            parts.append("<b>No major diff in status/code/category.</b>")
        return " &nbsp; ".join(parts)

    def _build_execution_compare_column(self, execution: ExecutionListItem) -> str:
        step_runs = self.execution_service.list_execution_step_runs(execution.execution_id)
        logs = self.execution_service.list_execution_logs(execution.execution_id)
        lines = [
            f"Execution #{execution.execution_id}",
            f"Status: {execution.status}",
            f"Workflow: {execution.workflow_name}",
            f"Device: {execution.device_serial or '-'}",
            f"Error code: {execution.error_code or '-'}",
            f"Error category: {execution.error_category or '-'}",
            f"Error message: {execution.error_message or '-'}",
            "",
            "Failed steps:",
        ]
        failed_steps = [
            step for step in step_runs if step.status in {"failed", "timed_out", "cancelled", "orphaned"} or step.error_code
        ]
        if failed_steps:
            for step in failed_steps[:5]:
                lines.append(
                    f"- step {step.step_index} {step.step_key or step.step_type} [{step.status}] "
                    f"code={step.error_code or '-'} msg={step.error_message or '-'}"
                )
        else:
            lines.append("- none")
        lines.extend(["", "Relevant logs:"])
        relevant_logs = [
            log for log in logs if log.level in {"ERROR", "WARNING"} or log.error_code or log.error_category
        ]
        if relevant_logs:
            for log in relevant_logs[:5]:
                lines.append(
                    f"- {self._format_datetime(log.created_at)} [{log.level}] "
                    f"code={log.error_code or '-'} {log.message}"
                )
        else:
            lines.append("- none")
        return "\n".join(lines)

    def _build_execution_compare_html(self, execution: ExecutionListItem, reference: ExecutionListItem | None = None) -> str:
        def row(label: str, value: str, changed: bool = False) -> str:
            style = "background:#f5e6c8; border-radius:4px; padding:1px 4px;" if changed else ""
            return f"<div><b>{label}:</b> <span style='{style}'>{value}</span></div>"

        parts = [
            row("Execution", f"#{execution.execution_id}"),
            row("Status", execution.status, reference is not None and execution.status != reference.status),
            row("Workflow", execution.workflow_name),
            row("Device", execution.device_serial or "-"),
            row("Error code", execution.error_code or "-", reference is not None and execution.error_code != reference.error_code),
            row(
                "Error category",
                execution.error_category or "-",
                reference is not None and execution.error_category != reference.error_category,
            ),
            row(
                "Error message",
                execution.error_message or "-",
                reference is not None and execution.error_message != reference.error_message,
            ),
            "<br><b>Details</b>",
        ]
        details = self._build_execution_compare_column(execution).splitlines()[7:]
        for line in details:
            parts.append(f"<div>{line}</div>")
        return "".join(parts)

    def _focus_first_failed_step_and_log(self) -> None:
        for row in range(self.execution_step_table.rowCount()):
            status_item = self.execution_step_table.item(row, 3)
            code_item = self.execution_step_table.item(row, 5)
            status_text = (status_item.text().strip().lower() if status_item is not None else "")
            code_text = (code_item.text().strip() if code_item is not None else "")
            if status_text in {"failed", "timed_out", "cancelled", "orphaned"} or code_text not in {"", "-"}:
                self.execution_step_table.setCurrentCell(row, 0)
                self.execution_step_table.selectRow(row)
                break
        text = self.execution_log_view.toPlainText()
        if text:
            cursor = self.execution_log_view.textCursor()
            cursor.movePosition(QTextCursor.Start)
            self.execution_log_view.setTextCursor(cursor)
            self.execution_log_view.ensureCursorVisible()

    def _build_failure_timeline_summary(self) -> str:
        timeline_parts: list[str] = []
        for step_run in self.execution_step_run_cache:
            if step_run.status in {"failed", "timed_out", "cancelled", "orphaned"} or step_run.error_code:
                timeline_parts.append(
                    f"step {step_run.step_index}:{step_run.step_key or step_run.step_type} "
                    f"[{step_run.status}] {step_run.error_code or '-'}"
                )
        for log in self.execution_log_cache:
            if log.level in {"ERROR", "WARNING"} or log.error_code or log.error_category:
                timestamp = self._format_datetime(log.created_at)
                timeline_parts.append(
                    f"log {timestamp} [{log.level}] {log.error_code or '-'} {log.message}"
                )
        if not timeline_parts:
            return "Failure timeline: no failure signals recorded for this execution."
        return "Failure timeline: " + "  ->  ".join(timeline_parts[:5])

    def _select_execution_row_by_id(self, execution_id: int) -> None:
        for row in range(self.execution_table.rowCount()):
            item = self.execution_table.item(row, 0)
            if item is None:
                continue
            if item.text() == str(execution_id):
                self.execution_table.setCurrentCell(row, 0)
                self.execution_table.selectRow(row)
                return

    def _render_execution_logs(self, logs: list[ExecutionLogItem]) -> None:
        self.execution_log_view.clear()
        if not logs:
            self.execution_log_view.setPlainText("No logs recorded for this execution yet.")
            self.execution_log_view.setToolTip("No structured error details are available in the execution logs.")
            return
        lines: list[str] = []
        for log in logs:
            timestamp = self._format_datetime(log.created_at)
            step_ref = f" step_run={log.step_run_id}" if log.step_run_id is not None else ""
            error_suffix = ""
            if log.error_code or log.error_category:
                error_suffix = f" | code={log.error_code or '-'} category={log.error_category or '-'}"
            lines.append(f"[{timestamp}] {log.level}{step_ref}{error_suffix} | {log.message}")
        self.execution_log_view.setPlainText("\n".join(lines))
        self.execution_log_view.setToolTip(self._error_log_tooltip(logs))

    def _render_execution_artifacts(self, artifacts: list[ArtifactItem]) -> None:
        self.execution_artifact_list.clear()
        if not artifacts:
            self.execution_artifact_summary.setText("Artifacts: no artifacts recorded for this execution yet")
            self.execution_artifact_preview.clear()
            self.execution_artifact_preview.setText("Image preview will appear here when you select a screenshot artifact.")
            return
        self.execution_artifact_summary.setText(f"Artifacts: {len(artifacts)} file(s) recorded")
        for artifact in artifacts:
            label = f"#{artifact.artifact_id} | {artifact.artifact_type} | {Path(artifact.file_path).name}"
            if artifact.step_run_id is not None:
                label += f" | step_run={artifact.step_run_id}"
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, artifact.file_path)
            item.setIcon(self._artifact_icon_for_path(artifact.file_path, artifact.artifact_type))
            self.execution_artifact_list.addItem(item)
        self._update_artifact_preview()

    def _update_artifact_preview(self) -> None:
        item = self.execution_artifact_list.currentItem()
        if item is None:
            self.execution_artifact_preview.clear()
            self.execution_artifact_preview.setText("Image preview will appear here when you select a screenshot artifact.")
            return
        file_path = str(item.data(Qt.UserRole) or "").strip()
        path = Path(file_path)
        if not path.exists() or path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".bmp", ".gif"}:
            self.execution_artifact_preview.clear()
            self.execution_artifact_preview.setText("Preview is available for image artifacts only.")
            return
        pixmap = QPixmap(str(path))
        if pixmap.isNull():
            self.execution_artifact_preview.clear()
            self.execution_artifact_preview.setText("Unable to load image preview.")
            return
        scaled = pixmap.scaled(420, 220, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.execution_artifact_preview.setPixmap(scaled)

    def _execution_cache_item(self, execution_id: int) -> ExecutionListItem | None:
        for item in self.execution_cache:
            if item.execution_id == execution_id:
                return item
        return None

    def _render_execution_details(self, execution: ExecutionListItem | None) -> None:
        if execution is None:
            self.execution_detail_title.setText("No execution selected")
            self.execution_detail_meta.setText("Select an execution from the run history to inspect its details.")
            self.execution_status_badge.setText("Status -")
            self.execution_progress_badge.setText("0/0 Steps")
            self.execution_error_code_badge.setText("Code -")
            self.execution_error_category_badge.setText("Category -")
            self.execution_error_code_badge.setToolTip(self._error_code_tooltip(None))
            self.execution_error_category_badge.setToolTip(self._error_category_tooltip(None))
            self.execution_last_error_summary.setText("Last error: -")
            self.execution_last_error_summary.setToolTip("No structured execution error is available for the selected run.")
            self.execution_compare_target_summary.setText(
                f"Compare target: #{self.pinned_compare_target_id}" if self.pinned_compare_target_id is not None else "Compare target: auto"
            )
            self._populate_compare_history_list(None)
            self._set_execution_status_badge_style("")
            self._set_execution_error_badge_style(self.execution_error_code_badge, "")
            self._set_execution_error_badge_style(self.execution_error_category_badge, "")
            self.execution_detail_description.setText(
                "Workflow, device, trigger, and timing information will appear here."
            )
            self.execution_failure_timeline.setText("Failure timeline: -")
            self.execution_failure_timeline.setToolTip("No failure timeline is available for the selected run.")
            self.execution_empty_actions.setVisible(True)
            self.copy_error_summary_button.setEnabled(False)
            self.copy_diagnostics_path_button.setEnabled(False)
            self.copy_full_diagnostics_button.setEnabled(False)
            self.open_latest_diagnostics_button.setEnabled(False)
            self.compare_failed_run_button.setEnabled(False)
            self.clear_compare_pin_button.setEnabled(self.pinned_compare_target_id is not None)
            self.open_latest_compare_report_button.setEnabled(False)
            self.copy_compare_history_button.setEnabled(False)
            self.compare_selected_history_button.setEnabled(False)
            self.open_selected_history_diagnostics_button.setEnabled(False)
            self.copy_selected_history_button.setEnabled(False)
            self.open_latest_artifact_button.setEnabled(False)
            self.open_execution_folder_button.setEnabled(False)
            return
        self.execution_detail_title.setText(f"Execution #{execution.execution_id}")
        self.execution_detail_meta.setText(
            "  -  ".join(
                [
                    execution.workflow_name,
                    f"device {execution.device_serial or '-'}",
                    f"trigger {execution.trigger_source}",
                ]
            )
        )
        self.execution_status_badge.setText(f"Status {execution.status}")
        self._set_execution_status_badge_style(execution.status)
        self.execution_progress_badge.setText(f"{execution.current_step_index}/{execution.step_count} Steps")
        self.execution_error_code_badge.setText(f"Code {execution.error_code or '-'}")
        self.execution_error_category_badge.setText(f"Category {execution.error_category or '-'}")
        self._set_execution_error_badge_style(self.execution_error_code_badge, execution.error_code or "")
        self._set_execution_error_badge_style(self.execution_error_category_badge, execution.error_category or "")
        self.execution_error_code_badge.setToolTip(self._error_code_tooltip(execution.error_code))
        self.execution_error_category_badge.setToolTip(self._error_category_tooltip(execution.error_category))
        self.execution_detail_description.setText(
            "  -  ".join(
                [
                    f"Version {execution.workflow_version_number or '-'}",
                    f"Created {self._format_datetime(execution.created_at)}",
                    f"Started {self._format_datetime(execution.started_at)}",
                    f"Finished {self._format_datetime(execution.finished_at)}",
                    f"Error {execution.error_message or '-'}",
                    f"Code {execution.error_code or '-'}",
                    f"Category {execution.error_category or '-'}",
                ]
            )
        )
        self.execution_last_error_summary.setText(
            f"Last error: {execution.error_code or '-'} / {execution.error_category or '-'}"
        )
        self.execution_last_error_summary.setToolTip(
            "\n".join(
                [
                    self._error_code_tooltip(execution.error_code),
                    self._error_category_tooltip(execution.error_category),
                ]
            ).strip()
        )
        self.execution_compare_target_summary.setText(
            f"Compare target: #{self.pinned_compare_target_id}" if self.pinned_compare_target_id is not None else "Compare target: auto"
        )
        self.execution_compare_target_summary.setToolTip(
            "Pinned compare target is active."
            if self.pinned_compare_target_id is not None
            else "Compare uses the nearest previous failed run automatically."
        )
        self._populate_compare_history_list(execution)
        failure_timeline = self._build_failure_timeline_summary()
        self.execution_failure_timeline.setText(failure_timeline)
        self.execution_failure_timeline.setToolTip(failure_timeline)
        self.execution_empty_actions.setVisible(False)
        self.resume_execution_button.setEnabled(execution.status in {"failed", "timed_out", "orphaned", "cancel_requested"})
        self.cancel_execution_button.setEnabled(execution.status in {"created", "running", "cancel_requested"})
        self.copy_error_summary_button.setEnabled(True)
        self.copy_diagnostics_path_button.setEnabled(True)
        self.copy_full_diagnostics_button.setEnabled(True)
        self.open_latest_diagnostics_button.setEnabled(True)
        self.compare_failed_run_button.setEnabled(self._find_previous_failed_execution(execution) is not None)
        self.clear_compare_pin_button.setEnabled(self.pinned_compare_target_id is not None)
        self.open_latest_compare_report_button.setEnabled(self._latest_compare_report_path(execution.execution_id) is not None)
        self.copy_compare_history_button.setEnabled(bool(self._failed_execution_history(execution)))
        self._update_compare_history_actions()
        self.open_latest_artifact_button.setEnabled(bool(self.execution_artifact_cache))
        self.open_execution_folder_button.setEnabled(True)

    def _apply_execution_detail_filters(self) -> None:
        step_search = self.execution_step_search_input.text().strip().lower()
        step_status = self.execution_step_status_filter.currentText()
        step_error_code = (
            self.execution_step_error_code_filter.currentText()
            if self.execution_step_error_code_filter.count()
            else "All step error codes"
        )
        step_error_category = (
            self.execution_step_error_category_filter.currentText()
            if self.execution_step_error_category_filter.count()
            else "All step error categories"
        )
        filtered_steps = [
            item
            for item in self.execution_step_run_cache
            if (step_status == "All step statuses" or item.status == step_status)
            and (step_error_code == "All step error codes" or (item.error_code or "-") == step_error_code)
            and (
                step_error_category == "All step error categories"
                or (item.error_category or "-") == step_error_category
            )
            and (
                not step_search
                or step_search in (item.step_key or "").lower()
                or step_search in item.step_type.lower()
                or step_search in (item.error_message or "").lower()
                or step_search in (item.error_code or "").lower()
                or step_search in (item.error_category or "").lower()
            )
        ]
        if self.selected_execution_id is None:
            self.execution_step_summary.setText("Step runs: select an execution to inspect")
        else:
            self.execution_step_summary.setText(
                f"Step runs: {len(filtered_steps)} shown of {len(self.execution_step_run_cache)} for execution #{self.selected_execution_id}"
            )
        self._populate_execution_step_table(filtered_steps)

        log_search = self.execution_log_search_input.text().strip().lower()
        log_level = self.execution_log_level_filter.currentText()
        log_error_code = (
            self.execution_log_error_code_filter.currentText()
            if self.execution_log_error_code_filter.count()
            else "All log error codes"
        )
        log_error_category = (
            self.execution_log_error_category_filter.currentText()
            if self.execution_log_error_category_filter.count()
            else "All log error categories"
        )
        filtered_logs = [
            item
            for item in self.execution_log_cache
            if (log_level == "All log levels" or item.level == log_level)
            and (log_error_code == "All log error codes" or (item.error_code or "-") == log_error_code)
            and (
                log_error_category == "All log error categories"
                or (item.error_category or "-") == log_error_category
            )
            and (
                not log_search
                or log_search in item.message.lower()
                or log_search in (item.error_code or "").lower()
                or log_search in (item.error_category or "").lower()
            )
        ]
        if self.selected_execution_id is None:
            self.execution_log_summary.setText("Execution logs: select an execution to inspect")
        else:
            self.execution_log_summary.setText(
                f"Execution logs: {len(filtered_logs)} shown of {len(self.execution_log_cache)} for execution #{self.selected_execution_id}"
            )
        self._render_execution_logs(filtered_logs)

        artifact_search = self.execution_artifact_search_input.text().strip().lower()
        artifact_type = self.execution_artifact_type_filter.currentText()
        filtered_artifacts = [
            item
            for item in self.execution_artifact_cache
            if (artifact_type == "All artifact types" or item.artifact_type == artifact_type)
            and (
                not artifact_search
                or artifact_search in item.artifact_type.lower()
                or artifact_search in Path(item.file_path).name.lower()
            )
        ]
        if self.selected_execution_id is None:
            self.execution_artifact_summary.setText("Artifacts: select an execution to inspect")
        else:
            self.execution_artifact_summary.setText(
                f"Artifacts: {len(filtered_artifacts)} shown of {len(self.execution_artifact_cache)} for execution #{self.selected_execution_id}"
            )
        self._render_execution_artifacts(filtered_artifacts)

    def _selected_device(self) -> Device | None:


        row = self.device_table.currentRow()
        if row < 0:
            return None
        item = self.device_table.item(row, 0)
        if item is None:
            return None
        return self.device_service.get_device_by_serial(item.text())
    def _selected_workflow(self) -> Workflow | None:
        row = self.workflow_table.currentRow()
        if row < 0:
            return None
        item = self.workflow_table.item(row, 0)
        if item is None:
            return None
        workflow_id = int(item.text())
        for workflow in self.workflow_service.list_workflows():
            if workflow.id == workflow_id:
                return workflow
        return None

    def _refresh_selected_workflow_steps(self) -> None:
        if self.selected_workflow_id is None:
            self._populate_step_table([])
            self.step_summary.setText("0 steps")
            return
        steps = self.workflow_service.get_workflow_steps(self.selected_workflow_id)
        self._populate_step_table(steps)
        self.step_summary.setText(f"{len(steps)} steps")

    def _format_datetime(self, value: datetime | None) -> str:
        return value.strftime("%Y-%m-%d %H:%M:%S") if value is not None else "-"

    def _prepare_execution_run(self, execution_id: int, *, label: str) -> None:
        self._load_executions()
        if self.execution_focus_on_run:
            self.tabs.setCurrentWidget(self.executions_tab)
        self._select_execution_row_by_id(execution_id)
        self._set_runtime_banner(label, state="Starting", progress_value=5, progress_max=0)
        self.statusBar().showMessage(label, 4000)
        self.log_view.append(f"[runner] {label}")
        QApplication.processEvents()

    def _finalize_execution_run(self, run_result, *, origin_label: str) -> None:
        self._load_executions()
        self._select_execution_row_by_id(run_result.execution_id)
        if run_result.status == "succeeded":
            final_state = "Succeeded"
        elif run_result.status == "succeeded_with_errors":
            final_state = "Completed With Errors"
        elif run_result.status == "cancelled":
            final_state = "Cancelled"
        else:
            final_state = "Failed"
        progress = 100
        total_steps = max(int(run_result.total_steps or 0), 1)
        completed_steps = int(run_result.completed_steps or 0)
        self._set_runtime_banner(
            f"Execution #{run_result.execution_id} finished: {completed_steps}/{total_steps} step(s)",
            state=final_state,
            progress_value=progress,
            progress_max=100,
        )
        self.log_view.append(
            f"[runner] {origin_label} -> execution #{run_result.execution_id} finished with status={run_result.status} ({completed_steps}/{total_steps} steps)."
        )
        if getattr(run_result, "error_message", None):
            self.log_view.append(f"[runner] Error: {run_result.error_message}")
        self.statusBar().showMessage(f"Execution #{run_result.execution_id} {run_result.status}", 5000)

    def _refresh_runtime_banner_from_execution_cache(self) -> None:
        if self.active_runtime_thread is None:
            return
        active_item = next(
            (
                item
                for item in self.execution_cache
                if item.status in {"running", "queued", "claimed"}
            ),
            None,
        )
        if active_item is None:
            return
        total = max(active_item.step_count, 1)
        progress = min(active_item.current_step_index, total)
        self._set_runtime_banner(
            f"Execution #{active_item.execution_id} is {active_item.status} ({progress}/{total} step(s))",
            state=active_item.status.title(),
            progress_value=progress,
            progress_max=total,
        )

    def _on_execution_progress_event(self, event: object) -> None:
        if not isinstance(event, ExecutionProgressEvent):
            return
        total = max(int(event.total_steps or 0), 1)
        progress_value = min(max(int(event.completed_steps or 0), 0), total)
        status_label = event.status.replace("_", " ").title()
        message = f"Execution #{event.execution_id}: {event.message}"
        self._set_runtime_banner(
            f"{message} ({progress_value}/{total} step(s))",
            state=status_label,
            progress_value=progress_value,
            progress_max=total,
        )
        self.statusBar().showMessage(message, 3000)
        self.log_view.append(f"[progress] {message}")
        self.execution_cache = self.execution_service.list_executions()
        self._refresh_execution_filter_options()
        self._apply_execution_filters()
        self._select_execution_row_by_id(event.execution_id)

    def _set_workflow_steps_badge_style(self, step_count: int) -> None:
        if step_count <= 0:
            background = "#ece4d8"
            border = "#dacdbb"
            color = "#6c6257"
        elif step_count <= 3:
            background = "#dcefee"
            border = "#bddedb"
            color = "#214f57"
        elif step_count <= 8:
            background = "#f5e6c8"
            border = "#e6cf9b"
            color = "#7a5a1f"
        else:
            background = "#f2d6d0"
            border = "#dfb4a8"
            color = "#7c2f23"
        self.workflow_steps_badge.setStyleSheet(
            f"background: {background}; border: 1px solid {border}; color: {color};"
        )

    def _set_execution_status_badge_style(self, status: str) -> None:
        normalized = status.strip().lower()
        if normalized in {"succeeded"}:
            background, border, color = "#dcefee", "#bddedb", "#214f57"
        elif normalized in {"succeeded_with_errors"}:
            background, border, color = "#f5e6c8", "#e6cf9b", "#7a5a1f"
        elif normalized in {"running", "claimed", "queued"}:
            background, border, color = "#dbe7f6", "#bfd0ea", "#24476b"
        elif normalized in {"cancel_requested"}:
            background, border, color = "#f5e6c8", "#e6cf9b", "#7a5a1f"
        elif normalized in {"failed", "cancelled", "timed_out", "orphaned"}:
            background, border, color = "#f2d6d0", "#dfb4a8", "#7c2f23"
        else:
            background, border, color = "#ece4d8", "#dacdbb", "#6c6257"
        self.execution_status_badge.setStyleSheet(
            f"background: {background}; border: 1px solid {border}; color: {color};"
        )

    def _set_execution_error_badge_style(self, badge: QLabel, value: str) -> None:
        normalized = value.strip().lower()
        if not normalized or normalized == "-":
            background, border, color = "#ece4d8", "#dacdbb", "#6c6257"
        elif "timeout" in normalized:
            background, border, color = "#f5e6c8", "#e6cf9b", "#7a5a1f"
        elif any(token in normalized for token in {"adb", "device", "runner"}):
            background, border, color = "#dbe7f6", "#bfd0ea", "#24476b"
        elif any(token in normalized for token in {"config", "validation"}):
            background, border, color = "#efe1c8", "#e0c89c", "#7b5a18"
        else:
            background, border, color = "#f2d6d0", "#dfb4a8", "#7c2f23"
        badge.setStyleSheet(
            f"background: {background}; border: 1px solid {border}; color: {color}; padding: 2px 7px; font-size: 10px;"
        )

    def _error_code_tooltip(self, code: str | None) -> str:
        normalized = (code or "").strip().upper()
        if not normalized or normalized == "-":
            return "No structured error code is recorded for this item."
        explanations = {
            "STEP_TIMEOUT": "The step ran longer than its configured timeout budget.",
            "ADB_TIMEOUT": "An adb command did not finish before the command timeout expired.",
            "ADB_NOT_FOUND": "The configured adb executable could not be found.",
            "ADB_COMMAND_FAILED": "adb returned a non-zero result or the requested device command failed.",
            "STEP_CONFIG_ERROR": "The step configuration or params_json is invalid for this action.",
            "DEVICE_NOT_READY": "The target device is offline, unavailable, or failed readiness checks.",
            "STEP_RUNTIME_ERROR": "The step failed during execution with an unclassified runtime error.",
            "RUNNER_STALE": "The runner stopped updating progress and the execution was marked stale for recovery.",
        }
        return f"{normalized}: {explanations.get(normalized, 'Structured execution error captured for this run.')}"

    def _error_category_tooltip(self, category: str | None) -> str:
        normalized = (category or "").strip().lower()
        if not normalized or normalized == "-":
            return "No structured error category is recorded for this item."
        explanations = {
            "timeout": "Timeout-related failures, including steps or commands that exceeded their budget.",
            "device": "Problems related to device readiness, connectivity, or availability.",
            "infrastructure": "Tooling or environment failures such as adb not being available.",
            "configuration": "Workflow or step configuration problems that should be fixed before retrying.",
            "runtime": "Unexpected runtime failures while executing the step logic.",
            "recovery": "Recovery or stale-run handling events recorded by the runner.",
        }
        return f"{normalized}: {explanations.get(normalized, 'Structured execution error category captured for this run.')}"

    def _error_log_tooltip(self, logs: list[ExecutionLogItem]) -> str:
        codes = sorted({log.error_code for log in logs if log.error_code})
        categories = sorted({log.error_category for log in logs if log.error_category})
        if not codes and not categories:
            return "No structured error details are attached to these execution logs."
        lines = ["Structured error details in this log view:"]
        for code in codes:
            lines.append(f"- {self._error_code_tooltip(code)}")
        for category in categories:
            lines.append(f"- {self._error_category_tooltip(category)}")
        return "\n".join(lines)

    def _matches_execution_preset(self, execution: ExecutionListItem, preset: str) -> bool:
        normalized = preset.strip().lower()
        if normalized in {"", "custom"}:
            return True
        status = (execution.status or "").lower()
        category = (execution.error_category or "").lower()
        code = (execution.error_code or "").lower()
        if normalized == "failures only":
            return status in {"failed", "cancelled", "timed_out", "orphaned"} or bool(category or code)
        if normalized == "timeouts only":
            return status == "timed_out" or category == "timeout" or "timeout" in code
        if normalized == "recovery issues":
            return status in {"orphaned", "cancel_requested"} or category == "recovery" or "runner" in code
        return True

    def _build_execution_error_mix_html(self, executions: list[ExecutionListItem]) -> str:
        counts = {
            "Timeout": sum(1 for item in executions if (item.error_category or "") == "timeout"),
            "Device": sum(1 for item in executions if (item.error_category or "") == "device"),
            "Config": sum(1 for item in executions if (item.error_category or "") == "configuration"),
            "Runtime": sum(1 for item in executions if (item.error_category or "") == "runtime"),
        }
        if sum(counts.values()) <= 0:
            return "Error Mix: no categorized errors in this session view"
        colors = {
            "Timeout": "#b67c1f",
            "Device": "#2b5f8a",
            "Config": "#8a5d1a",
            "Runtime": "#8a2f2f",
        }
        segments: list[str] = ["<b>Error Mix:</b>"]
        for label, count in counts.items():
            if count <= 0:
                continue
            segments.append(
                f"<span style='color:{colors[label]}; font-weight:700;'>&#9632;</span> "
                f"<span style='color:#4e463d;'>{label} {count}</span>"
            )
        return " &nbsp; ".join(segments)
        counts = {
            "Timeout": sum(1 for item in executions if (item.error_category or "") == "timeout"),
            "Device": sum(1 for item in executions if (item.error_category or "") == "device"),
            "Config": sum(1 for item in executions if (item.error_category or "") == "configuration"),
            "Runtime": sum(1 for item in executions if (item.error_category or "") == "runtime"),
        }
        total = sum(counts.values())
        if total <= 0:
            return "Error Mix: no categorized errors in this session view"
        colors = {
            "Timeout": "#b67c1f",
            "Device": "#2b5f8a",
            "Config": "#8a5d1a",
            "Runtime": "#8a2f2f",
        }
        segments: list[str] = ["<b>Error Mix:</b>"]
        for label, count in counts.items():
            if count <= 0:
                continue
            width = max(1, int(round((count / total) * 12)))
            bar = "■" * width
            segments.append(
                f"<span style='color:{colors[label]}; font-weight:700;'>{bar}</span> "
                f"<span style='color:#4e463d;'>{label} {count}</span>"
            )
        return " &nbsp; ".join(segments)

    def _artifact_icon_for_path(self, file_path: str, artifact_type: str) -> QIcon:
        path = Path(file_path)
        suffix = path.suffix.lower()
        if suffix in {".png", ".jpg", ".jpeg", ".bmp", ".gif"} and path.exists():
            pixmap = QPixmap(str(path))
            if not pixmap.isNull():
                return QIcon(pixmap.scaled(28, 28, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        provider = QFileIconProvider()
        if path.exists():
            return provider.icon(str(path))
        if artifact_type == "screenshot":
            return self.style().standardIcon(QStyle.SP_FileIcon)
        if artifact_type == "report":
            return self.style().standardIcon(QStyle.SP_FileDialogDetailedView)
        return self.style().standardIcon(QStyle.SP_FileIcon)

    def _on_workflow_selection_changed(self) -> None:
        workflow = self._selected_workflow()
        if workflow is None:
            return
        self.selected_workflow_id = workflow.id
        self.selected_step_id = None
        version_number = self.workflow_service.get_active_version_number(workflow)
        step_count = len(self.workflow_service.get_workflow_steps(workflow.id))
        self.workflow_detail_title.setText(workflow.name)
        self.workflow_detail_meta.setText(
            "  -  ".join(
                [
                    f"Workflow #{workflow.id}",
                    "Ready to edit or run",
                ]
            )
        )
        self.workflow_version_badge.setText(f"Version {version_number if version_number is not None else '-'}")
        self.workflow_steps_badge.setText(f"{step_count} Steps")
        self._set_workflow_steps_badge_style(step_count)
        self.workflow_detail_description.setText(
            workflow.description or "No description provided for this workflow yet."
        )
        self.workflow_empty_actions.setVisible(False)
        self.workflow_card_edit_button.setEnabled(True)
        self.workflow_card_run_button_duplicate.setEnabled(True)
        self.workflow_card_run_primary_button.setEnabled(True)
        self._refresh_selected_workflow_steps()
        self._clear_step_form()
        self.statusBar().showMessage(f"Selected workflow #{workflow.id}", 3000)

    def _on_step_selection_changed(self) -> None:
        step_id = self._selected_step_id_from_table()
        if step_id is None:
            self.selected_step_id = None
            self._update_graph_history_controls()
            if getattr(self, "current_step_graph_steps", None):
                self._update_step_graph_preview(self.current_step_graph_steps)
            return
        step = self.workflow_service.get_workflow_step(step_id)
        if step is None:
            self.selected_step_id = None
            self._update_graph_history_controls()
            if getattr(self, "current_step_graph_steps", None):
                self._update_step_graph_preview(self.current_step_graph_steps)
            return
        self.selected_step_id = step.id
        self._update_graph_history_controls()
        if getattr(self, "current_step_graph_steps", None):
            self._update_step_graph_preview(self.current_step_graph_steps)
        self._focus_selected_step_in_graph()
        self.statusBar().showMessage(
            f"Selected step #{step.id}: {step.step_key} ({step.step_type})",
            3000,
        )

    def _on_create_workflow(self) -> None:
        dialog = WorkflowEditorDialog(self, title="Create Workflow")
        if dialog.exec() != QDialog.Accepted:
            return
        payload = dialog.payload()
        try:
            workflow = self.workflow_service.create_workflow(payload)
        except ValueError as exc:
            QMessageBox.warning(self, "Workflow", str(exc))
            return
        self._load_workflows()
        self._select_workflow_row_by_id(workflow.id)
        self.log_view.append(f"[workflows] Created workflow #{workflow.id}: {workflow.name}")
        self.statusBar().showMessage("Workflow created", 4000)
        logger.info("Created workflow %s", workflow.name)

    def _on_update_workflow(self) -> None:
        if self.selected_workflow_id is None:
            QMessageBox.information(self, "Workflow", "Select a workflow to update.")
            return
        current_workflow = self._selected_workflow()
        if current_workflow is None:
            QMessageBox.warning(self, "Workflow", "Selected workflow was not found.")
            return
        dialog = WorkflowEditorDialog(self, title="Edit Workflow", workflow=current_workflow)
        if dialog.exec() != QDialog.Accepted:
            return
        payload = dialog.payload()
        try:
            workflow = self.workflow_service.update_workflow(self.selected_workflow_id, payload)
        except ValueError as exc:
            QMessageBox.warning(self, "Workflow", str(exc))
            return
        self._load_workflows()
        self._select_workflow_row_by_id(workflow.id)
        self.log_view.append(f"[workflows] Updated workflow #{workflow.id}: {workflow.name}")
        self.statusBar().showMessage("Workflow updated", 4000)
        logger.info("Updated workflow %s", workflow.name)

    def _on_delete_workflow(self) -> None:
        workflow = self._selected_workflow()
        if workflow is None:
            QMessageBox.information(self, "Workflow", "Select a workflow to delete.")
            return
        answer = QMessageBox.question(self, "Delete Workflow", f"Delete workflow '{workflow.name}'?")
        if answer != QMessageBox.Yes:
            return
        self.workflow_service.delete_workflow(workflow.id)
        self._load_workflows()
        self._clear_workflow_form()
        self.log_view.append(f"[workflows] Deleted workflow #{workflow.id}: {workflow.name}")
        self.statusBar().showMessage("Workflow deleted", 4000)
        logger.info("Deleted workflow %s", workflow.name)

    def _on_duplicate_workflow(self) -> None:
        workflow = self._selected_workflow()
        if workflow is None:
            QMessageBox.information(self, "Workflow", "Select a workflow to duplicate.")
            return
        try:
            duplicated = self.workflow_service.duplicate_workflow(workflow.id)
        except ValueError as exc:
            QMessageBox.warning(self, "Workflow", str(exc))
            return
        self._load_workflows()
        self._select_workflow_row_by_id(duplicated.id)
        self.log_view.append(f"[workflows] Duplicated workflow #{workflow.id} -> #{duplicated.id}: {duplicated.name}")
        self.statusBar().showMessage("Workflow duplicated", 4000)
        logger.info("Duplicated workflow %s -> %s", workflow.name, duplicated.name)

    def _on_export_workflow(self) -> None:
        workflow = self._selected_workflow()
        if workflow is None:
            QMessageBox.information(self, "Workflow", "Select a workflow to export.")
            return
        safe_name = "".join(char if char.isalnum() or char in {"-", "_"} else "_" for char in workflow.name).strip("_") or f"workflow_{workflow.id}"
        default_path = str(self.config.artifact_dir / f"{safe_name}.workflow.json")
        target_path, _ = QFileDialog.getSaveFileName(
            self,
            "Export Workflow",
            default_path,
            "Workflow JSON (*.json);;All Files (*)",
        )
        if not target_path:
            return
        try:
            output_path = self.workflow_service.export_workflow(workflow.id, target_path)
        except ValueError as exc:
            QMessageBox.warning(self, "Workflow", str(exc))
            return
        self.log_view.append(f"[workflows] Exported workflow #{workflow.id} to {output_path}")
        self.statusBar().showMessage("Workflow exported", 4000)
        os.startfile(str(output_path))

    def _on_import_workflow(self) -> None:
        source_path, _ = QFileDialog.getOpenFileName(
            self,
            "Import Workflow",
            str(self.config.artifact_dir),
            "Workflow JSON (*.json);;All Files (*)",
        )
        if not source_path:
            return
        try:
            workflow = self.workflow_service.import_workflow(source_path)
        except (ValueError, json.JSONDecodeError) as exc:
            QMessageBox.warning(self, "Workflow", str(exc))
            return
        self._load_workflows()
        self.log_view.append(f"[workflows] Imported workflow #{workflow.id}: {workflow.name}")
        self.statusBar().showMessage("Workflow imported", 4000)

    def _on_add_step(self) -> None:
        if self.selected_workflow_id is None:
            QMessageBox.information(self, "Workflow Step", "Select a workflow first.")
            return
        dialog = StepEditorDialog(
            self,
            title="Add Workflow Step",
            default_step_key=self._next_step_key_suggestion("step"),
        )
        if dialog.exec() != QDialog.Accepted:
            return
        payload = dialog.payload()
        try:
            step = self.workflow_service.add_step_to_active_version(self.selected_workflow_id, payload)
        except ValueError as exc:
            QMessageBox.warning(self, "Workflow Step", str(exc))
            return
        self._refresh_selected_workflow_steps()
        self._select_step_row_by_id(step.id)
        self.log_view.append(
            f"[steps] Added step to workflow #{self.selected_workflow_id}: pos={step.position}, key={step.step_key}, type={step.step_type}"
        )
        self.statusBar().showMessage("Workflow step added", 4000)
        logger.info("Added workflow step %s to workflow %s", step.step_key, self.selected_workflow_id)

    def _on_update_step(self) -> None:
        if self.selected_workflow_id is None:
            QMessageBox.information(self, "Workflow Step", "Select a workflow first.")
            return
        if self.selected_step_id is None:
            QMessageBox.information(self, "Workflow Step", "Select a step to update.")
            return
        current_step = self.workflow_service.get_workflow_step(self.selected_step_id)
        if current_step is None:
            QMessageBox.warning(self, "Workflow Step", "Selected step was not found.")
            return
        dialog = StepEditorDialog(
            self,
            title="Edit Workflow Step",
            step=current_step,
        )
        if dialog.exec() != QDialog.Accepted:
            return
        payload = dialog.payload()
        try:
            step = self.workflow_service.update_step(self.selected_workflow_id, self.selected_step_id, payload)
        except ValueError as exc:
            QMessageBox.warning(self, "Workflow Step", str(exc))
            return
        self._refresh_selected_workflow_steps()
        self._select_step_row_by_id(step.id)
        self.log_view.append(
            f"[steps] Updated step #{step.id} in workflow #{self.selected_workflow_id}: key={step.step_key}, type={step.step_type}"
        )
        self.statusBar().showMessage("Workflow step updated", 4000)
        logger.info("Updated workflow step %s in workflow %s", step.step_key, self.selected_workflow_id)

    def _on_delete_step(self) -> None:
        if self.selected_workflow_id is None:
            QMessageBox.information(self, "Workflow Step", "Select a workflow first.")
            return
        if self.selected_step_id is None:
            QMessageBox.information(self, "Workflow Step", "Select a step to delete.")
            return
        step = self.workflow_service.get_workflow_step(self.selected_step_id)
        if step is None:
            QMessageBox.warning(self, "Workflow Step", "Selected step was not found.")
            return
        answer = QMessageBox.question(self, "Delete Step", f"Delete step '{step.step_key}'?")
        if answer != QMessageBox.Yes:
            return
        try:
            self.workflow_service.delete_step(self.selected_workflow_id, self.selected_step_id)
        except ValueError as exc:
            QMessageBox.warning(self, "Workflow Step", str(exc))
            return
        deleted_step_key = step.step_key
        self._refresh_selected_workflow_steps()
        self._clear_step_form()
        self.log_view.append(
            f"[steps] Deleted step from workflow #{self.selected_workflow_id}: key={deleted_step_key}"
        )
        self.statusBar().showMessage("Workflow step deleted", 4000)
        logger.info("Deleted workflow step %s from workflow %s", deleted_step_key, self.selected_workflow_id)

    def _move_selected_step(self, direction: str) -> None:
        if self.selected_workflow_id is None:
            QMessageBox.information(self, "Workflow Step", "Select a workflow first.")
            return
        if self.selected_step_id is None:
            QMessageBox.information(self, "Workflow Step", "Select a step to move.")
            return
        try:
            step = self.workflow_service.move_step(self.selected_workflow_id, self.selected_step_id, direction)
        except ValueError as exc:
            QMessageBox.information(self, "Workflow Step", str(exc))
            return
        self._refresh_selected_workflow_steps()
        self._select_step_row_by_id(step.id)
        self.log_view.append(
            f"[steps] Moved step #{step.id} {direction} in workflow #{self.selected_workflow_id}: pos={step.position}, key={step.step_key}"
        )
        self.statusBar().showMessage(f"Workflow step moved {direction}", 4000)
        logger.info("Moved workflow step %s %s in workflow %s", step.step_key, direction, self.selected_workflow_id)

    def _on_run_selected_step(self) -> None:
        workflow = self._selected_workflow()
        if workflow is None:
            self._show_info("Run Selected Step", "Select a workflow first.")
            return
        if self.selected_step_id is None:
            self._show_info("Run Selected Step", "Select a step to run.")
            return

        device = self._selected_device()
        if device is None:
            self._show_info("Run Selected Step", "Select a device in the Devices tab first.")
            return

        step = self.workflow_service.get_workflow_step(self.selected_step_id)
        if step is None:
            self._show_warning("Run Selected Step", "Selected step was not found.")
            return

        try:
            result = self.execution_service.create_step_execution(
                workflow_id=workflow.id,
                workflow_step_id=step.id,
                device_id=device.id,
            )
        except ValueError as exc:
            self._show_warning("Run Selected Step", str(exc))
            return

        self.log_view.append(
            f"[executions] Created single-step execution #{result.execution.id} for workflow '{workflow.name}' step '{step.step_key}' on device '{device.serial}'."
        )
        self._prepare_execution_run(
            result.execution.id,
            label=f"Running step '{step.step_key}' on {device.serial}...",
        )
        self._run_background_task(
            label=f"Run selected step #{result.execution.id}",
            task_callable=lambda progress: self.execution_service.run_execution(
                result.execution.id,
                progress_callback=progress,
            ),
            on_success=lambda run_result: self._finalize_execution_run(
                run_result,
                origin_label=f"Single-step run '{step.step_key}'",
            ),
        )
        logger.info(
            "Created single-step execution %s for workflow %s step %s on device %s",
            result.execution.id,
            workflow.name,
            step.step_key,
            device.serial,
        )

    def _show_about(self) -> None:
        self._show_info(
            "About",
            f"{self.config.app_name}\n\nSingle-machine Android automation desktop UI.\n\nUse Help > Quick Start for onboarding and File > Settings for local preferences.",
        )

    def _on_refresh_devices(self) -> None:
        self.statusBar().showMessage("Refreshing devices...", 3000)
        self.log_view.append("[ui] Refresh devices requested.")
        logger.info("Refresh devices requested")

        result = self.device_service.refresh_devices()
        if result.error:
            self.device_summary.setText("Devices: refresh failed")
            self.log_view.append(f"[devices] Error: {result.error}")
            self.statusBar().showMessage("Device refresh failed", 5000)
            logger.warning("Device refresh failed: %s", result.error)
            return

        self._populate_device_table(result.devices)
        self._update_device_summary(result.devices)

        self.log_view.append(
            f"[devices] Refresh complete: {result.discovered_count} discovered, {result.online_count} online, {result.offline_count} offline."
        )
        if result.devices:
            self.log_view.append("[devices] Current inventory:")
            for device in result.devices:
                self.log_view.append(f"  - {device.serial} | name={device.name or '-'} | status={device.status}")
        else:
            self.log_view.append("[devices] No devices found.")

        self.statusBar().showMessage("Device refresh complete", 5000)

    def _on_clear_execution_filters(self) -> None:
        self.execution_status_filter.setCurrentIndex(0)
        self.execution_workflow_filter.setCurrentIndex(0)
        self.execution_device_filter.setCurrentIndex(0)
        self.execution_error_code_filter.setCurrentIndex(0)
        self.execution_error_category_filter.setCurrentIndex(0)
        self._set_execution_filter_preset("Custom", sync_controls=False, apply_filters=False)
        self._apply_execution_filters()
        self.statusBar().showMessage("Execution filters cleared", 3000)

    def _on_execution_selection_changed(self) -> None:
        execution_id = self._selected_execution_id_from_table()
        if execution_id is None:
            self._clear_execution_log_view()
            return
        self.selected_execution_id = execution_id
        execution = self._execution_cache_item(execution_id)
        step_runs = self.execution_service.list_execution_step_runs(execution_id)
        logs = self.execution_service.list_execution_logs(execution_id)
        artifacts = self.execution_service.list_execution_artifacts(execution_id)
        self.execution_step_run_cache = step_runs
        self.execution_log_cache = logs
        self.execution_artifact_cache = artifacts
        self._refresh_execution_detail_filter_options()
        self._render_execution_details(execution)
        self._apply_execution_detail_filters()

    def _on_open_selected_artifact(self) -> None:
        item = self.execution_artifact_list.currentItem()
        if item is None:
            self._show_info("Artifact", "Select an artifact first.")
            return
        file_path = str(item.data(Qt.UserRole) or "").strip()
        if not file_path:
            self._show_warning("Artifact", "Selected artifact has no file path.")
            return
        if not Path(file_path).exists():
            self._show_warning("Artifact", f"Artifact file was not found:\n{file_path}")
            return
        os.startfile(file_path)

    def _on_toggle_execution_auto_refresh(self) -> None:
        self.execution_auto_refresh_enabled = self.execution_auto_refresh_button.isChecked()
        self._update_execution_auto_refresh_button()
        self._sync_execution_auto_refresh_timer()
        self.statusBar().showMessage(
            f"Execution auto refresh {'enabled' if self.execution_auto_refresh_enabled else 'disabled'}",
            3000,
        )

    def _on_execution_auto_refresh_tick(self) -> None:
        if not self.execution_auto_refresh_enabled:
            self.execution_auto_refresh_timer.stop()
            return
        if self.tabs.currentWidget() is not self.executions_tab:
            self.execution_auto_refresh_timer.stop()
            return
        self.execution_cache = self.execution_service.list_executions()
        self._refresh_execution_filter_options()
        self._apply_execution_filters()
        self._refresh_runtime_banner_from_execution_cache()
        if self.selected_execution_id is not None:
            self._select_execution_row_by_id(self.selected_execution_id)
        self._sync_execution_auto_refresh_timer()

    def _run_execution_recovery_scan(self, *, notify: bool) -> None:
        try:
            stale_timeout_seconds = float(
                self.settings.value(
                    "executions/stale_timeout_seconds",
                    self.default_runtime_settings["stale_timeout_seconds"],
                )
                or self.default_runtime_settings["stale_timeout_seconds"]
            )
            recovered_ids = self.execution_service.recover_stale_executions(
                stale_after_seconds=max(15.0, stale_timeout_seconds)
            )
        except Exception as exc:
            if notify:
                self._show_warning("Recover Stale", str(exc))
            return
        self.session_recovery_stats["last_scan"] = datetime.now()
        self.session_recovery_stats["stale_seen"] = max(
            int(self.session_recovery_stats["stale_seen"]),
            sum(1 for item in self.execution_cache if item.status == "orphaned"),
        )
        if recovered_ids:
            self.session_recovery_stats["recovered"] += len(recovered_ids)
            self.execution_cache = self.execution_service.list_executions()
            self._refresh_execution_filter_options()
            self._apply_execution_filters()
            self._sync_execution_auto_refresh_timer()
            self.log_view.append(f"[executions] Recovered stale executions: {', '.join(str(item) for item in recovered_ids)}")
            self.session_recovery_stats["stale_seen"] = max(
                int(self.session_recovery_stats["stale_seen"]),
                sum(1 for item in self.execution_cache if item.status == "orphaned"),
            )
            self._update_execution_summary(self.execution_cache)
            if notify:
                self.statusBar().showMessage(f"Recovered {len(recovered_ids)} stale execution(s).", 5000)
        else:
            self._update_execution_summary(self.execution_cache)
            if notify:
                self.statusBar().showMessage("No stale executions found.", 3000)

    def _on_execution_recovery_tick(self) -> None:
        self._run_execution_recovery_scan(notify=False)

    def _on_tab_changed(self, _index: int) -> None:
        self._sync_execution_auto_refresh_timer()

    def _on_open_artifact_folder(self) -> None:
        item = self.execution_artifact_list.currentItem()
        if item is not None:
            file_path = str(item.data(Qt.UserRole) or "").strip()
            target_dir = Path(file_path).parent if file_path else None
        elif self.selected_execution_id is not None:
            artifacts = self.execution_service.list_execution_artifacts(self.selected_execution_id)
            target_dir = Path(artifacts[0].file_path).parent if artifacts else None
        else:
            target_dir = None
        if target_dir is None:
            self._show_info("Artifacts", "No artifact folder is available for the current selection.")
            return
        if not target_dir.exists():
            self._show_warning("Artifacts", f"Artifact folder was not found:\n{target_dir}")
            return
        os.startfile(str(target_dir))

    def _on_rerun_execution(self) -> None:
        execution_id = self._selected_execution_id_from_table()
        if execution_id is None:
            self._show_info("Execution", "Select an execution first.")
            return
        self._run_background_task(
            label=f"Re-run execution #{execution_id}",
            task_callable=lambda progress: self.execution_service.rerun_execution(
                execution_id,
                progress_callback=progress,
            ),
            on_success=lambda run_result: self._finalize_execution_run(
                run_result,
                origin_label=f"Re-run from source #{execution_id}",
            ),
        )

    def _on_resume_execution(self) -> None:
        execution_id = self._selected_execution_id_from_table()
        if execution_id is None:
            self._show_info("Execution", "Select an execution first.")
            return
        self._run_background_task(
            label=f"Resume execution #{execution_id}",
            task_callable=lambda progress: self.execution_service.resume_execution(
                execution_id,
                progress_callback=progress,
            ),
            on_success=lambda run_result: self._finalize_execution_run(
                run_result,
                origin_label=f"Resume from source #{execution_id}",
            ),
        )

    def _on_cancel_execution(self) -> None:
        execution_id = self._selected_execution_id_from_table()
        if execution_id is None:
            self._show_info("Execution", "Select an execution first.")
            return
        if not self._confirm_action("Cancel Execution", f"Cancel execution #{execution_id}?"):
            return
        try:
            execution = self.execution_service.cancel_execution(execution_id)
        except ValueError as exc:
            self._show_warning("Execution", str(exc))
            return
        self._load_executions()
        self._select_execution_row_by_id(execution.execution_id)
        self._set_runtime_banner(
            f"Execution #{execution.execution_id} is {execution.status}.",
            state=execution.status.replace("_", " ").title(),
            progress_value=max(execution.current_step_index, 0),
            progress_max=max(execution.step_count, 1),
        )
        self.log_view.append(f"[executions] Cancellation requested for execution #{execution.execution_id}.")
        self.session_recovery_stats["cancelled"] += 1
        self._update_execution_summary(self.execution_cache)
        self.statusBar().showMessage(f"Execution #{execution.execution_id} {execution.status}", 5000)

    def _on_retry_failed_execution(self) -> None:
        execution_id = self._selected_execution_id_from_table()
        if execution_id is None:
            self._show_info("Execution", "Select an execution first.")
            return
        self._run_background_task(
            label=f"Retry failed execution #{execution_id}",
            task_callable=lambda progress: self.execution_service.retry_failed_execution(
                execution_id,
                progress_callback=progress,
            ),
            on_success=lambda run_result: self._finalize_execution_run(
                run_result,
                origin_label=f"Retry from source #{execution_id}",
            ),
        )

    def _on_export_execution_report(self) -> None:
        execution_id = self._selected_execution_id_from_table()
        if execution_id is None:
            self._show_info("Execution Report", "Select an execution first.")
            return
        try:
            report_path = self.execution_service.export_execution_report(execution_id)
        except ValueError as exc:
            self._show_warning("Execution Report", str(exc))
            return
        self.log_view.append(f"[executions] Exported report for execution #{execution_id}: {report_path}")
        self.statusBar().showMessage(f"Execution report exported for #{execution_id}", 5000)
        os.startfile(str(report_path))

    def _on_export_failure_diagnostics(self) -> None:
        execution_id = self._selected_execution_id_from_table()
        if execution_id is None:
            self._show_info("Failure Diagnostics", "Select an execution first.")
            return
        try:
            diagnostics_path = self.execution_service.export_failure_diagnostics(execution_id)
        except ValueError as exc:
            self._show_warning("Failure Diagnostics", str(exc))
            return
        self.log_view.append(f"[executions] Exported failure diagnostics for execution #{execution_id}: {diagnostics_path}")
        self.statusBar().showMessage(f"Failure diagnostics exported for #{execution_id}", 5000)
        os.startfile(str(diagnostics_path))

    def _on_copy_error_summary(self) -> None:
        execution = self._execution_cache_item(self._selected_execution_id_from_table() or -1)
        if execution is None:
            self._show_info("Copy Error Summary", "Select an execution first.")
            return
        summary = (
            f"Execution #{execution.execution_id} | status={execution.status} | "
            f"code={execution.error_code or '-'} | category={execution.error_category or '-'} | "
            f"error={execution.error_message or '-'}"
        )
        QApplication.clipboard().setText(summary)
        self.statusBar().showMessage("Error summary copied to clipboard", 3000)

    def _on_copy_diagnostics_path(self) -> None:
        execution_id = self._selected_execution_id_from_table()
        if execution_id is None:
            self._show_info("Copy Diagnostics Path", "Select an execution first.")
            return
        diagnostics_path = self._failure_diagnostics_path_for_execution(execution_id)
        QApplication.clipboard().setText(str(diagnostics_path))
        self.statusBar().showMessage("Diagnostics path copied to clipboard", 3000)

    def _on_copy_full_diagnostics_json(self) -> None:
        execution_id = self._selected_execution_id_from_table()
        if execution_id is None:
            self._show_info("Copy Full Diagnostics JSON", "Select an execution first.")
            return
        diagnostics_path = self._failure_diagnostics_path_for_execution(execution_id)
        if not diagnostics_path.exists():
            diagnostics_path = self.execution_service.export_failure_diagnostics(execution_id)
        QApplication.clipboard().setText(diagnostics_path.read_text(encoding="utf-8"))
        self.statusBar().showMessage("Full diagnostics JSON copied to clipboard", 3000)

    def _on_open_latest_diagnostics_json(self) -> None:
        execution_id = self._selected_execution_id_from_table()
        if execution_id is None:
            self._show_info("Open Latest Diagnostics JSON", "Select an execution first.")
            return
        diagnostics_path = self._failure_diagnostics_path_for_execution(execution_id)
        if not diagnostics_path.exists():
            diagnostics_path = self.execution_service.export_failure_diagnostics(execution_id)
        os.startfile(str(diagnostics_path))

    def _run_compare_flow(self, *, target_execution_id: int | None = None) -> None:
        execution = self._execution_cache_item(self._selected_execution_id_from_table() or -1)
        if execution is None:
            self._show_info("Compare Failed Runs", "Select an execution first.")
            return
        history = self._failed_execution_history(execution)
        if not history:
            self._show_info("Compare Failed Runs", "No previous failed run was found for this workflow.")
            return
        self._focus_execution_detail_error(code=bool(execution.error_code), category=bool(execution.error_category))
        self._focus_first_failed_step_and_log()
        compare_index = 0
        preferred_target = target_execution_id if target_execution_id is not None else self.pinned_compare_target_id
        if preferred_target is not None:
            for idx, item in enumerate(history):
                if item.execution_id == preferred_target:
                    compare_index = idx
                    break
        while 0 <= compare_index < len(history):
            previous = history[compare_index]
            dialog = ExecutionCompareDialog(
                current_title=f"Current #{execution.execution_id}",
                current_body=self._build_execution_compare_html(execution, previous),
                previous_title=f"Previous failed #{previous.execution_id}",
                previous_body=self._build_execution_compare_html(previous, execution),
                compare_summary=self._build_failed_run_diff_summary(execution, previous),
                current_summary=self._build_execution_compare_column(execution),
                previous_summary=self._build_execution_compare_column(previous),
                current_artifact_path=self._artifact_path_for_execution(execution.execution_id),
                previous_artifact_path=self._artifact_path_for_execution(previous.execution_id),
                current_execution_id=execution.execution_id,
                previous_execution_id=previous.execution_id,
                pinned_previous=self.pinned_compare_target_id == previous.execution_id,
                parent=self,
            )
            dialog.exec()
            if getattr(dialog, "_export_compare_report_requested", False):
                report_path = self._export_compare_report(execution, previous)
                self.log_view.append(f"[executions] Exported compare report: {report_path}")
                self.statusBar().showMessage(f"Compare report exported for #{execution.execution_id}", 4000)
                os.startfile(str(report_path))
                continue
            if getattr(dialog, "_open_current_diagnostics_requested", False):
                diagnostics_path = self._failure_diagnostics_path_for_execution(execution.execution_id)
                if not diagnostics_path.exists():
                    diagnostics_path = self.execution_service.export_failure_diagnostics(execution.execution_id)
                os.startfile(str(diagnostics_path))
                continue
            if getattr(dialog, "_pin_previous_requested", False):
                self.pinned_compare_target_id = previous.execution_id
                self.statusBar().showMessage(f"Pinned compare target to execution #{previous.execution_id}", 4000)
                continue
            if getattr(dialog, "_unpin_previous_requested", False):
                self.pinned_compare_target_id = None
                self.statusBar().showMessage("Compare target unpinned", 3000)
                continue
            if getattr(dialog, "_open_previous_diagnostics_requested", False):
                diagnostics_path = self._failure_diagnostics_path_for_execution(previous.execution_id)
                if not diagnostics_path.exists():
                    diagnostics_path = self.execution_service.export_failure_diagnostics(previous.execution_id)
                os.startfile(str(diagnostics_path))
                continue
            if getattr(dialog, "_open_current_artifact_requested", False):
                current_artifact = self._artifact_path_for_execution(execution.execution_id)
                if current_artifact:
                    os.startfile(str(current_artifact))
                continue
            if getattr(dialog, "_open_previous_artifact_requested", False):
                previous_artifact = self._artifact_path_for_execution(previous.execution_id)
                if previous_artifact:
                    os.startfile(str(previous_artifact))
                continue
            if getattr(dialog, "_jump_requested", False):
                self.tabs.setCurrentWidget(self.executions_tab)
                self._select_execution_row_by_id(previous.execution_id)
                return
            if getattr(dialog, "_navigate_direction", None) == "older":
                compare_index = min(compare_index + 1, len(history) - 1)
                continue
            if getattr(dialog, "_navigate_direction", None) == "newer":
                compare_index = max(compare_index - 1, 0)
                continue
            break

    def _on_compare_previous_failed_run(self) -> None:
        self._run_compare_flow()

    def _on_open_latest_artifact(self) -> None:
        artifact_path = self._latest_artifact_path_for_selected_execution()
        if artifact_path is None:
            self._show_info("Latest Artifact", "No artifacts are available for the selected execution.")
            return
        if not artifact_path.exists():
            self._show_warning("Latest Artifact", f"Artifact file was not found:\n{artifact_path}")
            return
        os.startfile(str(artifact_path))

    def _on_open_execution_folder(self) -> None:
        execution_id = self._selected_execution_id_from_table()
        if execution_id is None:
            self._show_info("Open Execution Folder", "Select an execution first.")
            return
        target_dir = self._execution_folder_path(execution_id)
        target_dir.mkdir(parents=True, exist_ok=True)
        os.startfile(str(target_dir))

    def _on_open_latest_compare_report(self) -> None:
        execution_id = self._selected_execution_id_from_table()
        if execution_id is None:
            self._show_info("Open Latest Compare Report", "Select an execution first.")
            return
        report_path = self._latest_compare_report_path(execution_id)
        if report_path is None:
            self._show_info("Open Latest Compare Report", "No compare report exists for the selected execution yet.")
            return
        os.startfile(str(report_path))

    def _on_clear_compare_pin(self) -> None:
        self.pinned_compare_target_id = None
        execution = self._execution_cache_item(self._selected_execution_id_from_table() or -1)
        if execution is not None:
            self._render_execution_details(execution)
        self.statusBar().showMessage("Compare target cleared", 3000)

    def _show_compare_target_context_menu(self, position) -> None:
        menu = QMenu(self)
        clear_pin_action = menu.addAction("Clear Compare Pin")
        open_latest_report_action = menu.addAction("Open Latest Compare Report")
        delete_reports_action = menu.addAction("Delete Compare Reports")
        execution_id = self._selected_execution_id_from_table()
        has_selection = execution_id is not None
        clear_pin_action.setEnabled(self.pinned_compare_target_id is not None)
        open_latest_report_action.setEnabled(has_selection and self._latest_compare_report_path(execution_id) is not None)
        delete_reports_action.setEnabled(has_selection)
        chosen = menu.exec(self.execution_compare_target_summary.mapToGlobal(position))
        if chosen is clear_pin_action:
            self._on_clear_compare_pin()
        elif chosen is open_latest_report_action:
            self._on_open_latest_compare_report()
        elif chosen is delete_reports_action:
            self._on_delete_compare_reports()

    def _on_delete_compare_reports(self) -> None:
        execution_id = self._selected_execution_id_from_table()
        if execution_id is None:
            self._show_info("Delete Compare Reports", "Select an execution first.")
            return
        if not self._confirm_action("Delete Compare Reports", f"Delete compare reports for execution #{execution_id}?"):
            return
        removed = self._delete_compare_reports(execution_id)
        execution = self._execution_cache_item(execution_id)
        if execution is not None:
            self._render_execution_details(execution)
        self.statusBar().showMessage(f"Deleted {removed} compare report(s)", 4000)

    def _on_compare_history_item_double_clicked(self, item: QListWidgetItem) -> None:
        execution_id = item.data(Qt.UserRole)
        if execution_id is None:
            return
        try:
            target_execution_id = int(execution_id)
        except ValueError:
            return
        self._run_compare_flow(target_execution_id=target_execution_id)

    def _on_compare_selected_history_entry(self) -> None:
        item = self._selected_compare_history_item()
        if item is None:
            self._show_info("Compare Selected Run", "Select a compare history run first.")
            return
        self._on_compare_history_item_double_clicked(item)

    def _on_open_selected_compare_history_diagnostics(self) -> None:
        selected_execution_id = self._selected_compare_history_execution_id()
        if selected_execution_id is None:
            self._show_info("Open Diagnostics", "Select a compare history run first.")
            return
        diagnostics_path = self._failure_diagnostics_path_for_execution(selected_execution_id)
        if not diagnostics_path.exists():
            diagnostics_path = self.execution_service.export_failure_diagnostics(selected_execution_id)
        try:
            os.startfile(str(diagnostics_path))
        except OSError as exc:
            self._show_error("Open Diagnostics", str(exc))

    def _on_open_selected_compare_history_artifact(self) -> None:
        selected_execution_id = self._selected_compare_history_execution_id()
        if selected_execution_id is None:
            self._show_info("Open Artifact", "Select a compare history run first.")
            return
        artifact_path = self._artifact_path_for_execution(selected_execution_id)
        if not artifact_path:
            self._show_info("Open Artifact", "No artifact is available for the selected compare history run.")
            return
        try:
            os.startfile(artifact_path)
        except OSError as exc:
            self._show_error("Open Artifact", str(exc))

    def _on_copy_selected_compare_history_diagnostics_path(self) -> None:
        selected_execution_id = self._selected_compare_history_execution_id()
        if selected_execution_id is None:
            self._show_info("Copy Diagnostics Path", "Select a compare history run first.")
            return
        diagnostics_path = self._failure_diagnostics_path_for_execution(selected_execution_id)
        if not diagnostics_path.exists():
            diagnostics_path = self.execution_service.export_failure_diagnostics(selected_execution_id)
        QApplication.clipboard().setText(str(diagnostics_path))
        self.statusBar().showMessage("Selected compare history diagnostics path copied", 3000)

    def _on_open_selected_compare_history_folder(self) -> None:
        selected_execution_id = self._selected_compare_history_execution_id()
        if selected_execution_id is None:
            self._show_info("Open Execution Folder", "Select a compare history run first.")
            return
        target_dir = self._execution_folder_path(selected_execution_id)
        target_dir.mkdir(parents=True, exist_ok=True)
        os.startfile(str(target_dir))

    def _on_select_compare_history_in_run_history(self) -> None:
        selected_execution_id = self._selected_compare_history_execution_id()
        if selected_execution_id is None:
            self._show_info("Select In Run History", "Select a compare history run first.")
            return
        self._select_execution_row_by_id(selected_execution_id)
        self.tabs.setCurrentWidget(self.executions_tab)
        self.statusBar().showMessage(f"Selected execution #{selected_execution_id} in run history", 3000)

    def _on_pin_selected_compare_history_target(self) -> None:
        selected_execution_id = self._selected_compare_history_execution_id()
        if selected_execution_id is None:
            self._show_info("Pin Compare Target", "Select a compare history run first.")
            return
        self.pinned_compare_target_id = selected_execution_id
        current_execution = self._execution_cache_item(self.selected_execution_id) if self.selected_execution_id else None
        if current_execution is not None:
            self._render_execution_details(current_execution)
        self.statusBar().showMessage(f"Compare target pinned to execution #{selected_execution_id}", 4000)

    def _show_compare_history_context_menu(self, position) -> None:
        item = self.execution_compare_history_list.itemAt(position)
        if item is not None:
            self.execution_compare_history_list.setCurrentItem(item)
        selected_execution_id = self._selected_compare_history_execution_id()
        menu = QMenu(self)
        compare_action = menu.addAction("Compare With Selected Run")
        pin_action = menu.addAction("Pin As Compare Target")
        open_diagnostics_action = menu.addAction("Open Diagnostics")
        open_artifact_action = menu.addAction("Open Latest Artifact")
        open_folder_action = menu.addAction("Open Execution Folder")
        select_in_history_action = menu.addAction("Select In Run History")
        copy_diagnostics_path_action = menu.addAction("Copy Diagnostics Path")
        copy_selected_action = menu.addAction("Copy Selected Entry")
        copy_action = menu.addAction("Copy Compare History")
        menu.addSeparator()
        compare_action.setEnabled(selected_execution_id is not None)
        pin_action.setEnabled(selected_execution_id is not None)
        open_diagnostics_action.setEnabled(selected_execution_id is not None)
        open_artifact_action.setEnabled(
            selected_execution_id is not None and self._artifact_path_for_execution(selected_execution_id) is not None
        )
        open_folder_action.setEnabled(selected_execution_id is not None)
        select_in_history_action.setEnabled(selected_execution_id is not None)
        copy_diagnostics_path_action.setEnabled(selected_execution_id is not None)
        copy_selected_action.setEnabled(selected_execution_id is not None)
        copy_action.setEnabled(self.execution_compare_history_list.count() > 0)
        chosen = menu.exec(self.execution_compare_history_list.viewport().mapToGlobal(position))
        if chosen is compare_action and item is not None:
            self._on_compare_history_item_double_clicked(item)
        elif chosen is pin_action and selected_execution_id is not None:
            self._on_pin_selected_compare_history_target()
        elif chosen is open_diagnostics_action and selected_execution_id is not None:
            self._on_open_selected_compare_history_diagnostics()
        elif chosen is open_artifact_action and selected_execution_id is not None:
            self._on_open_selected_compare_history_artifact()
        elif chosen is open_folder_action and selected_execution_id is not None:
            self._on_open_selected_compare_history_folder()
        elif chosen is select_in_history_action and selected_execution_id is not None:
            self._on_select_compare_history_in_run_history()
        elif chosen is copy_diagnostics_path_action and selected_execution_id is not None:
            self._on_copy_selected_compare_history_diagnostics_path()
        elif chosen is copy_selected_action:
            self._on_copy_selected_compare_history_entry()
        elif chosen is copy_action:
            self._on_copy_compare_history()

    def _on_copy_compare_history(self) -> None:
        selected_execution = self._execution_cache_item(self.selected_execution_id) if self.selected_execution_id else None
        lines: list[str] = []
        for index in range(self.execution_compare_history_list.count()):
            item = self.execution_compare_history_list.item(index)
            if item is None:
                continue
            execution_id = item.data(Qt.UserRole)
            if execution_id is None:
                continue
            lines.append(item.text())
        if not lines:
            self._show_info("Copy Compare History", "No compare history is available.")
            return
        header = "Compare history"
        if selected_execution is not None:
            header = (
                f"Compare history for execution #{selected_execution.execution_id} "
                f"({selected_execution.workflow_name or 'Unknown workflow'})"
            )
        QApplication.clipboard().setText(header + "\n" + "\n".join(lines))
        self.statusBar().showMessage("Compare history copied to clipboard", 3000)

    def _on_copy_selected_compare_history_entry(self) -> None:
        item = self._selected_compare_history_item()
        if item is None:
            self._show_info("Copy Selected Entry", "Select a compare history run first.")
            return
        QApplication.clipboard().setText(item.text())
        self.statusBar().showMessage("Selected compare history entry copied", 3000)

    def _on_refresh_executions(self) -> None:
        self._load_executions()
        if self.selected_execution_id is not None:
            self._select_execution_row_by_id(self.selected_execution_id)
        self.statusBar().showMessage("Execution dashboard refreshed", 4000)
        self.log_view.append("[executions] Execution dashboard refreshed.")

    def _on_run_workflow(self) -> None:
        workflow = self._selected_workflow()
        if workflow is None:
            self._show_info("Run Workflow", "Select a workflow first.")
            return

        device = self._selected_device()
        if device is None:
            self._show_info("Run Workflow", "Select a device in the Devices tab first.")
            return

        try:
            result = self.execution_service.create_execution(workflow_id=workflow.id, device_id=device.id)
        except ValueError as exc:
            self._show_warning("Run Workflow", str(exc))
            return

        self.log_view.append(
            f"[executions] Created execution #{result.execution.id} for workflow '{workflow.name}' on device '{device.serial}' with {result.step_count} step(s)."
        )
        self._prepare_execution_run(
            result.execution.id,
            label=f"Running workflow '{workflow.name}' on {device.serial}...",
        )
        self._run_background_task(
            label=f"Run workflow #{result.execution.id}",
            task_callable=lambda progress: self.execution_service.run_execution(
                result.execution.id,
                progress_callback=progress,
            ),
            on_success=lambda run_result: self._finalize_execution_run(
                run_result,
                origin_label=f"Workflow '{workflow.name}'",
            ),
        )
        logger.info(
            "Created execution %s for workflow %s on device %s",
            result.execution.id,
            workflow.name,
            device.serial,
        )
































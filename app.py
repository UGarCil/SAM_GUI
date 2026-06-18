# -*- coding: utf-8 -*-
"""Interactive SAM 2 cropping tool.

``App`` wraps the generated ``Ui_MainWindow`` (kept untouched in ui/main.py)
and layers the behaviour on top so the GUI can be regenerated freely.

Workflow:
  * File -> Open      : pick a folder; every image in it (non-recursive) loads.
  * <-  /  ->         : previous / next image.
  * Add  /  Remove    : choose whether clicks add positive or negative SAM
                        anchors. Each click re-runs SAM and updates the overlay.
  * Crop              : save <folder>/croppings/<name>.png at the original
                        resolution, keeping only the selected pixels (the rest
                        becomes transparent).
"""

from __future__ import annotations

import os
import sys

import numpy as np
from PySide6.QtCore import QEvent, QPoint, Qt, QThread, Signal
from PySide6.QtGui import (
    QColor,
    QImage,
    QKeySequence,
    QPainter,
    QPen,
    QPixmap,
    QShortcut,
)
from PySide6.QtWidgets import QApplication, QFileDialog, QMainWindow, QMessageBox

from sam_engine import LABEL_ADD, LABEL_REMOVE, SamEngine
from ui.main import Ui_MainWindow

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".gif", ".tif", ".tiff", ".webp"}

# Overlay appearance.
MASK_COLOR = (30, 144, 255, 110)   # RGBA, dodger blue, semi-transparent
DOT_RADIUS = 6


def _imread_unicode(path: str):
    """cv2.imread that tolerates non-ASCII Windows paths."""
    import cv2

    data = np.fromfile(path, dtype=np.uint8)
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def _imwrite_unicode(path: str, image) -> bool:
    """cv2.imwrite that tolerates non-ASCII Windows paths."""
    import cv2

    ext = os.path.splitext(path)[1] or ".png"
    ok, buf = cv2.imencode(ext, image)
    if not ok:
        return False
    buf.tofile(path)
    return True


class App(QMainWindow):
    # Signals into the SAM worker thread.
    request_set_image = Signal(str)
    request_predict = Signal(object, object, str, int)

    def __init__(self) -> None:
        super().__init__()
        self.ui = Ui_MainWindow()
        self.ui.setupUi(self)

        # --- state -------------------------------------------------------
        self.folder: str | None = None
        self.images: list[str] = []
        self.index: int = -1
        self.points: list[list[float]] = []   # [x, y] in original-image coords
        self.labels: list[int] = []           # LABEL_ADD / LABEL_REMOVE
        self.mode: int = LABEL_ADD
        self.mask: np.ndarray | None = None    # bool HxW at original resolution
        self.base_pixmap: QPixmap | None = None
        self._req_id: int = 0                  # guards against stale results
        self._render_geom = None               # (scale, offx, offy, sw, sh)
        self._overlay_buf = None               # keeps QImage backing data alive

        self._init_cuda_main_thread()
        self._init_worker()
        self._wire_ui()
        self._update_controls()
        self.statusBar().showMessage("Open a folder to begin (File → Open).")

    # ------------------------------------------------------------------ #
    # Setup
    # ------------------------------------------------------------------ #
    @staticmethod
    def _init_cuda_main_thread() -> None:
        """Initialise the CUDA context on the GUI (main) thread.

        SAM inference runs on a worker thread, but creating the CUDA context
        *from* that worker thread corrupts the heap and hard-crashes the app
        (Windows 0xC0000374). Initialising it here, on the main thread, first
        makes the process-wide context safe to use from the worker afterwards.
        """
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.init()
        except Exception:
            pass  # CPU-only fallback; the worker will run on CPU.

    def _init_worker(self) -> None:
        self.thread = QThread(self)
        self.engine = SamEngine()
        self.engine.moveToThread(self.thread)
        self.request_set_image.connect(self.engine.set_image)
        self.request_predict.connect(self.engine.predict)
        self.engine.mask_ready.connect(self._on_mask_ready)
        self.engine.busy.connect(self._on_busy)
        self.engine.error.connect(self._on_error)
        self.thread.start()

    def _wire_ui(self) -> None:
        ui = self.ui
        ui.actionOpen.triggered.connect(self.open_folder)
        ui.pushButton_3.clicked.connect(self.prev_image)   # <-
        ui.pushButton_4.clicked.connect(self.next_image)   # ->
        ui.pushButton_5.clicked.connect(self.crop)         # Crop
        ui.pushButton.clicked.connect(lambda: self.set_mode(LABEL_ADD))      # Add
        ui.pushButton_2.clicked.connect(lambda: self.set_mode(LABEL_REMOVE)) # Remove

        ui.pushButton.setCheckable(True)
        ui.pushButton_2.setCheckable(True)
        ui.pushButton.setChecked(True)

        # Canvas: receive clicks and center the pixmap.
        ui.label.setAlignment(Qt.AlignCenter)
        ui.label.installEventFilter(self)

        # Keyboard navigation.
        QShortcut(QKeySequence(Qt.Key_Left), self, activated=self.prev_image)
        QShortcut(QKeySequence(Qt.Key_Right), self, activated=self.next_image)

    # ------------------------------------------------------------------ #
    # Folder / navigation
    # ------------------------------------------------------------------ #
    def open_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Open image folder")
        if not folder:
            return
        images = sorted(
            os.path.join(folder, f)
            for f in os.listdir(folder)
            if os.path.splitext(f)[1].lower() in IMAGE_EXTS
            and os.path.isfile(os.path.join(folder, f))
        )
        if not images:
            QMessageBox.information(self, "Open folder", "No images found in that folder.")
            return
        self.folder = folder
        self.images = images
        self.index = 0
        self._load_current()

    def prev_image(self) -> None:
        if self.images and self.index > 0:
            self.index -= 1
            self._load_current()

    def next_image(self) -> None:
        if self.images and self.index < len(self.images) - 1:
            self.index += 1
            self._load_current()

    def _load_current(self) -> None:
        path = self.images[self.index]
        self.base_pixmap = QPixmap(path)
        self.points.clear()
        self.labels.clear()
        self.mask = None
        self._req_id += 1
        self._render()
        self._update_controls()
        if not self.base_pixmap.isNull():
            # Warm the SAM embedding for snappy clicks.
            self.request_set_image.emit(path)

    # ------------------------------------------------------------------ #
    # Modes
    # ------------------------------------------------------------------ #
    def set_mode(self, mode: int) -> None:
        self.mode = mode
        self.ui.pushButton.setChecked(mode == LABEL_ADD)
        self.ui.pushButton_2.setChecked(mode == LABEL_REMOVE)

    # ------------------------------------------------------------------ #
    # Canvas interaction
    # ------------------------------------------------------------------ #
    def eventFilter(self, obj, event):  # noqa: N802 (Qt naming)
        if obj is self.ui.label and event.type() == QEvent.Type.MouseButtonPress:
            if event.button() == Qt.LeftButton:
                self._on_canvas_click(event.position().toPoint())
                return True
            if event.button() == Qt.RightButton:
                self._remove_anchor_at(event.position().toPoint())
                return True
        return super().eventFilter(obj, event)

    def _on_canvas_click(self, pos: QPoint) -> None:
        if self.base_pixmap is None or self._render_geom is None:
            return
        scale, offx, offy, _sw, _sh = self._render_geom
        x = (pos.x() - offx) / scale
        y = (pos.y() - offy) / scale
        ow, oh = self.base_pixmap.width(), self.base_pixmap.height()
        if not (0 <= x < ow and 0 <= y < oh):
            return  # click landed on the grey margin, ignore
        self.points.append([float(x), float(y)])
        self.labels.append(self.mode)
        self._run_predict()

    def _remove_anchor_at(self, pos: QPoint) -> None:
        """Right-click: delete the nearest anchor (any type) under the cursor."""
        if self.base_pixmap is None or self._render_geom is None or not self.points:
            return
        scale, offx, offy, _sw, _sh = self._render_geom
        # Find the closest anchor in display coordinates, so the hit radius is
        # consistent regardless of how the image is scaled to fit the canvas.
        best_i, best_d2 = -1, None
        for i, (x, y) in enumerate(self.points):
            dx = (offx + x * scale) - pos.x()
            dy = (offy + y * scale) - pos.y()
            d2 = dx * dx + dy * dy
            if best_d2 is None or d2 < best_d2:
                best_i, best_d2 = i, d2
        hit = DOT_RADIUS + 5  # a little forgiving around the dot
        if best_i < 0 or best_d2 > hit * hit:
            return  # not close enough to any anchor
        self.points.pop(best_i)
        self.labels.pop(best_i)
        if self.points:
            self._run_predict()
        else:
            self._clear_anchors()  # nothing left: drop the mask, refresh

    def _run_predict(self) -> None:
        """Re-run SAM with the current anchors (newest request wins)."""
        self._req_id += 1
        self.request_predict.emit(
            list(self.points), list(self.labels), self.images[self.index], self._req_id
        )

    def _on_mask_ready(self, mask, req_id: int) -> None:
        if req_id != self._req_id:
            return  # a newer request superseded this one
        self.mask = mask
        self._render()
        self._update_controls()

    def _on_busy(self, busy: bool) -> None:
        if busy:
            self.statusBar().showMessage("SAM working…")
            QApplication.setOverrideCursor(Qt.BusyCursor)
        else:
            QApplication.restoreOverrideCursor()
            self._update_controls()

    def _on_error(self, message: str) -> None:
        QApplication.restoreOverrideCursor()
        QMessageBox.warning(self, "SAM error", message)

    # ------------------------------------------------------------------ #
    # Rendering
    # ------------------------------------------------------------------ #
    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self._render()

    def _render(self) -> None:
        label = self.ui.label
        if self.base_pixmap is None or self.base_pixmap.isNull():
            label.clear()
            self._render_geom = None
            return

        lw, lh = label.width(), label.height()
        ow, oh = self.base_pixmap.width(), self.base_pixmap.height()
        scale = min(lw / ow, lh / oh)
        sw, sh = max(1, int(ow * scale)), max(1, int(oh * scale))
        offx, offy = (lw - sw) // 2, (lh - sh) // 2
        self._render_geom = (scale, offx, offy, sw, sh)

        canvas = QPixmap(lw, lh)
        canvas.fill(Qt.transparent)
        painter = QPainter(canvas)
        painter.drawPixmap(
            offx, offy,
            self.base_pixmap.scaled(sw, sh, Qt.KeepAspectRatio, Qt.SmoothTransformation),
        )

        if self.mask is not None:
            overlay = self._mask_to_qimage(self.mask).scaled(
                sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation
            )
            painter.drawImage(offx, offy, overlay)

        for (x, y), lab in zip(self.points, self.labels):
            cx, cy = int(offx + x * scale), int(offy + y * scale)
            color = QColor(0, 200, 0) if lab == LABEL_ADD else QColor(220, 0, 0)
            painter.setBrush(color)
            painter.setPen(QPen(QColor("white"), 2))
            painter.drawEllipse(QPoint(cx, cy), DOT_RADIUS, DOT_RADIUS)

        painter.end()
        label.setPixmap(canvas)

    def _mask_to_qimage(self, mask: np.ndarray) -> QImage:
        h, w = mask.shape
        rgba = np.zeros((h, w, 4), dtype=np.uint8)
        rgba[mask] = MASK_COLOR
        self._overlay_buf = np.ascontiguousarray(rgba)  # keep data alive
        return QImage(self._overlay_buf.data, w, h, 4 * w, QImage.Format.Format_RGBA8888)

    # ------------------------------------------------------------------ #
    # Crop
    # ------------------------------------------------------------------ #
    def crop(self) -> None:
        if self.index < 0 or self.mask is None:
            QMessageBox.information(
                self, "Crop", "Add at least one anchor to select an object first."
            )
            return

        import cv2

        path = self.images[self.index]
        img = _imread_unicode(path)
        if img is None:
            QMessageBox.warning(self, "Crop", f"Could not read:\n{path}")
            return

        h, w = img.shape[:2]
        mask = self.mask
        if mask.shape != (h, w):
            mask = cv2.resize(
                mask.astype(np.uint8), (w, h), interpolation=cv2.INTER_NEAREST
            ).astype(bool)

        bgra = cv2.cvtColor(img, cv2.COLOR_BGR2BGRA)
        bgra[..., 3] = np.where(mask, 255, 0).astype(np.uint8)

        out_dir = os.path.join(self.folder, "croppings")
        os.makedirs(out_dir, exist_ok=True)
        stem = os.path.splitext(os.path.basename(path))[0]
        out_path = os.path.join(out_dir, f"{stem}.png")
        i = 1
        while os.path.exists(out_path):  # never clobber an existing crop
            out_path = os.path.join(out_dir, f"{stem}_{i}.png")
            i += 1

        if _imwrite_unicode(out_path, bgra):
            self._clear_anchors()  # reset the canvas for the next selection
            self.statusBar().showMessage(f"Saved {out_path}", 5000)
        else:
            QMessageBox.warning(self, "Crop", "Failed to write the cropped image.")

    def _clear_anchors(self) -> None:
        """Drop all anchors and the current mask, and refresh the canvas."""
        self.points.clear()
        self.labels.clear()
        self.mask = None
        self._req_id += 1  # discard any in-flight prediction
        self._render()
        self._update_controls()

    # ------------------------------------------------------------------ #
    # Misc
    # ------------------------------------------------------------------ #
    def _update_controls(self) -> None:
        has_imgs = bool(self.images)
        self.ui.pushButton_3.setEnabled(has_imgs and self.index > 0)
        self.ui.pushButton_4.setEnabled(has_imgs and self.index < len(self.images) - 1)
        self.ui.pushButton_5.setEnabled(self.mask is not None)
        if has_imgs:
            name = os.path.basename(self.images[self.index])
            self.setWindowTitle(
                f"SAM Cropper — {name}  ({self.index + 1}/{len(self.images)})"
            )
        else:
            self.setWindowTitle("SAM Cropper")

    def closeEvent(self, event):  # noqa: N802
        self.thread.quit()
        self.thread.wait(2000)
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    window = App()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

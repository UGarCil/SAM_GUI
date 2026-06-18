# -*- coding: utf-8 -*-
"""SAM 2 inference engine, designed to run inside a QThread.

The engine wraps Ultralytics' interactive ``SAMPredictor``.  ``set_image``
computes (and caches) the image embedding once per image so that subsequent
point prompts are fast.  All public methods are slots so the App can drive the
engine purely through queued signals/slots across the thread boundary.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PySide6.QtCore import QObject, Signal, Slot

# Labels expected by SAM: 1 = foreground (keep), 0 = background (discard).
LABEL_ADD = 1
LABEL_REMOVE = 0

# Keep the model weights inside the project (next to this file), independent of
# the current working directory. Ultralytics downloads to exactly the path it is
# given and reuses it on later runs once the file exists there.
WEIGHTS_DIR = Path(__file__).resolve().parent / "weights"


class SamEngine(QObject):
    """Runs Ultralytics SAM 2 off the GUI thread."""

    image_ready = Signal(str)          # set_image finished for path
    mask_ready = Signal(object, int)   # (mask: np.ndarray[bool] HxW | None, request_id)
    busy = Signal(bool)                # True while a task is running
    error = Signal(str)

    MODEL_NAME = "sam2.1_l.pt"

    def __init__(self) -> None:
        super().__init__()
        self._predictor = None
        self._current_path: str | None = None

    # ------------------------------------------------------------------ #
    def _ensure_predictor(self):
        """Lazily build the predictor (first call downloads the weights)."""
        if self._predictor is None:
            import torch
            import ultralytics.utils.events as ul_events
            # SAM 2 models need the SAM2-specific predictor (the base SAM 1
            # Predictor expects a different prompt-encoder attribute name).
            from ultralytics.models.sam import SAM2Predictor as SAMPredictor

            # Disable Ultralytics anonymous analytics. It spawns a daemon network
            # thread on every prediction; racing that thread against the CUDA
            # inference here corrupts the heap and hard-crashes the Qt app.
            # The flag must be set on the already-constructed singleton (a
            # settings update alone does not retroactively disable it).
            ul_events.events.enabled = False

            WEIGHTS_DIR.mkdir(parents=True, exist_ok=True)
            model_path = WEIGHTS_DIR / self.MODEL_NAME

            # Use the GPU when available (SAM 2 on CPU is far too slow for
            # interactive use); fall back to CPU otherwise.
            device = "cuda:0" if torch.cuda.is_available() else "cpu"

            overrides = dict(
                conf=0.25,
                task="segment",
                mode="predict",
                imgsz=1024,
                model=str(model_path),
                device=device,
                save=False,
                verbose=False,
            )
            self._predictor = SAMPredictor(overrides=overrides)
        return self._predictor

    # ------------------------------------------------------------------ #
    @Slot(str)
    def set_image(self, path: str) -> None:
        """Load an image and compute its embedding so prompts are fast."""
        try:
            self.busy.emit(True)
            predictor = self._ensure_predictor()
            predictor.set_image(path)
            self._current_path = path
            self.image_ready.emit(path)
        except Exception as exc:  # noqa: BLE001 - surface any failure to the UI
            self.error.emit(f"Failed to load image into SAM:\n{exc}")
        finally:
            self.busy.emit(False)

    @Slot(object, object, str, int)
    def predict(self, points, labels, path: str, request_id: int) -> None:
        """Run SAM with the accumulated point prompts for ``path``."""
        try:
            self.busy.emit(True)
            predictor = self._ensure_predictor()

            # Make sure the cached embedding matches the requested image.
            if self._current_path != path:
                predictor.set_image(path)
                self._current_path = path

            if not points:
                self.mask_ready.emit(None, request_id)
                return

            # Nest as a single object: shape (1, num_points, 2) / (1, num_points).
            # A flat (N, 2) list would be read as N separate one-point objects,
            # so only the first anchor would ever affect the result.
            results = predictor(points=[points], labels=[labels])
            self.mask_ready.emit(self._extract_mask(results), request_id)
        except Exception as exc:  # noqa: BLE001
            self.error.emit(f"SAM prediction failed:\n{exc}")
        finally:
            self.busy.emit(False)

    # ------------------------------------------------------------------ #
    @staticmethod
    def _extract_mask(results):
        """Pull the best mask out of an Ultralytics ``Results`` list."""
        if not results:
            return None
        res = results[0]
        if res.masks is None or res.masks.data is None or len(res.masks.data) == 0:
            return None
        # The predictor returns the highest-scoring mask first.
        return res.masks.data[0].cpu().numpy().astype(bool)

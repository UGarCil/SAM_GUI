# SAM Cropper

<p align="center">
  <img src="./media/demo.gif" alt="SAM Cropper demo" width="800">
</p>

An interactive desktop tool (PySide6) for cutting objects out of photos using
Ultralytics **SAM 2**. Click on an object, refine the selection with positive and
negative anchors, and export a transparent PNG cropped to exactly that object.

## Features

- **File → Open** — pick a folder; every image in it (non-recursive) is loaded.
- **`<-` / `->`** (or the arrow keys) — move to the previous / next image.
- **Add / Remove** — choose whether a left-click drops a *positive* (keep) or
  *negative* (discard) anchor. Each click re-runs SAM and updates the overlay.
- **Right-click** — delete the nearest anchor.
- **Crop** — save `<folder>/croppings/<name>.png` at the original resolution,
  keeping only the selected pixels (everything else becomes transparent). The
  canvas resets afterwards, ready for the next object.

The SAM weights are downloaded automatically on first use and stored in the
project's `weights/` folder.

---

## Installation

### 1. Prerequisites

- **Python 3.10–3.12**
- (Recommended) An **NVIDIA GPU** with up-to-date drivers. SAM 2 runs on the CPU
  too, but interactive use is far slower.

### 2. Create and activate a virtual environment

```bash
# Windows (PowerShell or cmd)
python -m venv .venv
.venv\Scripts\activate

# Linux / macOS
python3 -m venv .venv
source .venv/bin/activate
```

### 3. Install PyTorch (choose CPU or CUDA) — do this FIRST

This is the step that depends on **your** machine. PyPI ships only the **CPU**
build of PyTorch, so if you want GPU acceleration you must install the matching
CUDA build *before* installing the rest of the requirements.

**a) Find out what you need**

- No NVIDIA GPU (or you don't want GPU)? → use the **CPU** build.
- Have an NVIDIA GPU? Check your driver's maximum supported CUDA version:

  ```bash
  nvidia-smi
  ```

  Look at the top-right "CUDA Version" — that's the *highest* runtime your driver
  supports. Pick a PyTorch CUDA build at or below it.

**b) Pick the build**

Use the official selector for the exact command for your OS/GPU:
<https://pytorch.org/get-started/locally/>

PyTorch publishes builds under tags like `cu126`, `cu128`, `cu130`. Rough guide:

| Your GPU / situation                         | Suggested build |
| -------------------------------------------- | --------------- |
| No GPU / CPU only                            | CPU (default)   |
| Older NVIDIA (GTX 10xx – RTX 30xx)           | `cu126`         |
| RTX 40xx                                     | `cu128`         |
| RTX 50xx (Blackwell, e.g. 5090)              | `cu128`/`cu130` |

> **Why this matters:** NVIDIA's newest GPUs need newer CUDA kernels. For
> example, the RTX 5090 (Blackwell, compute capability `sm_120`) requires a
> PyTorch build with CUDA **12.8+** — older builds will fail to run on it.

**c) Install it**

```bash
# CUDA example (replace cu130 with the tag you chose above)
pip install torch torchvision --index-url https://download.pytorch.org/whl/cu130

# …or CPU only
pip install torch torchvision
```

> **Order matters.** Install torch *before* `requirements.txt`. pip treats e.g.
> `2.12.0+cu130` as satisfying `torch>=2.12.0`, so it won't replace your CUDA
> build with the CPU one. If you run `requirements.txt` first, you'll get the CPU
> build and have to reinstall.

**d) Verify the GPU is seen** (CUDA installs only)

```bash
python -c "import torch; print(torch.cuda.is_available(), torch.cuda.get_device_name(0) if torch.cuda.is_available() else '')"
```

### 4. Install the remaining dependencies

```bash
pip install -r requirements.txt
```

---

## Running

```bash
# Windows: double-click run.bat, or
run.bat

# Any platform
python app.py
```

Then use **File → Open** to choose your image folder.

---

## Working with Nikon RAW (.NEF) files

The app opens standard image formats (`.png`, `.jpg`, `.tif`, …) but not RAW.
Convert a folder of `.NEF` files to `.png` first with the bundled helper:

```bash
python nef_to_png.py path/to/folder
```

Each `.png` is written next to its source `.NEF`. It decodes the raw data when
possible and otherwise extracts the camera's embedded full-resolution JPEG
(needed for Nikon Z8/Z9 **High-Efficiency** NEFs, which use a codec libraw can't
decode). Useful flags:

- `--preview` — skip raw decoding and always use the embedded full-res JPEG
  (much faster; ideal if all your files are HE/HE\*).
- `--overwrite` — regenerate `.png` files that already exist.

Then open that same folder in the app.

---

## Choosing the SAM model

The model is set by `MODEL_NAME` in [`sam_engine.py`](sam_engine.py)
(default: `sam2.1_l.pt`). Other options include `sam2.1_b.pt` (smaller/faster)
and `sam2.1_t.pt` (tiny). Ultralytics downloads the chosen weights into
`weights/` automatically on first use.
```

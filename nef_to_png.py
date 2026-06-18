# -*- coding: utf-8 -*-
"""Convert Nikon RAW (.NEF) photos in a folder into .png copies.

This is a standalone helper, deliberately decoupled from the SAM app: the app
only knows how to display standard image formats, so run this first to produce
.png versions, then point the app at the same folder.

Each .png is written next to its source .NEF (same folder, same base name).
Conversion is non-recursive — only the .NEF files directly inside the given
folder are processed, matching how the app loads a folder.

Two decode paths:
  * raw       : full raw demosaic via rawpy/libraw (best quality).
  * preview   : extract the full-resolution JPEG that Nikon embeds in every NEF.

By default each file is decoded with rawpy, falling back to the embedded JPEG
preview when libraw cannot read it. This matters for Nikon Z8/Z9 High-Efficiency
(HE / HE*) NEFs: they use a proprietary TicoRAW codec libraw cannot decode, but
they still embed a full-resolution JPEG that is perfect for SAM cropping.

Use --preview to skip raw decoding entirely (much faster, uniform, full-res).

Usage:
    python nef_to_png.py <folder>
    python nef_to_png.py <folder> --overwrite
    python nef_to_png.py <folder> --preview
"""

from __future__ import annotations

import argparse
import io
import struct
import sys
from pathlib import Path

import rawpy
from PIL import Image

NEF_EXT = ".nef"


# --------------------------------------------------------------------------- #
# Embedded-JPEG preview extraction (works regardless of NEF compression)
# --------------------------------------------------------------------------- #
def _iter_ifds(data: bytes):
    """Yield every IFD (as {tag: (type, count, value_bytes)}) in a TIFF/NEF.

    Walks the IFD chain and one level of SubIFDs (tag 330), which is where Nikon
    stores its JPEG previews. Little-endian only (NEF is always 'II').
    """
    if data[:2] != b"II":
        return

    def read_ifd(off):
        if off <= 0 or off + 2 > len(data):
            return None, 0
        n = struct.unpack("<H", data[off:off + 2])[0]
        end = off + 2 + n * 12
        if end + 4 > len(data):
            return None, 0
        ents = {}
        for i in range(n):
            e = off + 2 + i * 12
            tag, typ, cnt = struct.unpack("<HHI", data[e:e + 8])
            ents[tag] = (typ, cnt, data[e + 8:e + 12])
        nxt = struct.unpack("<I", data[end:end + 4])[0]
        return ents, nxt

    off = struct.unpack("<I", data[4:8])[0]
    seen = set()
    while off and off not in seen:
        seen.add(off)
        ents, nxt = read_ifd(off)
        if ents is None:
            break
        yield ents
        if 330 in ents:  # SubIFDs
            typ, cnt, v = ents[330]
            base = struct.unpack("<I", v)[0]
            if cnt == 1:
                offs = [base]
            else:
                raw = data[base:base + 4 * cnt]
                offs = list(struct.unpack("<%dI" % cnt, raw)) if len(raw) == 4 * cnt else []
            for so in offs:
                sub, _ = read_ifd(so)
                if sub is not None:
                    yield sub
        off = nxt


def extract_preview(src: Path) -> Image.Image:
    """Return the largest embedded JPEG preview from a NEF as a PIL image."""
    data = src.read_bytes()
    candidates = []  # (area, jpeg_bytes)

    # Structured: JPEGInterchangeFormat (513) + length (514).
    for ents in _iter_ifds(data):
        if 513 in ents and 514 in ents:
            off = struct.unpack("<I", ents[513][2])[0]
            length = struct.unpack("<I", ents[514][2])[0]
            seg = data[off:off + length]
            if seg[:2] == b"\xff\xd8":
                candidates.append(seg)

    # Fallback: scan raw bytes for JPEG start markers if nothing structured.
    if not candidates:
        i = 0
        while True:
            i = data.find(b"\xff\xd8\xff", i)
            if i < 0:
                break
            end = data.find(b"\xff\xd9", i)
            if end > i:
                candidates.append(data[i:end + 2])
            i += 2

    best = None
    best_area = -1
    for seg in candidates:
        try:
            im = Image.open(io.BytesIO(seg))
            im.load()
        except Exception:
            continue
        area = im.size[0] * im.size[1]
        if area > best_area:
            best, best_area = im, area

    if best is None:
        raise ValueError("no embedded JPEG preview found")
    return best.convert("RGB")


# --------------------------------------------------------------------------- #
# Conversion
# --------------------------------------------------------------------------- #
def convert_file(src: Path, overwrite: bool, preview_only: bool) -> str:
    """Convert one .NEF to .png. Returns a status word for the summary."""
    dst = src.with_suffix(".png")
    if dst.exists() and not overwrite:
        return "skipped"

    if not preview_only:
        try:
            with rawpy.imread(str(src)) as raw:
                rgb = raw.postprocess(use_camera_wb=True, output_bps=8)
            Image.fromarray(rgb).save(str(dst))
            return "raw"
        except Exception:
            pass  # libraw can't decode (e.g. HE/HE*) -> fall back to preview

    try:
        extract_preview(src).save(str(dst))
        return "preview"
    except Exception as exc:  # noqa: BLE001 - report and keep going
        print(f"  ! failed: {src.name}: {exc}")
        return "failed"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Convert .NEF files in a folder to .png.")
    parser.add_argument(
        "folder", nargs="?", default=".",
        help="Folder containing .NEF files (default: current directory).",
    )
    parser.add_argument(
        "--overwrite", action="store_true",
        help="Re-create .png files that already exist (default: skip them).",
    )
    parser.add_argument(
        "--preview", action="store_true",
        help="Skip raw decoding; always extract the embedded full-res JPEG (fast).",
    )
    args = parser.parse_args(argv)

    folder = Path(args.folder).expanduser().resolve()
    if not folder.is_dir():
        print(f"Not a folder: {folder}")
        return 1

    nef_files = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == NEF_EXT)
    if not nef_files:
        print(f"No .NEF files found in {folder}")
        return 0

    mode = "embedded JPEG preview" if args.preview else "raw decode (JPEG-preview fallback)"
    print(f"Found {len(nef_files)} .NEF file(s) in {folder}  [{mode}]")
    counts = {"raw": 0, "preview": 0, "skipped": 0, "failed": 0}
    for i, src in enumerate(nef_files, 1):
        print(f"[{i}/{len(nef_files)}] {src.name}")
        counts[convert_file(src, args.overwrite, args.preview)] += 1

    print(
        f"\nDone: {counts['raw']} raw, {counts['preview']} preview, "
        f"{counts['skipped']} skipped, {counts['failed']} failed."
    )
    return 0 if counts["failed"] == 0 else 2


if __name__ == "__main__":
    sys.exit(main())

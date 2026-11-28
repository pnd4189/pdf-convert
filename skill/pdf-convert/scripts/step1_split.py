#!/usr/bin/env python3
"""Legacy image normalizer and bounded PDF renderer.

Safe batch execution must supply a 1-based inclusive range. The old direct
all-PDF mode remains available only outside ``PDF_CONVERT_SAFE_BATCH`` so
existing offline tools keep working without becoming a supervisor bypass.
"""

import argparse
import os
import shutil
import sys
from pathlib import Path

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"}


def _fitz():
    try:
        import fitz
    except ImportError as error:
        raise RuntimeError("PyMuPDF is required; install the pinned project dependency before running") from error
    return fitz


def _convert_image(src: Path, out_dir: Path) -> None:
    destination = out_dir / "0001.png"
    if src.suffix.lower() == ".png":
        shutil.copyfile(src, destination)
        return
    try:
        from PIL import Image
        with Image.open(src) as image:
            if image.mode not in ("RGB", "RGBA", "L"):
                image = image.convert("RGB")
            image.save(destination, format="PNG")
        return
    except ImportError:
        pass
    fitz = _fitz()
    document = fitz.open(src)
    try:
        document.load_page(0).get_pixmap(matrix=fitz.Matrix(1, 1)).save(str(destination))
    finally:
        document.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Split a PDF range or normalize one image")
    parser.add_argument("source")
    parser.add_argument("output_dir", nargs="?", default=str(Path.cwd() / ".agents" / "temp" / "temp_pages"))
    parser.add_argument("--start-page", type=int)
    parser.add_argument("--end-page", type=int)
    parser.add_argument("--dpi", type=int, default=300)
    parser.add_argument("--pixel-budget", type=int, default=64_000_000)
    parser.add_argument("--encoded-budget", type=int, default=32 * 1024 * 1024)
    parser.add_argument("--disk-reserve-bytes", type=int, default=0)
    args = parser.parse_args()

    source = Path(args.source)
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if source.suffix.lower() in IMAGE_EXTS:
        _convert_image(source, out_dir)
        print(f"[step1_split] normalized image -> {out_dir / '0001.png'}", file=sys.stderr)
        return 0

    if bool(args.start_page) != bool(args.end_page):
        parser.error("--start-page and --end-page must be provided together")
    if args.start_page is None:
        if os.environ.get("PDF_CONVERT_SAFE_BATCH") == "1":
            parser.error("safe PDF mode requires --start-page and --end-page; whole-document rendering is forbidden")
        fitz = _fitz()
        document = fitz.open(source)
        try:
            args.start_page, args.end_page = 1, document.page_count
        finally:
            document.close()

    # Reuse the canonical renderer without changing sys.path for callers.
    import importlib.util
    renderer_path = Path(__file__).with_name("step1.5_render_pages.py")
    spec = importlib.util.spec_from_file_location("pdf_bounded_renderer", renderer_path)
    if not spec or not spec.loader:
        raise RuntimeError("cannot load bounded PDF renderer")
    renderer = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = renderer
    spec.loader.exec_module(renderer)
    renderer.render_page_range(
        source, out_dir, args.start_page, args.end_page, args.dpi,
        pixel_budget=args.pixel_budget,
        encoded_budget=args.encoded_budget,
        disk_reserve_bytes=args.disk_reserve_bytes,
    )
    print(f"[step1_split] rendered pages {args.start_page}-{args.end_page} -> {out_dir}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)

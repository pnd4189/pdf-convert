#!/usr/bin/env python3
"""Render a bounded, 1-based inclusive PDF page range to atomic PNG files.

The positional ``<cache_json> <output_png_dir> [source]`` interface is kept
for legacy non-PDF callers. Safe PDF callers must use the explicit range
arguments; this module never invokes Docling or a model.
"""

import argparse
import hashlib
import json
import math
import os
import shutil
import sys
from pathlib import Path

DEFAULT_PIXEL_BUDGET = 20_000_000
DEFAULT_SLICE_PIXEL_BUDGET = 40_000_000
DEFAULT_ENCODED_BUDGET = 32 * 1024 * 1024
LARGE_FILE_BYTES = 200_000_000
MAX_METADATA_PAGES = 1_024


class RenderError(RuntimeError):
    """A requested range cannot be rendered within the declared bounds."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def inspect_pdf(source: str | Path) -> dict:
    """Read PDF metadata only; no pixmaps or text extraction are performed."""
    import fitz

    source_path = Path(source).resolve()
    stat = source_path.stat()
    document = fitz.open(source_path)
    try:
        pages = []
        for index, page in enumerate(document):
            if index >= MAX_METADATA_PAGES:
                raise RenderError(
                    f"PDF metadata exceeds the {MAX_METADATA_PAGES}-page safety bound"
                )
            pages.append({
                "source_page": index + 1,
                "page_id": index,
                "width_points": float(page.rect.width),
                "height_points": float(page.rect.height),
            })
    finally:
        document.close()
    return {
        "source_path": str(source_path),
        "source_basename": source_path.name,
        "source_sha256": _sha256(source_path),
        "source_bytes": stat.st_size,
        "page_count": len(pages),
        "pages": pages,
    }


def _pixels(page: dict, dpi: int) -> int:
    return math.ceil(page["width_points"] * dpi / 72) * math.ceil(page["height_points"] * dpi / 72)


def _load_bounded_json(path: Path, limit: int, label: str) -> dict:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise RenderError(f"{label} is unsafe or exceeds its byte bound")
    try:
        with path.open("rb") as source:
            raw = source.read(limit + 1)
        if len(raw) > limit:
            raise RenderError(f"{label} exceeds its byte bound")
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RenderError(f"{label} is invalid: {error}") from error
    if not isinstance(value, dict):
        raise RenderError(f"{label} is not an object")
    return value


def choose_render_profile(metadata: dict, pixel_budget: int = DEFAULT_PIXEL_BUDGET,
                          slice_pixel_budget: int = DEFAULT_SLICE_PIXEL_BUDGET) -> dict:
    """Return the fixed profile, shrinking only when a page is unsafe.

    Large inputs begin at 200 DPI. Their only approved quality degradation is
    200 to 150 DPI; if a single page is still unsafe the caller must stop.
    """
    source_bytes = int(metadata["source_bytes"])
    largest_at_300 = max((_pixels(page, 300) for page in metadata["pages"]), default=0)
    if source_bytes > LARGE_FILE_BYTES or largest_at_300 > pixel_budget:
        dpi, slice_size, reason = 200, 1, "large_file_or_extreme_page"
    elif source_bytes > 50_000_000 or metadata["page_count"] > 200:
        dpi, slice_size, reason = 250, 2, "large_or_long_document"
    else:
        dpi, slice_size, reason = 300, 4, "normal_document"

    largest_pixels = max((_pixels(page, dpi) for page in metadata["pages"]), default=0)
    quality_warning = None
    if largest_pixels > pixel_budget and dpi == 200:
        dpi = 150
        largest_pixels = max((_pixels(page, dpi) for page in metadata["pages"]), default=0)
        quality_warning = "reduced_to_150_dpi_for_pixel_budget"
        reason = "large_page_200_to_150_dpi"
    if largest_pixels > pixel_budget:
        raise RenderError(
            f"one page needs {largest_pixels} pixels at {dpi} DPI; budget is {pixel_budget}"
        )
    slice_size = max(1, min(slice_size, slice_pixel_budget // max(largest_pixels, 1)))
    return {
        "dpi": dpi,
        "slice_size": slice_size,
        "largest_page_pixels": largest_pixels,
        "pixel_budget": pixel_budget,
        "slice_pixel_budget": slice_pixel_budget,
        "reason": reason,
        "quality_warning": quality_warning,
    }


def _check_disk(out_dir: Path, required_bytes: int, reserve_bytes: int) -> None:
    available = shutil.disk_usage(out_dir).free
    if available - required_bytes < reserve_bytes:
        raise RenderError(
            f"insufficient disk headroom: available={available}, required={required_bytes}, reserve={reserve_bytes}"
        )


# Safe DPI fallback ladder for dense scans whose PNG encoding exceeds the
# 32 MiB context budget even though pixel budgets pass. Every value is one the
# frozen policy already allows ({150, 200, 250, 300}); nothing above the
# requested DPI is ever used.
DPI_LADDER = (300, 250, 200, 150)


class _EncodedBudgetExceeded(RuntimeError):
    """A range failed only because encoded PNG bytes crossed the budget."""


def render_page_range(
    source: str | Path,
    output_dir: str | Path,
    start_page: int,
    end_page: int,
    dpi: int,
    pixel_budget: int = DEFAULT_PIXEL_BUDGET,
    slice_pixel_budget: int = DEFAULT_SLICE_PIXEL_BUDGET,
    encoded_budget: int = DEFAULT_ENCODED_BUDGET,
    disk_reserve_bytes: int = 0,
) -> list[dict]:
    """Render a range, stepping down the DPI ladder when encoding overflows.

    The single-page implementation raises as soon as encoded bytes cross
    ``encoded_budget``. Dense scanned pages can legitimately exceed that at
    high DPI while still honoring every pixel budget, so this wrapper retries
    the whole range at progressively lower policy-approved DPI values until
    one fits or the ladder is exhausted.
    """
    ladder = [value for value in DPI_LADDER if value <= dpi] or [dpi]
    last_error: Exception | None = None
    for effective_dpi in ladder:
        try:
            return _render_range_once(
                source, output_dir, start_page, end_page, effective_dpi,
                pixel_budget, slice_pixel_budget, encoded_budget, disk_reserve_bytes,
            )
        except _EncodedBudgetExceeded as error:
            last_error = error
            continue
    raise RenderError(f"DPI ladder exhausted for range {start_page}-{end_page}: {last_error}")


def _render_range_once(
    source: str | Path,
    output_dir: str | Path,
    start_page: int,
    end_page: int,
    dpi: int,
    pixel_budget: int = DEFAULT_PIXEL_BUDGET,
    slice_pixel_budget: int = DEFAULT_SLICE_PIXEL_BUDGET,
    encoded_budget: int = DEFAULT_ENCODED_BUDGET,
    disk_reserve_bytes: int = 0,
) -> list[dict]:
    """Render exactly the requested 1-based range, one pixmap at a time."""
    import fitz

    if start_page < 1 or end_page < start_page:
        raise RenderError("page range must be 1-based, inclusive, and non-empty")
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    document = fitz.open(source)
    rendered: list[dict] = []
    encoded_total = 0
    pixel_total = 0
    try:
        if end_page > document.page_count:
            raise RenderError(f"end page {end_page} exceeds PDF page count {document.page_count}")
        matrix = fitz.Matrix(dpi / 72, dpi / 72)
        for source_page in range(start_page, end_page + 1):
            final_path = out_dir / f"{source_page:04d}.png"
            partial_path = final_path.with_name(f".{final_path.stem}.part.png")
            partial_path.unlink(missing_ok=True)
            page = document.load_page(source_page - 1)
            pixel_count = _pixels(
                {"width_points": float(page.rect.width), "height_points": float(page.rect.height)}, dpi
            )
            if pixel_count > pixel_budget:
                raise RenderError(
                    f"page {source_page} needs {pixel_count} pixels; budget is {pixel_budget}"
                )
            if pixel_total + pixel_count > slice_pixel_budget:
                raise RenderError(
                    f"range pixels would exceed {slice_pixel_budget}: {pixel_total + pixel_count}"
                )
            # A decoded RGBA frame is a conservative pre-write disk reservation.
            _check_disk(out_dir, pixel_count * 4, disk_reserve_bytes)
            pixmap = page.get_pixmap(matrix=matrix, alpha=False)
            try:
                pixmap.save(str(partial_path))
            finally:
                del pixmap
            file_size = partial_path.stat().st_size
            if encoded_total + file_size > encoded_budget:
                partial_path.unlink(missing_ok=True)
                raise _EncodedBudgetExceeded(
                    f"rendered PNG bytes would exceed {encoded_budget} for range {start_page}-{end_page}"
                )
            _check_disk(out_dir, file_size, disk_reserve_bytes)
            os.replace(partial_path, final_path)
            encoded_total += file_size
            pixel_total += pixel_count
            rendered.append(
                {
                    "source_page": source_page,
                    "page_id": source_page - 1,
                    "png_name": final_path.name,
                    "png_path": str(final_path.resolve()),
                    "png_sha256": _sha256(final_path),
                    "png_bytes": file_size,
                    "pixels": pixel_count,
                    "dpi": dpi,
                }
            )
    except Exception:
        for item in rendered:
            Path(item["png_path"]).unlink(missing_ok=True)
        raise
    finally:
        document.close()
    return rendered


def _write_render_manifest(output_dir: Path, metadata: dict, rendered: list[dict], profile: dict) -> Path:
    path = output_dir / "render_manifest.json"
    temporary = output_dir / ".render_manifest.json.part"
    payload = {
        "version": 1,
        "source_sha256": metadata["source_sha256"],
        "source_basename": metadata["source_basename"],
        "page_count": metadata["page_count"],
        "profile": profile,
        "rendered_pages": rendered,
    }
    with temporary.open("w", encoding="utf-8") as destination:
        json.dump(payload, destination, ensure_ascii=False, indent=2)
        destination.flush()
        os.fsync(destination.fileno())
    os.replace(temporary, path)
    return path


def _legacy_main(args: argparse.Namespace) -> int:
    cache_data = _load_bounded_json(Path(args.cache_json), 64 * 1024 * 1024, "legacy cache")
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    fmt = cache_data.get("format", "").lower()
    if fmt in {"epub", "docx", "html"}:
        (output_dir / ".skip").touch()
        print("SKIPPED")
        return 0
    if not args.source:
        raise RenderError("original input path required for PDF/PPTX rendering")
    if fmt != "pdf":
        raise RenderError("legacy renderer only supports bounded PDF output")
    metadata = inspect_pdf(args.source)
    profile = choose_render_profile(metadata, args.pixel_budget)
    rendered = render_page_range(
        args.source, output_dir, 1, metadata["page_count"], profile["dpi"], args.pixel_budget,
        args.slice_pixel_budget * max(1, metadata["page_count"]),
        args.encoded_budget * max(1, metadata["page_count"]), args.disk_reserve_bytes,
    )
    _write_render_manifest(output_dir, metadata, rendered, profile)
    print(str(output_dir))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Render an atomic bounded PDF page range")
    parser.add_argument("cache_json", nargs="?")
    parser.add_argument("output_dir_positional", nargs="?")
    parser.add_argument("source_positional", nargs="?")
    parser.add_argument("--source")
    parser.add_argument("--metadata-manifest")
    parser.add_argument("--output-dir")
    parser.add_argument("--start-page", type=int)
    parser.add_argument("--end-page", type=int)
    parser.add_argument("--dpi", type=int)
    parser.add_argument("--pixel-budget", type=int, default=DEFAULT_PIXEL_BUDGET)
    parser.add_argument("--slice-pixel-budget", type=int, default=DEFAULT_SLICE_PIXEL_BUDGET)
    parser.add_argument("--encoded-budget", type=int, default=DEFAULT_ENCODED_BUDGET)
    parser.add_argument("--disk-reserve-bytes", type=int, default=0)
    args = parser.parse_args()

    if args.source:
        if not all((args.output_dir, args.start_page, args.end_page, args.dpi)):
            parser.error("--source requires --output-dir, --start-page, --end-page, and --dpi")
        if args.metadata_manifest:
            metadata = _load_bounded_json(Path(args.metadata_manifest), 64 * 1024 * 1024,
                                          "metadata manifest")
            if (not metadata.get("pdf_vision_only") or int(metadata.get("page_count", 0)) < args.end_page
                    or not metadata.get("source_sha256")):
                raise RenderError("metadata manifest does not match the requested PDF range")
        else:
            metadata = inspect_pdf(args.source)
        rendered = render_page_range(
            args.source, args.output_dir, args.start_page, args.end_page, args.dpi,
            args.pixel_budget, args.slice_pixel_budget, args.encoded_budget, args.disk_reserve_bytes,
        )
        profile = {"dpi": args.dpi, "slice_size": len(rendered), "pixel_budget": args.pixel_budget,
                   "reason": "explicit_range", "quality_warning": None}
        print(_write_render_manifest(Path(args.output_dir), metadata, rendered, profile))
        return 0

    if not args.cache_json or not args.output_dir_positional:
        parser.error("use --source ... for bounded PDF rendering or legacy <cache_json> <output_png_dir> [source]")
    args.output_dir = args.output_dir_positional
    args.source = args.source_positional
    return _legacy_main(args)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RenderError, OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)

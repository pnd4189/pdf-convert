#!/usr/bin/env python3
"""Prepare a bounded PDF conversion workspace with rendered PNGs and CV layout scaffolds.

Deterministic preprocessing stage for the unified /pdf-convert skill (no LLM calls).
Renders only the requested pages/slices under frozen pixel/byte/disk budgets,
produces per-slice isolated render manifests and instantiated prompts, and runs
lib/cv_grounding.py to emit exact table-cell grids, line boxes, and block
coordinates before vision extraction.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from lib.atomic_state import write_json_atomic
from lib.batch_policy import (
    CONTEXT_PNG_BYTES,
    CONTEXT_PROMPT_BYTES,
    LARGE_FILE_BYTES,
    MAX_METADATA_PAGES,
    PIXELS_PER_PAGE,
    PIXELS_PER_SLICE,
    RECOVERY_RESERVE_BYTES,
    policy_fingerprint,
)
from lib.cv_grounding import analyze_page_image, format_scaffold_for_prompt, write_scaffold_json

PIPELINE_VERSION = 5


def _load_renderer():
    spec = importlib.util.spec_from_file_location("pdf_step15_renderer", SCRIPT_DIR / "step1.5_render_pages.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _parse_pages_spec(spec: str, page_count: int) -> list[int]:
    pages: set[int] = set()
    for token in spec.split(","):
        part = token.strip()
        if not part:
            continue
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            lo, hi = int(lo_s), int(hi_s)
            if lo < 1 or hi < lo or hi > page_count:
                raise ValueError(f"page range out of bounds: {part} (1..{page_count})")
            pages.update(range(lo, hi + 1))
        else:
            p = int(part)
            if not 1 <= p <= page_count:
                raise ValueError(f"page out of bounds: {p} (1..{page_count})")
            pages.add(p)
    if not pages:
        raise ValueError("empty --pages specification")
    return sorted(pages)


def _safe_stem(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")
    return (cleaned[:48] or "document")


def _write_text_atomic(path: Path, text: str, *, max_bytes: int | None = None) -> None:
    encoded = text.encode("utf-8")
    if max_bytes is not None and len(encoded) > max_bytes:
        raise ValueError(f"{path.name} exceeds the {max_bytes}-byte ceiling ({len(encoded)} bytes)")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def _contiguous_runs(pages: list[int]) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    run_start = run_end = pages[0]
    for p in pages[1:]:
        if p == run_end + 1:
            run_end = p
        else:
            runs.append((run_start, run_end))
            run_start = run_end = p
    runs.append((run_start, run_end))
    return runs


def _render_slice_group(
    renderer,
    source: Path,
    png_dir: Path,
    group: list[int],
    requested_dpi: int,
) -> list[dict]:
    """Render all pages in one slice while enforcing slice-wide pixel and PNG-byte caps."""
    runs = _contiguous_runs(group)
    ladder = [value for value in renderer.DPI_LADDER if value <= requested_dpi] or [requested_dpi]
    last_error: Exception | None = None
    for effective_dpi in ladder:
        group_rendered: list[dict] = []
        pixel_total = 0
        encoded_total = 0
        overflowed = False
        try:
            for r_start, r_end in runs:
                rem_pixels = PIXELS_PER_SLICE - pixel_total
                rem_bytes = CONTEXT_PNG_BYTES - encoded_total
                if rem_pixels <= 0:
                    raise ValueError(
                        f"slice {group} exceeds the {PIXELS_PER_SLICE}-pixel slice budget"
                    )
                if rem_bytes <= 0:
                    overflowed = True
                    break
                items = renderer._render_range_once(
                    source,
                    png_dir,
                    r_start,
                    r_end,
                    effective_dpi,
                    pixel_budget=PIXELS_PER_PAGE,
                    slice_pixel_budget=rem_pixels,
                    encoded_budget=rem_bytes,
                    disk_reserve_bytes=RECOVERY_RESERVE_BYTES,
                )
                pixel_total += sum(int(it["pixels"]) for it in items)
                encoded_total += sum(int(it["png_bytes"]) for it in items)
                group_rendered.extend(items)
            if not overflowed:
                return group_rendered
        except renderer._EncodedBudgetExceeded as exc:
            last_error = exc
            overflowed = True
        except Exception:
            for item in group_rendered:
                Path(item["png_path"]).unlink(missing_ok=True)
            raise
        # Clean up partial PNGs before stepping down DPI ladder
        for item in group_rendered:
            Path(item["png_path"]).unlink(missing_ok=True)
    raise ValueError(f"DPI ladder exhausted for slice pages {group}: {last_error}")


def _guard_existing_workdir(
    work_dir: Path,
    source_sha256: str,
    selected_pages: list[int],
    *,
    clean: bool,
) -> None:
    """Prevent silent mixing of stale page_*.md files across different PDFs or page sets."""
    if not work_dir.exists():
        return
    if work_dir.is_symlink() or not work_dir.is_dir():
        raise ValueError(f"work_dir must be a real directory: {work_dir}")
    manifest_path = work_dir / "native_manifest.json"
    md_dir = work_dir / "md"
    has_existing_md = md_dir.is_dir() and any(md_dir.glob("*.md"))

    if clean:
        for sub in ("png", "md", "scaffolds", "slices"):
            target = work_dir / sub
            if target.is_symlink():
                raise ValueError(f"refusing to clean symlinked directory: {target}")
            if target.exists():
                shutil.rmtree(target)
        for stale in list(work_dir.glob("slice-*.scaffold.txt")) + [
            manifest_path,
            work_dir / "qa_report.json",
        ]:
            if stale.exists() and not stale.is_symlink():
                stale.unlink()
        return

    if manifest_path.is_file() and not manifest_path.is_symlink():
        try:
            prev = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"existing native_manifest.json is unreadable ({exc}); pass --clean") from exc
        if prev.get("source_sha256") != source_sha256 or prev.get("pages") != selected_pages:
            raise ValueError(
                "work_dir already belongs to a different PDF or page set; pass --clean or use a fresh --work-dir"
            )
    elif has_existing_md:
        raise ValueError(
            "work_dir/md contains pre-existing markdown files without a matching manifest; pass --clean or use a fresh --work-dir"
        )


def _instantiate_slice_prompt(
    template: str,
    slice_id: str,
    group: list[int],
    png_dir: Path,
    md_dir: Path,
    slice_render_manifest: Path,
    scaffold_text: str,
) -> str:
    """Populate all placeholders in ade_prompt_vision.txt and attach bounded CV scaffolds."""
    pages_display = f"{group[0]}..{group[-1]}" if group == list(range(group[0], group[-1] + 1)) else ",".join(str(p) for p in group)
    replacements = {
        "__SLICE_ID__": slice_id,
        "__SOURCE_START__": str(group[0]),
        "__SOURCE_END__": str(group[-1]),
        "__PNG_DIR__": str(png_dir.resolve()),
        "__MD_DIR__": str(md_dir.resolve()),
        "__RENDER_MANIFEST__": str(slice_render_manifest.resolve()),
    }
    instantiated = template
    for key, value in replacements.items():
        instantiated = instantiated.replace(key, value)
    if pages_display != f"{group[0]}..{group[-1]}":
        instantiated = instantiated.replace(
            f"source pages (1-based, inclusive): {group[0]}..{group[-1]}",
            f"source pages (1-based, exact set): {pages_display}",
        )
    if scaffold_text.strip():
        combined = f"{instantiated.rstrip()}\n\n{scaffold_text.strip()}\n"
        if len(combined.encode("utf-8")) <= CONTEXT_PROMPT_BYTES:
            return combined
    return instantiated


def prepare_job(
    source_pdf: Path,
    work_dir: Path,
    *,
    pages_spec: str | None = None,
    dpi_override: int | None = None,
    slice_size_override: int | None = None,
    skip_ocr: bool = False,
    clean: bool = False,
    model_name: str = "native-vision",
    soft_qa_policy: str | None = None,
) -> dict:
    import fitz

    tools = getattr(fitz, "TOOLS", None)
    if tools is not None:
        if hasattr(tools, "mupdf_display_errors"):
            tools.mupdf_display_errors(False)
        if hasattr(tools, "mupdf_display_warnings"):
            tools.mupdf_display_warnings(False)

    renderer = _load_renderer()
    source = source_pdf.resolve(strict=True)
    if source.suffix.lower() != ".pdf":
        raise ValueError(f"only PDF inputs are supported by prepare_slice_job.py: {source}")

    metadata = renderer.inspect_pdf(source)
    page_count = int(metadata["page_count"])
    if page_count > MAX_METADATA_PAGES:
        raise ValueError(f"PDF exceeds {MAX_METADATA_PAGES}-page safety cap ({page_count} pages)")

    profile = renderer.choose_render_profile(metadata, PIXELS_PER_PAGE, PIXELS_PER_SLICE)
    # M3 fix: never allow overrides to raise DPI or slice_size above the safety cap for >200 MB / extreme PDFs.
    is_capped_pdf = int(metadata["source_bytes"]) > LARGE_FILE_BYTES or profile["reason"] in {
        "large_file_or_extreme_page",
        "large_page_200_to_150_dpi",
    }
    dpi = int(dpi_override or profile["dpi"])
    if dpi not in {150, 200, 250, 300}:
        raise ValueError(f"DPI must be one of 150, 200, 250, 300 (got {dpi})")
    if is_capped_pdf and dpi > int(profile["dpi"]):
        raise ValueError(f"--dpi {dpi} exceeds frozen safety cap ({profile['dpi']} DPI) for large/extreme PDF")

    slice_size = int(slice_size_override or profile["slice_size"])
    if not 1 <= slice_size <= 4:
        raise ValueError(f"slice size must be 1..4 (got {slice_size})")
    if is_capped_pdf and slice_size > int(profile["slice_size"]):
        raise ValueError(f"--slice-size {slice_size} exceeds frozen safety cap ({profile['slice_size']}) for large/extreme PDF")

    selected_pages = _parse_pages_spec(pages_spec, page_count) if pages_spec else list(range(1, page_count + 1))
    _guard_existing_workdir(work_dir, metadata["source_sha256"], selected_pages, clean=clean)

    work_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    png_dir = work_dir / "png"
    md_dir = work_dir / "md"
    scaffold_dir = work_dir / "scaffolds"
    slices_dir = work_dir / "slices"
    for d in (png_dir, md_dir, scaffold_dir, slices_dir):
        d.mkdir(mode=0o700, exist_ok=True)

    template_path = SCRIPT_DIR / "ade_prompt_vision.txt"
    template_raw = template_path.read_bytes()
    if len(template_raw) > CONTEXT_PROMPT_BYTES:
        raise ValueError("ade_prompt_vision.txt exceeds the 64 KiB prompt ceiling")
    prompt_template = template_raw.decode("utf-8")
    prompt_sha256 = hashlib.sha256(template_raw).hexdigest()

    effective_soft_policy = soft_qa_policy or os.environ.get("PDF_SOFT_QA_POLICY", "reject")
    if effective_soft_policy not in {"reject", "allow-with-warning"}:
        raise ValueError("soft_qa_policy must be reject or allow-with-warning")

    rendered_pages: list[dict] = []
    slices: list[dict] = []
    pdf_doc = fitz.open(source)
    try:
        for idx in range(0, len(selected_pages), slice_size):
            group = selected_pages[idx:idx + slice_size]
            slice_id = f"slice-{group[0]:05d}-{group[-1]:05d}"
            group_rendered = _render_slice_group(renderer, source, png_dir, group, dpi)

            scaffold_texts: list[str] = []
            for item in group_rendered:
                pid = int(item["page_id"])
                scaffold = analyze_page_image(
                    item["png_path"],
                    page_id=pid,
                    pdf_path=source,
                    page_index=pid,
                    use_ocr=not skip_ocr,
                    pdf_doc=pdf_doc,
                )
                scaf_path = scaffold_dir / f"page_{pid}.scaffold.json"
                write_scaffold_json(scaffold, scaf_path)
                item["scaffold_path"] = str(scaf_path.resolve())
                scaffold_texts.append(format_scaffold_for_prompt(scaffold))

            rendered_pages.extend(group_rendered)
            scaffold_bundle = "\n\n".join(scaffold_texts) + "\n"
            slice_scaffold_path = work_dir / f"{slice_id}.scaffold.txt"
            _write_text_atomic(slice_scaffold_path, scaffold_bundle)

            # C5: per-slice isolated render_manifest.json + instantiated prompt.txt
            slice_dir = slices_dir / slice_id
            slice_dir.mkdir(mode=0o700, exist_ok=True)
            slice_render_manifest = slice_dir / "render_manifest.json"
            write_json_atomic(slice_render_manifest, {
                "version": 1,
                "slice_id": slice_id,
                "source_sha256": metadata["source_sha256"],
                "source_basename": source.name,
                "page_count": page_count,
                "source_pages": group,
                "profile": {**profile, "dpi": dpi, "slice_size": slice_size},
                "rendered_pages": group_rendered,
            })
            slice_prompt_text = _instantiate_slice_prompt(
                prompt_template, slice_id, group, png_dir, md_dir, slice_render_manifest, scaffold_bundle
            )
            slice_prompt_path = slice_dir / "prompt.txt"
            _write_text_atomic(slice_prompt_path, slice_prompt_text, max_bytes=CONTEXT_PROMPT_BYTES)

            slices.append({
                "slice_id": slice_id,
                "source_pages": group,
                "page_ids": [p - 1 for p in group],
                "scaffold_prompt": str(slice_scaffold_path.resolve()),
                "prompt_path": str(slice_prompt_path.resolve()),
                "render_manifest": str(slice_render_manifest.resolve()),
                "rendered_pages": group_rendered,
            })
    finally:
        pdf_doc.close()

    fp = policy_fingerprint(
        pipeline_version=PIPELINE_VERSION,
        model_set=[model_name],
        render_dpi=dpi,
        slice_size=slice_size,
        soft_qa_policy=effective_soft_policy,
        prompt_sha256=prompt_sha256,
        pixel_budget=PIXELS_PER_PAGE,
        slice_pixel_budget=PIXELS_PER_SLICE,
    )
    render_manifest_path = png_dir / "render_manifest.json"
    manifest = {
        "version": 2,
        "pipeline_version": PIPELINE_VERSION,
        "mode": "safe_pdf_metadata_only",
        "pdf_vision_only": True,
        "skip_visual_audit": True,
        "skip_native_extraction": False,
        "model_set": [model_name],
        "render_dpi": dpi,
        "slice_size": slice_size,
        "soft_qa_policy": effective_soft_policy,
        "policy_fingerprint": fp,
        "input_file": str(source),
        "source_basename": source.name,
        "source_sha256": metadata["source_sha256"],
        "source_bytes": metadata["source_bytes"],
        "output_name": _safe_stem(source.stem),
        "workspace": str(work_dir.resolve()),
        "png_dir": str(png_dir.resolve()),
        "md_dir": str(md_dir.resolve()),
        "scaffold_dir": str(scaffold_dir.resolve()),
        "slices_dir": str(slices_dir.resolve()),
        "pages": selected_pages,
        "page_count": len(selected_pages),
        "source_page_count": page_count,
        "render_profile": {**profile, "dpi": dpi, "slice_size": slice_size},
        "rendered_pages": rendered_pages,
        "slices": slices,
        "render_manifest": str(render_manifest_path.resolve()),
    }
    write_json_atomic(render_manifest_path, {
        "version": 1,
        "source_sha256": metadata["source_sha256"],
        "source_basename": source.name,
        "page_count": page_count,
        "profile": manifest["render_profile"],
        "rendered_pages": rendered_pages,
    })
    manifest_path = work_dir / "native_manifest.json"
    write_json_atomic(manifest_path, manifest)
    return {"manifest_path": str(manifest_path.resolve()), **manifest}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prepare bounded PDF slices with CV layout scaffolds")
    parser.add_argument("--file", required=True, type=Path, help="Absolute path to input PDF")
    parser.add_argument("--work-dir", required=True, type=Path, help="Private workspace directory")
    parser.add_argument("--pages", default=None, help="1-based page selection, e.g. '42,410,674' or '1-4'")
    parser.add_argument("--dpi", type=int, default=None, choices=(150, 200, 250, 300))
    parser.add_argument("--slice-size", type=int, default=None, choices=(1, 2, 3, 4))
    parser.add_argument("--skip-ocr", action="store_true", help="Skip RapidOCR line detection (tables + native text only)")
    parser.add_argument("--clean", action="store_true", help="Clear stale workspace artifacts before preparing")
    parser.add_argument("--model", default="native-vision", help="Model label recorded in provenance metadata")
    parser.add_argument("--soft-policy", choices=("reject", "allow-with-warning"), default=None)
    args = parser.parse_args(argv)
    try:
        result = prepare_job(
            args.file,
            args.work_dir,
            pages_spec=args.pages,
            dpi_override=args.dpi,
            slice_size_override=args.slice_size,
            skip_ocr=args.skip_ocr,
            clean=args.clean,
            model_name=args.model,
            soft_qa_policy=args.soft_policy,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({
        "manifest_path": result["manifest_path"],
        "md_dir": result["md_dir"],
        "png_dir": result["png_dir"],
        "scaffold_dir": result["scaffold_dir"],
        "pages": result["pages"],
        "slices": [{
            "slice_id": s["slice_id"],
            "source_pages": s["source_pages"],
            "render_manifest": s["render_manifest"],
            "prompt_path": s["prompt_path"],
            "scaffold_prompt": s["scaffold_prompt"],
        } for s in result["slices"]],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

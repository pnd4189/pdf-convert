#!/usr/bin/env python3
"""Deterministic O(1) RAM/disk batch state machine for agy-native /pdf-convert v4.0.

Handles single small PDFs, massive 800+ page books, and 50-100 book folders with:
  - Zero external APIs (no Vertex, no API keys) and zero headless `agy -p`.
  - Lossless auto-splitting (`<= 200` pages/part) on durable disk + streaming stitching.
  - Per-page free CV layout routing (`lib/page_router.py`) + homogeneous slicing
    (fast_vision slices never mixed with heavy_vision slices).
  - Automatic QA-failure escalation (`fast_vision` -> `heavy_vision` on retry) + partial salvage.
  - Strict O(1) disk hygiene: deletes slice PNGs immediately in `commit-slice`, deletes part
    intermediates on part merge, and deletes split/stage work immediately on verified book commit.
  - Per-book fault isolation for corrupt/unreadable PDFs and exact per-page resume checkpoints.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
import unicodedata

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from lib.atomic_state import write_json_atomic
from lib.batch_manifest import COVERAGE_FLOOR, output_page_count
from lib import pdf_preprocessors
from lib.batch_policy import (
    CONTEXT_PNG_BYTES,
    CONTEXT_PROMPT_BYTES,
    PIXELS_PER_PAGE,
    PIXELS_PER_SLICE,
    RECOVERY_RESERVE_BYTES,
    policy_fingerprint,
)
from lib.cv_grounding import analyze_page_image, format_scaffold_for_prompt, write_scaffold_json
from lib.job_identity import create_source_snapshot, safe_slug
from lib.page_repair import (
    audit_existing_pages,
    load_existing_pages,
    rehydrate_salvaged_page,
    resolve_existing_json_inputs,
)
from lib.page_router import (
    DEFAULT_FAST_SLICE_SIZE,
    DEFAULT_HEAVY_SLICE_SIZE,
    DIGITAL_FAST_DPI,
    ROLE_FAST,
    ROLE_HEAVY,
    STANDARD_DPI,
    classify_page_scaffold,
    group_homogeneous_slices,
)
from lib.part_stitcher import (
    DEFAULT_MAX_PAGES_PER_PART,
    StitchError,
    inspect_pdf_page_count,
    sha256_file,
    split_pdf_lossless,
    stitch_part_artifacts,
)

VN_TZ = timezone(timedelta(hours=7))
STATE_FILENAME = "batch-state.json"
DEFAULT_STATE_ROOT = str(Path.home() / ".local/state/pdf-convert-agy")
PIPELINE_VERSION = 6
MAX_HEAVY_PAGE_RETRIES = 3
SPLIT_META_KEYS = ("orig_source", "presplit_source", "orig_pages", "spread_pages", "split_direction")


def _load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPT_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _now_vn() -> str:
    return datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M:%S +07:00")


def _tree_bytes(root: Path) -> int:
    if not root.exists():
        return 0
    total = 0
    for cur, _, files in os.walk(root, followlinks=False):
        for fname in files:
            try:
                total += (Path(cur) / fname).lstat().st_size
            except OSError:
                continue
    return total


def _temp_bytes(state_root: Path) -> int:
    return sum(
        _tree_bytes(state_root / sub)
        for sub in ("active-slice", "stage", "presplit", "split-work", "part-work", "local-tmp-slice")
    )


def _is_fuse_or_network_path(path: Path) -> bool:
    resolved = str(path.resolve(strict=False))
    if "/cloud/" in resolved or "/gdrive" in resolved.lower():
        return True
    try:
        best_mp, best_fs = "", ""
        for line in Path("/proc/mounts").read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            mp = parts[1].replace("\\040", " ")
            fs = parts[2].lower()
            if resolved == mp or resolved.startswith(mp.rstrip("/") + "/"):
                if len(mp) > len(best_mp):
                    best_mp, best_fs = mp, fs
        return best_fs.startswith("fuse") or best_fs in {"cifs", "nfs", "nfs4", "sshfs", "davfs"}
    except OSError:
        return False


def _stage_source_if_needed(source: Path, stage_dir: Path, doc_key: str, *, force_stage: bool) -> Path:
    if not force_stage and not _is_fuse_or_network_path(source):
        return source
    stage_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    staged = stage_dir / f"{doc_key}.pdf"
    src_size = source.stat().st_size
    if staged.is_file() and not staged.is_symlink() and staged.stat().st_size == src_size:
        return staged
    create_source_snapshot(source, staged)
    return staged


def _discover_pdfs(target: Path, *, is_file: bool, recursive: bool, order: str) -> list[Path]:
    if is_file:
        resolved = target.resolve(strict=True)
        if not resolved.is_file() or resolved.suffix.lower() != ".pdf":
            raise ValueError(f"not a PDF file: {target}")
        return [resolved]
    root = target.resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"not a folder: {target}")
    iterator = root.rglob("*") if recursive else root.iterdir()
    pdfs = [
        p.resolve() for p in iterator
        if p.is_file() and not p.is_symlink() and p.suffix.lower() == ".pdf"
    ]
    if order == "name":
        pdfs.sort(key=lambda p: os.fsencode(str(p.relative_to(root))))
    else:
        pdfs.sort(key=lambda p: (p.stat().st_size, os.fsencode(str(p.relative_to(root)))))
    return pdfs


def _emit_json(
    payload: dict[str, Any],
    json_out: Path | None = None,
    *,
    indent: int | None = 2,
    print_stdout: bool = True,
) -> None:
    if json_out is not None:
        write_json_atomic(json_out.expanduser().resolve(), payload)
    if print_stdout:
        print(json.dumps(payload, ensure_ascii=False, indent=indent))


def _check_writable_output_dir(output_dir: Path) -> str | None:
    resolved = output_dir.resolve(strict=False)
    anc = resolved
    while not anc.exists() and anc.parent != anc:
        anc = anc.parent
    anc_str = str(anc)
    try:
        best_mp, best_opts = "", ""
        for line in Path("/proc/mounts").read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            mp = parts[1].replace("\\040", " ")
            if anc_str == mp or anc_str.startswith(mp.rstrip("/") + "/"):
                if len(mp) > len(best_mp):
                    best_mp, best_opts = mp, parts[3]
        if best_mp and "ro" in best_opts.split(","):
            return (
                f"output_dir resides on a read-only mount ({best_mp}): {output_dir} "
                "— pass --output-dir on a writable path"
            )
    except OSError:
        pass
    if not os.access(anc, os.W_OK | os.X_OK):
        return f"output_dir is not writable: {output_dir} (parent {anc} lacks write permission)"
    return None


def _fast_stat_head_tail_sha256(path: Path, size_b: int, mtime_ns: int) -> str:
    """Fast bounded fingerprint (<= 128 KiB read) for uncached --dry-run planning on FUSE."""
    h = hashlib.sha256()
    h.update(f"dry-run:{size_b}:{mtime_ns}:".encode("utf-8"))
    with path.open("rb") as handle:
        h.update(handle.read(65536))
        if size_b > 65536:
            handle.seek(max(65536, size_b - 65536))
            h.update(handle.read(65536))
    return h.hexdigest()


def _stem_component(text: str, limit: int) -> str:
    ascii_slug = safe_slug(text, limit)
    if ascii_slug != "document" or not any(ch.isalnum() for ch in text):
        return ascii_slug
    norm = unicodedata.normalize("NFC", text)
    cleaned = re.sub(r"[^\w]+", "-", norm, flags=re.UNICODE).strip("-")
    if not cleaned:
        return "document"
    if len(cleaned) > limit and limit >= 20:
        tail_len = min(14, max(6, limit // 4))
        head_len = max(1, limit - tail_len - 1)
        head = cleaned[:head_len].rstrip("-")
        tail = cleaned[-tail_len:].lstrip("-")
        cleaned = f"{head}-{tail}".strip("-") if (head and tail) else cleaned[:limit].strip("-")
    return cleaned[:limit].strip("-") or "document"


def _book_output_stem(source: Path, root: Path | None, used_stems: set[str], digest: str) -> str:
    rel = source.relative_to(root) if (root is not None and source.is_relative_to(root)) else Path(source.name)
    parts = [_stem_component(p, 24) for p in rel.parent.parts] + [_stem_component(source.stem, 64)]
    candidate = "__".join(p for p in parts if p) or "document"
    if len(candidate) > 80:
        head = candidate[:65].rstrip("-_")
        tail = candidate[-14:].lstrip("-_")
        candidate = (f"{head}-{tail}" if (head and tail) else candidate[:80])[:80].strip("-_") or "document"
    if candidate in used_stems:
        candidate = f"{candidate[:71].rstrip('-_')}-{digest[:8]}"
    used_stems.add(candidate)
    return candidate


def _verified_book_complete(
    entry: dict[str, Any],
    source_sha256: str,
    source_pages: int,
    *,
    output_dir: Path | None = None,
) -> bool:
    if entry.get("status") != "complete" or entry.get("source_sha256") != source_sha256:
        return False
    out_raw = entry.get("final_output")
    if not out_raw:
        return False
    out_path = Path(str(out_raw))
    overwrite_raw = entry.get("overwrite_target")
    if overwrite_raw:
        if out_path.resolve(strict=False) != Path(str(overwrite_raw)).resolve(strict=False):
            return False
    elif output_dir is not None and out_path.parent.resolve() != output_dir.resolve():
        return False
    if not out_path.is_file() or out_path.is_symlink():
        return False
    return source_pages > 0 and output_page_count(out_path) == source_pages


def _load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.is_file():
        return {
            "version": 2,
            "runner_status": "idle",
            "updated_at": time.time(),
            "updated_at_vn": _now_vn(),
            "order_keys": [],
            "documents": {},
            "stats": {"pages_fast": 0, "pages_heavy": 0, "qa_escalations": 0},
        }
    data = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("documents"), dict):
        raise ValueError(f"corrupt batch state: {state_path}")
    data.setdefault("order_keys", list(data["documents"].keys()))
    data.setdefault("stats", {"pages_fast": 0, "pages_heavy": 0, "qa_escalations": 0})
    return data


def _save_state(state_path: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = time.time()
    state["updated_at_vn"] = _now_vn()
    write_json_atomic(state_path, state)


def _copy_atomic(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.part")
    try:
        shutil.copy2(src, tmp)
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def _cleanup_book_temps(state_root: Path, doc_key: str) -> None:
    for sub in ("split-work", "part-work"):
        target = state_root / sub / doc_key
        if target.exists() and not target.is_symlink():
            shutil.rmtree(target, ignore_errors=True)
    staged = state_root / "stage" / f"{doc_key}.pdf"
    staged.unlink(missing_ok=True)
    presplit = state_root / "presplit" / f"{doc_key}.pdf"
    presplit.unlink(missing_ok=True)
    (state_root / "routing-audit" / f"{doc_key}.json").unlink(missing_ok=True)


def _cleanup_failed_book_binaries(state_root: Path, doc_key: str) -> None:
    """Release heavy binary temps (stage + split PDFs) on failure while preserving OCR progress in part-work."""
    split_target = state_root / "split-work" / doc_key
    if split_target.exists() and not split_target.is_symlink():
        shutil.rmtree(split_target, ignore_errors=True)
    staged = state_root / "stage" / f"{doc_key}.pdf"
    staged.unlink(missing_ok=True)
    presplit = state_root / "presplit" / f"{doc_key}.pdf"
    presplit.unlink(missing_ok=True)

    part_work_doc = state_root / "part-work" / doc_key
    if part_work_doc.exists() and not part_work_doc.is_symlink():
        has_progress = any(part_work_doc.rglob("part-*.json")) or any(part_work_doc.rglob("page_*.md"))
        if not has_progress:
            shutil.rmtree(part_work_doc, ignore_errors=True)


def _is_likely_clean_digital_page(pdf_doc: Any, page_index: int) -> bool:
    """Fast PyMuPDF pre-check to render pure digital text pages directly at 150 DPI."""
    try:
        page = pdf_doc.load_page(page_index)
        if page.get_images(full=False):
            return False
        if len(page.get_drawings()) > 4:
            return False
        text = page.get_text("text").strip()
        return len(text) >= 40
    except Exception:
        return False


def _render_single_page_png(pdf_doc: Any, page_index: int, png_path: Path, dpi: int, *, pdf_path: Path | None = None) -> dict[str, Any]:
    png_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if pdf_doc is not None:
        import fitz

        page = pdf_doc.load_page(page_index)
        scale = dpi / 72.0
        w_est = int(math.ceil(page.rect.width * scale))
        h_est = int(math.ceil(page.rect.height * scale))
        min_long_edge = 1800
        if max(w_est, h_est) < min_long_edge and max(page.rect.width, page.rect.height) > 1:
            scale = min_long_edge / max(page.rect.width, page.rect.height)
            w_est = int(math.ceil(page.rect.width * scale))
            h_est = int(math.ceil(page.rect.height * scale))
        if w_est * h_est > PIXELS_PER_PAGE:
            scale *= (PIXELS_PER_PAGE / max(1, w_est * h_est)) ** 0.5
            dpi = max(120, int(round(scale * 72.0)))
        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
        try:
            png_bytes = pix.tobytes("png")
            width, height = int(pix.width), int(pix.height)
        finally:
            del pix
        png_path.write_bytes(png_bytes)
        os.chmod(png_path, 0o600)
    else:
        if pdf_path is None:
            raise RuntimeError("pdf_path is required for pdftoppm fallback rendering")
        p1 = page_index + 1
        prefix = png_path.with_suffix("")
        proc = subprocess.run(
            ["pdftoppm", "-png", "-singlefile", "-cropbox", "-r", str(dpi), "-f", str(p1), "-l", str(p1), str(pdf_path), str(prefix)],
            capture_output=True, text=True, check=False,
        )
        if proc.returncode != 0 or not png_path.is_file():
            raise RuntimeError(f"pdftoppm fallback failed on page {p1}: {(proc.stderr or proc.stdout)[-200:]}")
        os.chmod(png_path, 0o600)
        png_bytes = png_path.read_bytes()
        from PIL import Image

        with Image.open(png_path) as im:
            width, height = int(im.width), int(im.height)

    return {
        "page_id": page_index,
        "source_page": page_index + 1,
        "png_name": png_path.name,
        "png_path": str(png_path.resolve()),
        "png_bytes": len(png_bytes),
        "png_sha256": hashlib.sha256(png_bytes).hexdigest(),
        "width": width,
        "height": height,
        "dpi": dpi,
    }


def _safe_analyze_page(png_path: Path, *, page_id: int, pdf_path: Path, pdf_doc: Any) -> dict[str, Any]:
    try:
        # Pure Gemini Vision architecture: OpenCV extracts coordinate geometry ONLY (zero external RapidOCR).
        return analyze_page_image(
            png_path, page_id=page_id, pdf_path=pdf_path, page_index=page_id, use_ocr=False, pdf_doc=pdf_doc
        )
    except ImportError:
        return {
            "page_id": page_id,
            "text_source": "none",
            "tables": [],
            "visual_blobs": [],
            "blocks": [],
            "lines": [],
        }


def _enrich_scaffold_tables_from_png(md_text: str, scaf: dict[str, Any], png_path: Path) -> dict[str, Any]:
    """Run borderless/mismatched HTML table ink-valley refinement BEFORE deleting slice PNGs."""
    if "<table" not in md_text.lower() or not png_path.is_file():
        return scaf
    try:
        import re as _re
        from lib.ade_grounding import _TableGridParser, box_iou, parse_normalized_box
        from lib.cv_grounding import refine_table_edges_from_image
    except Exception:
        return scaf

    anchor_re = _re.compile(
        r"""<a\s+id\s*=\s*['"][^'"]+['"]\s*(?:box\s*=\s*['"]([^'"]+)['"])?\s*>\s*</a>""",
        _re.IGNORECASE,
    )
    anchors = list(anchor_re.finditer(md_text))
    segments: list[tuple[list[float] | None, str]] = []
    if anchors:
        for i, m in enumerate(anchors):
            start = m.end()
            end = anchors[i + 1].start() if i + 1 < len(anchors) else len(md_text)
            seg = md_text[start:end]
            if "<table" in seg.lower():
                segments.append((parse_normalized_box(m.group(1)) if m.group(1) else None, seg))
    else:
        segments.append((None, md_text))

    tables = list(scaf.get("tables") or [])
    changed = False
    for table_box, seg in segments:
        parser = _TableGridParser()
        parser.feed(seg)
        n_rows, n_cols = parser.n_rows, parser.n_cols
        if n_rows <= 0 or n_cols <= 0:
            continue
        matched_idx: int | None = None
        if tables:
            if table_box is not None:
                scored = [(box_iou(table_box, t["box"]), idx) for idx, t in enumerate(tables) if t.get("box")]
                scored.sort(key=lambda item: item[0], reverse=True)
                if scored and scored[0][0] >= 0.25:
                    matched_idx = scored[0][1]
            elif len(tables) == 1:
                matched_idx = 0
        existing = tables[matched_idx] if matched_idx is not None else None
        resolved_box = (
            list(existing["box"])
            if (existing and (table_box is None or existing.get("grid_type", "ruled") == "ruled" or box_iou(table_box, existing["box"]) >= 0.85))
            else (list(table_box) if table_box else (list(existing["box"]) if existing else None))
        )
        if not resolved_box:
            continue
        has_rows = bool(existing and len(existing.get("row_edges") or []) == n_rows + 1)
        has_cols = bool(existing and len(existing.get("col_edges") or []) == n_cols + 1)
        if has_rows and has_cols:
            continue

        row_weights = [1.0] * max(1, n_rows)
        for cell in parser.cells:
            if cell["rowspan"] == 1 and 0 <= cell["row"] < n_rows:
                txt = cell["text"]
                est = max(1, txt.count("\n") + 1, int(math.ceil(len(txt) / 42.0)) if (cell["col"] == 0 and n_cols >= 3) else 1)
                row_weights[cell["row"]] = max(row_weights[cell["row"]], 1.0 + 0.65 * max(0, est - 1))
        row_weights[0] = max(row_weights[0], 1.5)
        try:
            img_rows, img_cols = refine_table_edges_from_image(
                png_path, resolved_box, n_rows, n_cols, row_weights=row_weights
            )
        except Exception:
            continue
        if not img_rows and not img_cols:
            continue
        updated = dict(existing) if existing else {"box": resolved_box, "grid_type": "refined_borderless", "cells": []}
        updated["box"] = resolved_box
        if not has_rows and img_rows and len(img_rows) == n_rows + 1:
            updated["row_edges"] = img_rows
        if not has_cols and img_cols and len(img_cols) == n_cols + 1:
            updated["col_edges"] = img_cols
        if matched_idx is not None:
            tables[matched_idx] = updated
        else:
            tables.append(updated)
        changed = True

    if changed:
        out = dict(scaf)
        out["tables"] = tables
        return out
    return scaf


def _build_slice_prompt(
    slice_id: str,
    source_pages: list[int],
    png_dir: Path,
    md_dir: Path,
    render_manifest: Path,
    scaffolds: list[dict[str, Any]],
    *,
    part_dir: Path | None = None,
    page_ids: list[int] | None = None,
) -> str:
    template = (SCRIPT_DIR / "ade_prompt_vision.txt").read_text(encoding="utf-8")
    is_contiguous = bool(source_pages) and source_pages == list(range(min(source_pages), max(source_pages) + 1))
    if not is_contiguous:
        exact_list = ", ".join(str(p) for p in source_pages)
        template = template.replace(
            "source pages (1-based, inclusive): __SOURCE_START__..__SOURCE_END__",
            f"source pages (1-based, exact list): {exact_list}",
        )
    replacements = {
        "__SLICE_ID__": slice_id,
        "__SOURCE_START__": str(min(source_pages)),
        "__SOURCE_END__": str(max(source_pages)),
        "__PNG_DIR__": str(png_dir.resolve()),
        "__MD_DIR__": str(md_dir.resolve()),
        "__RENDER_MANIFEST__": str(render_manifest.resolve()),
    }
    for k, v in replacements.items():
        template = template.replace(k, v)
    scaf_block = "\n\n".join(format_scaffold_for_prompt(s) for s in scaffolds)
    hints_block = ""
    if part_dir is not None and page_ids:
        hint_parts: list[str] = []
        for pid in page_ids:
            hpath = part_dir / "hybrid_hints" / f"page_{pid}.hint.json"
            if hpath.is_file():
                try:
                    hdata = json.loads(hpath.read_text(encoding="utf-8"))
                    blocks_preview = "\n".join(
                        f"- box={b.get('box')}: {b.get('text', '')[:300]}"
                        for b in (hdata.get("text_blocks") or [])[:25]
                    )
                    hint_parts.append(
                        f"HYBRID TRUE-PDF NATIVE TEXT HINT (page_id={pid}, digital text; first 25 blocks, each cut "
                        f"at 300 characters, so still transcribe the full page from the image; "
                        f"keep text verbatim and focus Vision on rich <:: [ILLUSTRATION|PHOTOGRAPH] ... : figure ::> descriptions):\n{blocks_preview}"
                    )
                except Exception:
                    pass
        if hint_parts:
            hints_block = "\n\n" + "\n\n".join(hint_parts)
    prompt = f"{template}\n\n{scaf_block}{hints_block}\n"
    if len(prompt.encode("utf-8")) > CONTEXT_PROMPT_BYTES:
        prompt = prompt.encode("utf-8")[: CONTEXT_PROMPT_BYTES - 128].decode("utf-8", errors="ignore") + "\n"
    return prompt


def _promote_single_part_output(part_json: Path, final_json: Path, *, export_v1: bool) -> dict[str, Any]:
    """Promote LandingAI Gen2 (.ade_v2.json) as default primary <book>.json + <book>.md + optional .ade_v1.json."""
    out_dir = final_json.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    stem, src_stem, src_dir = final_json.stem, part_json.stem, part_json.parent
    final_prov = out_dir / f"{stem}.provenance.json"
    final_md = out_dir / f"{stem}.md"
    final_v1 = out_dir / f"{stem}.ade_v1.json"
    src_prov = src_dir / f"{src_stem}.provenance.json"
    src_v2 = src_dir / f"{src_stem}.ade_v2.json"

    if not src_v2.is_file():
        raise StitchError(f"missing LandingAI Gen2 artifact for single-part promote: {src_v2}")

    v2_data = json.loads(src_v2.read_text(encoding="utf-8"))
    md_text = str(v2_data.get("markdown") or "")

    v1_written: str | None = None
    if export_v1:
        _copy_atomic(part_json, final_v1)
        v1_written = str(final_v1)
    _copy_atomic(src_v2, final_json)
    _write_text_atomic(final_md, md_text)
    if src_prov.is_file():
        prov = json.loads(src_prov.read_text(encoding="utf-8"))
        prov["schema_version"] = "ade_landing_ai_v2_structure"
        prov["output_sha256"] = sha256_file(final_json)
        write_json_atomic(final_prov, prov)
    return {
        "output_json": str(final_json),
        "output_md": str(final_md),
        "provenance_json": str(final_prov) if final_prov.is_file() else None,
        "ade_v2_json": str(final_json),
        "ade_v1_json": v1_written,
        "pages_present": output_page_count(final_json),
    }


def _check_non_overlapping(state_root: Path, output_dir: Path) -> None:
    if state_root == output_dir or state_root in output_dir.parents or output_dir in state_root.parents:
        raise ValueError("--state-root and --output-dir must not overlap")


def _active_docs(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Return document entries scoped to the active batch's order_keys."""
    docs_map = state.get("documents") or {}
    order_keys = state.get("order_keys")
    if isinstance(order_keys, list) and order_keys:
        return [docs_map[k] for k in order_keys if isinstance(docs_map.get(k), dict)]
    return [d for d in docs_map.values() if isinstance(d, dict)]


def _finalize_part(
    state_root: Path,
    entry: dict[str, Any],
    active_part: dict[str, Any],
    resume: dict[str, Any],
    *,
    soft_policy: str,
) -> tuple[bool, str | None]:
    """Merge a completed part into its verified part JSON and immediately delete part intermediates."""
    doc_key = str(entry["doc_key"])
    p_idx = int(active_part["part_index"])
    p_count = int(active_part["page_count"])
    part_pdf = Path(active_part["path"])
    part_dir = state_root / "part-work" / doc_key / f"part-{p_idx:04d}"
    canonical_md = part_dir / "pages"
    canonical_scaf = part_dir / "scaffolds"
    resume_path = part_dir / "resume.json"

    is_single_part = len(entry["parts"]) == 1
    part_sha = (
        str(entry["source_sha256"])
        if is_single_part
        else str(active_part.get("sha256") or sha256_file(part_pdf))
    )
    active_part["sha256"] = part_sha
    source_name = str(entry["source_basename"]) if is_single_part else part_pdf.name
    rendered_all = [resume["pages"][str(i)]["binding"] for i in range(p_count)]
    models_used = sorted({str(resume["pages"][str(i)].get("model_used", "agy-native")) for i in range(p_count)})
    final_manifest_path = part_dir / "final_manifest.json"
    pol = policy_fingerprint(
        model_set=models_used,
        dpi=STANDARD_DPI,
        slice_size=DEFAULT_HEAVY_SLICE_SIZE,
        policy_version=PIPELINE_VERSION,
        soft_qa_policy=soft_policy,
        runtime="agy-native",
    )
    write_json_atomic(final_manifest_path, {
        "version": 1,
        "pipeline_version": PIPELINE_VERSION,
        "pdf_vision_only": True,
        "source_basename": source_name,
        "source_sha256": part_sha,
        "page_count": p_count,
        "pages": list(range(1, p_count + 1)),
        "model_set": models_used,
        "render_dpi": STANDARD_DPI,
        "slice_size": DEFAULT_HEAVY_SLICE_SIZE,
        "soft_qa_policy": soft_policy,
        "policy_fingerprint": pol,
        "rendered_pages": rendered_all,
        "md_dir": str(canonical_md.resolve()),
        "scaffold_dir": str(canonical_scaf.resolve()),
    })
    part_out_dir = part_dir / "merged"
    part_out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    merge_cmd = [
        sys.executable, str(SCRIPT_DIR / "step3_merge.py"),
        "--name", f"part-{p_idx:04d}",
        "--md-dir", str(canonical_md),
        "--manifest", str(final_manifest_path),
        "--scaffold-dir", str(canonical_scaf),
        "--output-dir", str(part_out_dir),
    ]
    # Single-part books always emit LandingAI Gen2 (.ade_v2.json) to promote as default <book>.json.
    if is_single_part:
        merge_cmd.append("--export-v2")
    merged = subprocess.run(merge_cmd, capture_output=True, text=True, check=False)
    part_json = part_out_dir / f"part-{p_idx:04d}.json"
    if merged.returncode != 0 or not part_json.is_file():
        return False, f"step3_merge failed on part {p_idx}: {(merged.stderr or merged.stdout)[-300:]}"

    active_part["status"] = "complete"
    active_part["output_json"] = str(part_json.resolve())
    active_part["pages_present"] = output_page_count(part_json)
    # Immediately delete per-part canonical markdown/scaffolds now that merged part JSON is verified!
    shutil.rmtree(canonical_md, ignore_errors=True)
    shutil.rmtree(canonical_scaf, ignore_errors=True)
    final_manifest_path.unlink(missing_ok=True)
    resume_path.unlink(missing_ok=True)
    split_work_root = (state_root / "split-work").resolve()
    if not is_single_part and part_pdf.is_file() and split_work_root in part_pdf.resolve().parents:
        part_pdf.unlink(missing_ok=True)
    return True, None


def _finalize_book(
    state_root: Path,
    state: dict[str, Any],
    entry: dict[str, Any],
    *,
    soft_policy: str,
    export_v1: bool,
) -> tuple[bool, str | None, str | None, str | None]:
    """Promote single-part output or stitch multi-part book (LandingAI Gen2 default), then wipe all book temp files."""
    doc_key = str(entry["doc_key"])
    overwrite_raw = entry.get("overwrite_target")
    if overwrite_raw:
        final_json = Path(str(overwrite_raw))
    else:
        out_dir = Path(str(entry.get("output_dir") or state["output_dir"]))
        out_stem = str(entry["output_stem"])
        final_json = out_dir / f"{out_stem}.json"
    try:
        if len(entry["parts"]) == 1:
            res = _promote_single_part_output(
                Path(entry["parts"][0]["output_json"]), final_json, export_v1=export_v1
            )
            pages_final = res["pages_present"]
            final_v1 = res["ade_v1_json"]
            final_md = res["output_md"]
        else:
            stitched = stitch_part_artifacts(
                entry["parts"],
                final_json,
                source_basename=entry["source_basename"],
                source_sha256=entry["source_sha256"],
                total_source_pages=int(entry["source_pages"]),
                primary_format="v2",
                export_v1=export_v1,
                provenance_meta={
                    "pipeline_version": PIPELINE_VERSION,
                    "runtime": "agy-native",
                    "soft_qa_policy": soft_policy,
                },
            )
            pages_final = int(stitched["metadata"]["page_count"])
            final_v1 = stitched["ade_v1_json"]
            final_md = stitched["output_md"]

        expected_pages = int(entry["source_pages"])
        if pages_final != expected_pages:
            raise StitchError(f"final page count mismatch: {pages_final}/{expected_pages}")

        prov_dir = final_json.parent / "_provenance"
        if prov_dir.is_dir():
            prov_src = final_json.with_suffix(".provenance.json")
            if prov_src.is_file():
                _copy_atomic(prov_src, prov_dir / f"{final_json.stem}.provenance.json")
            (prov_dir / f"{final_json.stem}.quality.json").unlink(missing_ok=True)

        entry["status"] = "complete"
        entry["final_output"] = str(final_json)
        entry["final_md"] = final_md
        entry["final_v1"] = final_v1
        entry["schema_version"] = "ade_landing_ai_v2_structure"
        entry["pages_present"] = pages_final
        entry["completed_at"] = time.time()
        entry.pop("error", None)
        _cleanup_book_temps(state_root, doc_key)
        return True, str(final_json), final_v1, None
    except Exception as exc:
        err = f"final stitch/promote failed: {exc}"[:300]
        entry["status"] = "failed"
        entry["error"] = err
        _cleanup_failed_book_binaries(state_root, doc_key)
        return False, None, None, err


def _presplit_source(pdf: Path, state_root: Path, doc_key: str) -> tuple[Path, dict[str, Any]]:
    """Split 2-up spreads onto a private copy. Returns the PDF to process and, when split, its metadata."""
    dst = state_root / "presplit" / f"{doc_key}.pdf"
    res = pdf_preprocessors.presplit_2up_spreads(pdf, dst)
    if not res["split_performed"]:
        return pdf, {}
    return dst, {
        "orig_source": str(pdf),
        "presplit_source": str(dst),
        "orig_pages": int(res["orig_pages"]),
        "spread_pages": int(res["spread_pages"]),
        "split_direction": res["direction"],
        "new_pages": int(res["new_pages"]),
    }


def cmd_plan(args: argparse.Namespace) -> int:
    state_root = Path(args.state_root).expanduser().resolve()
    output_dir = Path(args.output_dir).expanduser().resolve()
    _check_non_overlapping(state_root, output_dir)
    ro_err = _check_writable_output_dir(output_dir)
    if ro_err:
        _emit_json({"error": ro_err}, args.json_out)
        return 1

    target = Path(args.file or args.folder).expanduser()
    is_file = bool(args.file)
    pdfs = _discover_pdfs(target, is_file=is_file, recursive=args.recursive, order=args.order)
    if not pdfs:
        _emit_json({"error": f"no PDF files found under {target}"}, args.json_out)
        return 1
    folder_root = None if is_file else target.resolve()

    state_path = state_root / STATE_FILENAME

    def _run_plan() -> dict[str, Any]:
        state = _load_state(state_path)
        docs_map = state["documents"]
        out_dir_resolved = output_dir.resolve()
        fallback_out_raw = state.get("output_dir")

        stat_cache: dict[tuple[str, int, int], tuple[str, int]] = {}
        used_stems: set[str] = set()
        for d in docs_map.values():
            if not isinstance(d, dict):
                continue
            src_k = d.get("orig_source") or d.get("source")
            sha_k = d.get("source_sha256")
            b_k = d.get("source_bytes")
            m_k = d.get("source_mtime_ns")
            p_k = d.get("source_pages")
            if (
                isinstance(src_k, str)
                and isinstance(sha_k, str)
                and len(sha_k) == 64
                and isinstance(b_k, int)
                and isinstance(m_k, int)
                and isinstance(p_k, int)
                and p_k > 0
            ):
                stat_cache[(src_k, b_k, m_k)] = (sha_k, p_k)
            if d.get("output_stem"):
                d_out_raw = d.get("output_dir") or fallback_out_raw
                if d_out_raw and Path(str(d_out_raw)).resolve() == out_dir_resolved:
                    used_stems.add(str(d["output_stem"]))

        plan_items: list[dict[str, Any]] = []
        order_keys: list[str] = []
        already_complete = 0
        unreadable = 0
        skipped_failed = 0
        pending_pages = 0

        for idx, pdf in enumerate(pdfs, start=1):
            try:
                st = pdf.stat()
                size_b = int(st.st_size)
                mtime_ns = int(st.st_mtime_ns)
                cached = stat_cache.get((str(pdf), size_b, mtime_ns))
                if cached is not None:
                    digest, pages = cached
                else:
                    pages = inspect_pdf_page_count(pdf)
                    digest = (
                        _fast_stat_head_tail_sha256(pdf, size_b, mtime_ns)
                        if args.dry_run
                        else sha256_file(pdf)
                    )
            except Exception as exc:
                unreadable += 1
                err_key = f"unreadable-{safe_slug(pdf.stem, 32)}-{idx}"
                order_keys.append(err_key)
                if not args.dry_run:
                    docs_map[err_key] = {
                        "doc_key": err_key,
                        "source": str(pdf),
                        "source_basename": pdf.name,
                        "output_dir": str(output_dir),
                        "status": "failed",
                        "error": f"unreadable PDF: {exc}"[:300],
                        "updated_at": time.time(),
                    }
                plan_items.append({"file": str(pdf), "status": "unreadable", "error": str(exc)[:200]})
                continue

            doc_key = f"{safe_slug(pdf.stem, 32)}-{digest[:12]}"
            order_keys.append(doc_key)
            existing = docs_map.get(doc_key) or {}
            prev_status = existing.get("status")
            has_progress = bool(existing.get("parts"))
            no_presplit = getattr(args, "no_presplit", False)
            was_split = bool(existing.get("presplit_source"))
            if was_split and no_presplit and not has_progress and not args.dry_run:
                existing = {k: v for k, v in existing.items() if k not in SPLIT_META_KEYS}
                was_split = False
                pages = inspect_pdf_page_count(pdf)
            if was_split:
                pages = int(existing["source_pages"])
            done = _verified_book_complete(existing, digest, pages, output_dir=output_dir)
            to_process = not (args.dry_run or done or (prev_status == "failed" and not args.retry_failed))
            effective_pdf = pdf
            split_meta: dict[str, Any] = {}
            # A book already in progress keeps the page numbering it started with: splitting it now would
            # mix finished pages of the old numbering with new ones.
            if was_split and Path(existing["presplit_source"]).is_file():
                effective_pdf = Path(existing["presplit_source"])
            elif to_process and (was_split or not (has_progress or no_presplit)):
                try:
                    effective_pdf, split_meta = _presplit_source(pdf, state_root, doc_key)
                except Exception as exc:
                    # OCR on an unsplit spread mixes the two facing pages, so this book stops here.
                    unreadable += 1
                    err = f"2-up presplit failed: {exc}"[:300]
                    docs_map[doc_key] = {
                        **existing,
                        "doc_key": doc_key,
                        "source": str(pdf),
                        "source_basename": pdf.name,
                        "output_dir": str(output_dir),
                        "status": "failed",
                        "error": err,
                        "updated_at": time.time(),
                    }
                    plan_items.append({"file": str(pdf), "status": "presplit_failed", "error": err})
                    continue
                if split_meta:
                    pages = int(split_meta.pop("new_pages"))
            triage_info = existing.get("triage") or {}
            if to_process and not triage_info:
                try:
                    triage_info = pdf_preprocessors.triage_pdf(effective_pdf, filename_hint=pdf.name)
                except Exception as exc:
                    # Triage only picks the Tier 1 language; without it the book skips Tier 1.
                    print(f"WARN triage failed for {pdf.name}: {exc}", file=sys.stderr)
            n_parts = 1 if pages <= args.max_pages_per_part else math.ceil(pages / args.max_pages_per_part)
            existing_out_raw = existing.get("output_dir") or fallback_out_raw
            same_out_dir = bool(existing_out_raw and Path(str(existing_out_raw)).resolve() == out_dir_resolved)

            if done:
                already_complete += 1
                st_label = "already_complete"
            elif prev_status == "failed" and not args.retry_failed:
                skipped_failed += 1
                st_label = "failed"
            else:
                pending_pages += pages
                st_label = "pending"
                if not args.dry_run:
                    if same_out_dir and existing.get("output_stem"):
                        out_stem = str(existing["output_stem"])
                    else:
                        out_stem = _book_output_stem(pdf, folder_root, used_stems, digest)
                    new_status = "running" if (prev_status == "running" and same_out_dir) else "pending"
                    updated_doc = {
                        **existing,
                        **split_meta,
                        "doc_key": doc_key,
                        "source": str(effective_pdf),
                        "source_basename": pdf.name,
                        "source_sha256": digest,
                        "source_bytes": size_b,
                        "source_mtime_ns": mtime_ns,
                        "source_pages": pages,
                        "output_dir": str(output_dir),
                        "output_stem": out_stem,
                        "status": new_status,
                        "updated_at": time.time(),
                    }
                    updated_doc["triage"] = triage_info
                    if not same_out_dir:
                        updated_doc.pop("final_output", None)
                        updated_doc.pop("final_md", None)
                        updated_doc.pop("final_v1", None)
                        if prev_status == "complete":
                            updated_doc.pop("parts", None)
                    if args.retry_failed and prev_status == "failed":
                        updated_doc.pop("error", None)
                        prev_parts = updated_doc.get("parts")
                        if isinstance(prev_parts, list) and prev_parts:
                            preserved_parts: list[dict[str, Any]] = []
                            for p in prev_parts:
                                if not isinstance(p, dict):
                                    continue
                                p_copy = dict(p)
                                out_j = p_copy.get("output_json")
                                if p_copy.get("status") == "complete" and out_j and Path(str(out_j)).is_file():
                                    preserved_parts.append(p_copy)
                                else:
                                    p_copy["status"] = "pending"
                                    p_copy["output_json"] = None
                                    preserved_parts.append(p_copy)
                                    p_idx_i = int(p_copy.get("part_index", 1))
                                    r_path = (
                                        state_root / "part-work" / doc_key / f"part-{p_idx_i:04d}" / "resume.json"
                                    )
                                    if r_path.is_file():
                                        res_data = _load_part_resume(r_path, int(p_copy.get("page_count", 0)))
                                        esc = {int(x) for x in res_data.get("escalated_pages", [])}
                                        for pid_s in (res_data.get("page_attempts") or {}).keys():
                                            if pid_s not in (res_data.get("pages") or {}):
                                                esc.add(int(pid_s))
                                        res_data["escalated_pages"] = sorted(esc)
                                        res_data["page_attempts"] = {}
                                        write_json_atomic(r_path, res_data)
                            if preserved_parts:
                                updated_doc["parts"] = preserved_parts
                            else:
                                updated_doc.pop("parts", None)
                        else:
                            updated_doc.pop("parts", None)
                    docs_map[doc_key] = updated_doc
            plan_items.append({
                "doc_key": doc_key,
                "file": str(pdf),
                "pages": pages,
                "mb": round(size_b / 1048576, 1),
                "parts": n_parts,
                "status": st_label,
                "needs_local_staging": _is_fuse_or_network_path(pdf),
            })

        if not args.dry_run:
            output_dir.mkdir(parents=True, exist_ok=True)
            state["source_target"] = str(target.resolve())
            state["output_dir"] = str(output_dir)
            state["state_root"] = str(state_root)
            state["order_keys"] = order_keys
            state["options"] = {
                "max_pages_per_part": args.max_pages_per_part,
                "export_v1": bool(args.export_v1),
                "all_neon": bool(args.all_neon),
                "soft_policy": args.soft_policy,
                "stage_local": bool(args.stage_local),
            }
            state["runner_status"] = "ready"
            _save_state(state_path, state)

        return {
            "mode": "dry-run" if args.dry_run else "planned",
            "state_root": str(state_root),
            "output_dir": str(output_dir),
            "total_books": len(pdfs),
            "already_complete": already_complete,
            "pending_books": len(pdfs) - already_complete - unreadable - skipped_failed,
            "failed_books": skipped_failed,
            "unreadable_books": unreadable,
            "pending_pages": pending_pages,
            "max_pages_per_part": args.max_pages_per_part,
            "books": plan_items,
        }

    if args.dry_run:
        summary = _run_plan()
    else:
        state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_path = state_root / ".batch.lock"
        with lock_path.open("a+") as lk:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
            try:
                summary = _run_plan()
            finally:
                fcntl.flock(lk.fileno(), fcntl.LOCK_UN)

    _emit_json(summary, args.json_out)
    return 0


def cmd_repair(args: argparse.Namespace) -> int:
    """Audit an existing broken JSON against its source PDF and queue ONLY defective pages."""
    import fitz

    try:
        source_pdf = Path(args.file).expanduser().resolve(strict=True)
        if not source_pdf.is_file() or source_pdf.suffix.lower() != ".pdf":
            raise ValueError(f"not a PDF file: {args.file}")
        json_paths, default_target = resolve_existing_json_inputs(args.existing_json)
    except Exception as exc:
        _emit_json({"error": str(exc)}, args.json_out)
        return 1

    overwrite_target = (
        Path(args.overwrite_target).expanduser().resolve(strict=False)
        if args.overwrite_target
        else default_target.expanduser().resolve(strict=False)
    )
    state_root = Path(args.state_root).expanduser().resolve()
    try:
        _check_non_overlapping(state_root, overwrite_target.parent)
    except ValueError as exc:
        _emit_json({"error": str(exc)}, args.json_out)
        return 1
    ro_err = _check_writable_output_dir(overwrite_target.parent)
    if ro_err:
        _emit_json({"error": ro_err}, args.json_out)
        return 1

    # A book converted from split spreads has more pages than its source PDF; compare it with the same split.
    needs_split = sum(output_page_count(p) for p in json_paths) > inspect_pdf_page_count(source_pdf)

    if args.dry_run:
        with tempfile.TemporaryDirectory(prefix="pdf-repair-dry-") as tmp:
            audit_pdf = _presplit_source(source_pdf, Path(tmp), "dry-run")[0] if needs_split else source_pdf
            pdf_doc = fitz.open(audit_pdf)
            try:
                total_pages = int(pdf_doc.page_count)
                existing_by_pid = load_existing_pages(json_paths, total_pages, pdf_doc)
                audit = audit_existing_pages(existing_by_pid, pdf_doc, total_pages)
            finally:
                pdf_doc.close()
        defects_1b = sorted(audit["defects_by_page_1based"].keys())
        sample = [
            {"page": p1, "reason": audit["defects_by_page_1based"][p1]}
            for p1 in defects_1b[:25]
        ]
        _emit_json({
            "mode": "repair-dry-run",
            "source": str(source_pdf),
            "existing_json": [str(p) for p in json_paths],
            "overwrite_target": str(overwrite_target),
            "total_pages": total_pages,
            "salvaged_pages": len(audit["salvaged_pids"]),
            "defective_pages_count": len(audit["defective_pids"]),
            "defective_pages_1based": defects_1b,
            "defect_counts": audit["defect_counts"],
            "defects_sample": sample,
            "already_healthy": len(audit["defective_pids"]) == 0,
        }, args.json_out)
        return 0

    state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = state_root / ".batch.lock"
    state_path = state_root / STATE_FILENAME

    with lock_path.open("a+") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        try:
            st = source_pdf.stat()
            size_b, mtime_ns = int(st.st_size), int(st.st_mtime_ns)
            if args.stage_local or _is_fuse_or_network_path(source_pdf):
                stage_dir = state_root / "stage"
                stage_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                staged_tmp = stage_dir / f".repair-stage-{os.getpid()}.pdf"
                try:
                    create_source_snapshot(source_pdf, staged_tmp)
                    digest = sha256_file(staged_tmp)
                    doc_key = f"{safe_slug(source_pdf.stem, 32)}-{digest[:12]}"
                    work_source = stage_dir / f"{doc_key}.pdf"
                    os.replace(staged_tmp, work_source)
                finally:
                    staged_tmp.unlink(missing_ok=True)
            else:
                digest = sha256_file(source_pdf)
                doc_key = f"{safe_slug(source_pdf.stem, 32)}-{digest[:12]}"
                work_source = source_pdf

            split_meta: dict[str, Any] = {}
            if needs_split:
                work_source, split_meta = _presplit_source(work_source, state_root, doc_key)
                split_meta.pop("new_pages", None)
                if split_meta:
                    split_meta["orig_source"] = str(source_pdf)

            pdf_doc = fitz.open(work_source)
            try:
                total_pages = int(pdf_doc.page_count)
                existing_by_pid = load_existing_pages(json_paths, total_pages, pdf_doc)
                audit = audit_existing_pages(existing_by_pid, pdf_doc, total_pages)
            finally:
                pdf_doc.close()

            salvaged_set = set(audit["salvaged_pids"])
            defective_set = set(audit["defective_pids"])

            parts = split_pdf_lossless(
                work_source,
                state_root / "split-work" / doc_key,
                max_pages_per_part=args.max_pages_per_part,
            )
            part_work_doc = state_root / "part-work" / doc_key
            if part_work_doc.exists() and not part_work_doc.is_symlink():
                shutil.rmtree(part_work_doc, ignore_errors=True)

            for part in parts:
                p_idx = int(part["part_index"])
                p_offset = int(part["page_offset"])
                p_count = int(part["page_count"])
                part["status"] = "pending"
                part["output_json"] = None

                part_dir = part_work_doc / f"part-{p_idx:04d}"
                pages_dir = part_dir / "pages"
                scaf_dir = part_dir / "scaffolds"
                pages_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                scaf_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

                resume: dict[str, Any] = {
                    "version": 2,
                    "page_count": p_count,
                    "pages": {},
                    "escalated_pages": [],
                    "page_attempts": {},
                }
                for local_pid in range(p_count):
                    global_pid = p_offset + local_pid
                    if global_pid in salvaged_set:
                        body_md, synth_scaf = rehydrate_salvaged_page(existing_by_pid[global_pid], local_pid)
                        salvage_sha = hashlib.sha256(body_md.encode("utf-8")).hexdigest()
                        salvage_ref = str(
                            (part_dir / "salvaged-ref" / f"page_{local_pid}.png").resolve(strict=False)
                        )
                        full_md = f"<!-- VISION_SOURCE: {salvage_ref} sha256={salvage_sha} -->\n{body_md}"
                        _write_text_atomic(pages_dir / f"page_{local_pid}.md", full_md)
                        binding: dict[str, Any] = {
                            "page_id": local_pid,
                            "source_page": local_pid + 1,
                            "png_name": f"page_{local_pid}.png",
                            "png_path": salvage_ref,
                            "png_sha256": salvage_sha,
                        }
                        if synth_scaf is not None:
                            scaf_path = scaf_dir / f"page_{local_pid}.scaffold.json"
                            write_scaffold_json(synth_scaf, scaf_path)
                            binding["scaffold_path"] = str(scaf_path.resolve())
                        resume["pages"][str(local_pid)] = {
                            "status": "complete",
                            "role": "salvaged",
                            "model_used": "salvaged-existing",
                            "binding": binding,
                            "markdown_sha256": hashlib.sha256(full_md.encode("utf-8")).hexdigest(),
                        }
                    elif global_pid in defective_set:
                        resume["escalated_pages"].append(local_pid)

                write_json_atomic(part_dir / "resume.json", resume)

            state = _load_state(state_path)
            overwrite_target.parent.mkdir(parents=True, exist_ok=True)
            defects_1b = sorted(audit["defects_by_page_1based"].keys())
            state["source_target"] = str(source_pdf)
            state["output_dir"] = str(overwrite_target.parent)
            state["state_root"] = str(state_root)
            state["order_keys"] = [doc_key]
            state["options"] = {
                "max_pages_per_part": args.max_pages_per_part,
                "export_v1": bool(args.export_v1),
                "all_neon": True,
                "soft_policy": args.soft_policy,
                "stage_local": bool(args.stage_local),
            }
            state["documents"][doc_key] = {
                **split_meta,
                "doc_key": doc_key,
                "source": str(work_source if split_meta else source_pdf),
                "source_basename": source_pdf.name,
                "source_sha256": digest,
                "source_bytes": size_b,
                "source_mtime_ns": mtime_ns,
                "source_pages": total_pages,
                "output_dir": str(overwrite_target.parent),
                "output_stem": overwrite_target.stem,
                "overwrite_target": str(overwrite_target),
                "repair_mode": True,
                "repair_summary": {
                    "salvaged_pages": len(audit["salvaged_pids"]),
                    "defective_pages": len(audit["defective_pids"]),
                    "defect_counts": audit["defect_counts"],
                },
                "parts": parts,
                "status": "pending",
                "updated_at": time.time(),
            }
            state["runner_status"] = "ready"
            _save_state(state_path, state)

            _emit_json({
                "mode": "repair-planned",
                "doc_key": doc_key,
                "state_root": str(state_root),
                "source": str(source_pdf),
                "existing_json": [str(p) for p in json_paths],
                "overwrite_target": str(overwrite_target),
                "total_pages": total_pages,
                "parts": len(parts),
                "salvaged_pages": len(audit["salvaged_pids"]),
                "defective_pages_count": len(audit["defective_pids"]),
                "defective_pages_1based": defects_1b,
                "defect_counts": audit["defect_counts"],
            }, args.json_out)
            return 0
        finally:
            fcntl.flock(lk.fileno(), fcntl.LOCK_UN)


def _load_part_resume(resume_path: Path, part_pages: int) -> dict[str, Any]:
    if resume_path.is_file():
        data = json.loads(resume_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("pages"), dict):
            data.setdefault("escalated_pages", [])
            data.setdefault("page_attempts", {})
            return data
    return {
        "version": 2,
        "page_count": part_pages,
        "pages": {},
        "escalated_pages": [],
        "page_attempts": {},
    }


def _tier1_usable(triage: dict[str, Any], *, lang_given: bool = False) -> bool:
    """Tier 1 needs its runtime and a known language: the wrong OCR model returns plausible garbage."""
    from lib import local_tier_runner

    return local_tier_runner.LLAMA_SERVER_BIN.is_file() and (lang_given or bool(triage.get("lang_known")))


def cmd_local_pass(args: argparse.Namespace) -> int:
    """Run Tier-0 (PyMuPDF Native) + Tier-1 (Local Dual-Xiaomi Q8_0) pre-promotion with 0% Gemini quota."""
    from lib import local_tier_runner

    pdf_path = Path(args.file).expanduser().resolve()
    out_dir = Path(args.output_dir).expanduser().resolve()
    state_root = Path(args.state_root).expanduser().resolve()
    triage = pdf_preprocessors.triage_pdf(pdf_path, filename_hint=pdf_path.name)
    enable_t1 = (not args.tier0_only) and _tier1_usable(triage, lang_given=bool(args.lang))
    res = local_tier_runner.run_local_pass(
        pdf_path,
        out_dir,
        state_root,
        dominant_lang=str(args.lang or triage.get("dominant_lang") or "zh"),
        is_handwritten=bool(triage.get("is_handwritten")),
        max_local_pages=int(args.max_local_pages),
        enable_tier1=enable_t1,
        max_pages_per_part=int(args.max_pages_per_part),
    )
    res["triage"] = triage
    res["tier1_enabled"] = enable_t1
    _emit_json(res, args.json_out, indent=None)
    return 0


def cmd_next_slice(args: argparse.Namespace) -> int:
    try:
        import fitz  # type: ignore[import-not-found]
    except ImportError:
        fitz = None

    state_root = Path(args.state_root).expanduser().resolve()
    state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = state_root / ".batch.lock"
    state_path = state_root / STATE_FILENAME

    # v4.2 automatic lock-safe local pre-promotion BEFORE acquiring next-slice's .batch.lock
    if not getattr(args, "no_local_ocr", False) and os.environ.get("PDF_HYBRID_LOCAL", "1") != "0":
        try:
            pre_state = _load_state(state_path)
            pre_docs = pre_state.get("documents") or {}
            for dk in pre_state.get("order_keys") or list(pre_docs.keys()):
                ent = pre_docs.get(dk)
                if isinstance(ent, dict) and ent.get("status") in {"pending", "running"}:
                    if not ent.get("local_pass_done") and not ent.get("repair_mode"):
                        from lib import local_tier_runner
                        triage = ent.get("triage") or {}
                        enable_t1 = _tier1_usable(triage)
                        cap = int(os.environ.get("PDF_NEXT_SLICE_LOCAL_CAP", "0"))
                        local_tier_runner.run_local_pass(
                            Path(str(ent["source"])),
                            Path(str(ent.get("output_dir") or pre_state.get("output_dir") or ".")),
                            state_root,
                            dominant_lang=str(triage.get("dominant_lang") or "zh"),
                            is_handwritten=bool(triage.get("is_handwritten")),
                            max_local_pages=cap,
                            enable_tier1=enable_t1,
                            max_pages_per_part=int((pre_state.get("options") or {}).get("max_pages_per_part") or DEFAULT_MAX_PAGES_PER_PART),
                            skip_plan=True,
                            target_doc_key=dk,
                        )
                    break
        except Exception as exc:
            # Tier 2 can still do every page, so the book goes on without the local pass.
            print(f"WARN local pass stopped, remaining pages go to Tier 2: {exc}", file=sys.stderr)

    with lock_path.open("a+") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        try:
            state = _load_state(state_path)
            # Always sweep any stale active-slice before creating a new one (O(1) disk guarantee)
            active_slice = state_root / "active-slice"
            if active_slice.exists() and not active_slice.is_symlink():
                shutil.rmtree(active_slice, ignore_errors=True)

            if args.max_pages > 0 and args.pages_done_this_run >= args.max_pages:
                state["runner_status"] = "paused_limit"
                _save_state(state_path, state)
                _emit_json({"status": "limit_reached", "reason": f"max_pages={args.max_pages}", "temp_bytes": _temp_bytes(state_root)}, args.json_out, indent=None)
                return 0
            if args.max_books > 0 and args.books_done_this_run >= args.max_books:
                state["runner_status"] = "paused_limit"
                _save_state(state_path, state)
                _emit_json({"status": "limit_reached", "reason": f"max_books={args.max_books}", "temp_bytes": _temp_bytes(state_root)}, args.json_out, indent=None)
                return 0

            free_disk = shutil.disk_usage(state_root).free
            if free_disk < RECOVERY_RESERVE_BYTES:
                state["runner_status"] = "error"
                state["last_error"] = f"insufficient disk space ({free_disk // 1024**3} GiB free)"
                _save_state(state_path, state)
                _emit_json({"status": "error", "error": state["last_error"]}, args.json_out, indent=None)
                return 1

            opts = state.get("options") or {}
            max_pages_part = int(opts.get("max_pages_per_part") or DEFAULT_MAX_PAGES_PER_PART)
            all_neon = bool(args.all_neon or opts.get("all_neon", False))
            stage_local = bool(opts.get("stage_local", False))
            soft_policy = str(opts.get("soft_policy") or "allow-with-warning")
            export_v1 = bool(opts.get("export_v1", False))
            docs = state["documents"]

            # Iterative loop inside the single lock eliminates any re-entrant flock deadlock
            # and seamlessly recovers interrupted part merges / book stitches.
            while True:
                chosen_key: str | None = None
                for dk in state.get("order_keys") or list(docs.keys()):
                    entry = docs.get(dk)
                    if not isinstance(entry, dict):
                        continue
                    if entry.get("status") in {"pending", "running"}:
                        chosen_key = dk
                        break

                if chosen_key is None:
                    active_docs = _active_docs(state)
                    failed_n = sum(1 for d in active_docs if d.get("status") == "failed")
                    state["runner_status"] = "complete_with_failures" if failed_n else "complete"
                    _save_state(state_path, state)
                    _emit_json({"status": "done", "failed_books": failed_n, "temp_bytes": _temp_bytes(state_root)}, args.json_out, indent=None)
                    return 0

                entry = docs[chosen_key]
                src_pdf = Path(entry["source"])
                entry_out_raw = entry.get("output_dir") or state.get("output_dir")
                entry_out_dir = Path(str(entry_out_raw)) if entry_out_raw else None
                if _verified_book_complete(
                    entry, entry["source_sha256"], int(entry["source_pages"]), output_dir=entry_out_dir
                ):
                    entry["status"] = "complete"
                    _cleanup_book_temps(state_root, chosen_key)
                    _save_state(state_path, state)
                    continue

                try:
                    work_source = _stage_source_if_needed(src_pdf, state_root / "stage", chosen_key, force_stage=stage_local)
                    parts = entry.get("parts")
                    need_resplit = (not parts) or any(
                        p.get("status") != "complete" and not Path(str(p.get("path") or "")).is_file()
                        for p in parts
                    )
                    if need_resplit:
                        fresh_parts = split_pdf_lossless(
                            work_source,
                            state_root / "split-work" / chosen_key,
                            max_pages_per_part=max_pages_part,
                        )
                        old_by_idx = {
                            int(p["part_index"]): p
                            for p in (parts or [])
                            if isinstance(p, dict) and "part_index" in p
                        }
                        merged_parts: list[dict[str, Any]] = []
                        for fp in fresh_parts:
                            old_p = old_by_idx.get(int(fp["part_index"]))
                            if (
                                old_p
                                and old_p.get("status") == "complete"
                                and old_p.get("output_json")
                                and Path(str(old_p["output_json"])).is_file()
                            ):
                                fp["status"] = "complete"
                                fp["output_json"] = old_p["output_json"]
                                fp["pages_present"] = old_p.get("pages_present")
                                if old_p.get("sha256"):
                                    fp["sha256"] = old_p["sha256"]
                                if Path(fp["path"]).resolve() != work_source.resolve():
                                    Path(fp["path"]).unlink(missing_ok=True)
                            else:
                                fp["status"] = "pending"
                                fp["output_json"] = None
                            merged_parts.append(fp)
                        entry["parts"] = merged_parts
                except Exception as exc:
                    entry["status"] = "failed"
                    entry["error"] = f"prepare/split failed: {exc}"[:300]
                    _cleanup_failed_book_binaries(state_root, chosen_key)
                    _save_state(state_path, state)
                    _emit_json({"status": "book_failed", "doc_key": chosen_key, "error": entry["error"]}, args.json_out, indent=None)
                    return 0

                entry["status"] = "running"
                state["runner_status"] = "running"
                state["current_doc_key"] = chosen_key

                # Find first unfinished part; auto-stitch if all parts completed before a crash.
                active_part = next((p for p in entry["parts"] if p.get("status") != "complete"), None)
                if active_part is None:
                    ok_b, _, _, err_b = _finalize_book(
                        state_root, state, entry, soft_policy=soft_policy, export_v1=export_v1
                    )
                    _save_state(state_path, state)
                    if not ok_b:
                        _emit_json({"status": "book_failed", "doc_key": chosen_key, "error": err_b}, args.json_out, indent=None)
                        return 0
                    continue

                p_idx = int(active_part["part_index"])
                p_count = int(active_part["page_count"])
                part_pdf = Path(active_part["path"])
                part_dir = state_root / "part-work" / chosen_key / f"part-{p_idx:04d}"
                part_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                resume_path = part_dir / "resume.json"
                resume = _load_part_resume(resume_path, p_count)

                completed_ids = {int(k) for k in resume["pages"].keys()}
                escalated_ids = {int(k) for k in resume.get("escalated_pages", [])}
                pending_ids = [i for i in range(p_count) if i not in completed_ids]
                if not pending_ids:
                    # Crash recovery: all pages of this part were already saved, finish merge now.
                    ok_p, err_p = _finalize_part(
                        state_root, entry, active_part, resume, soft_policy=soft_policy
                    )
                    if not ok_p:
                        entry["status"] = "failed"
                        entry["error"] = err_p
                        _cleanup_failed_book_binaries(state_root, chosen_key)
                        _save_state(state_path, state)
                        _emit_json({"status": "book_failed", "doc_key": chosen_key, "error": err_p}, args.json_out, indent=None)
                        return 0
                    if all(p.get("status") == "complete" for p in entry["parts"]):
                        ok_b, _, _, err_b = _finalize_book(
                            state_root, state, entry, soft_policy=soft_policy, export_v1=export_v1
                        )
                        _save_state(state_path, state)
                        if not ok_b:
                            _emit_json({"status": "book_failed", "doc_key": chosen_key, "error": err_b}, args.json_out, indent=None)
                            return 0
                    else:
                        _save_state(state_path, state)
                    continue
                break

            # Bounded lookahead window (max 4 pages) so startup is instant & peak RAM stays tiny
            window_cap = max(args.fast_slice_size, args.heavy_slice_size)
            if args.max_pages > 0:
                rem_budget = max(1, args.max_pages - args.pages_done_this_run)
                window_cap = min(window_cap, rem_budget)
            window_ids = pending_ids[:window_cap]

            png_dir = active_slice / "png"
            md_dir = active_slice / "md"
            scaf_dir = active_slice / "scaffolds"
            for d in (png_dir, md_dir, scaf_dir):
                d.mkdir(mode=0o700, parents=True, exist_ok=True)

            rendered_by_id: dict[int, dict[str, Any]] = {}
            scaffolds_by_id: dict[int, dict[str, Any]] = {}
            routes: list[dict[str, Any]] = []

            doc = fitz.open(part_pdf) if fitz is not None else None
            try:
                for pid in window_ids:
                    is_esc = pid in escalated_ids
                    use_150 = (doc is not None) and (not all_neon) and (not is_esc) and _is_likely_clean_digital_page(doc, pid)
                    dpi = DIGITAL_FAST_DPI if use_150 else STANDARD_DPI
                    png_path = png_dir / f"page_{pid}.png"
                    item = _render_single_page_png(doc, pid, png_path, dpi, pdf_path=part_pdf)
                    scaf = _safe_analyze_page(png_path, page_id=pid, pdf_path=part_pdf, pdf_doc=doc)
                    route = classify_page_scaffold(scaf, force_heavy=all_neon, escalated=is_esc)
                    # If a 150-DPI fast-path assumption turned out complex, re-render at 250 DPI for crisp detail!
                    if use_150 and route["role"] == ROLE_HEAVY:
                        item = _render_single_page_png(doc, pid, png_path, STANDARD_DPI, pdf_path=part_pdf)
                        scaf = _safe_analyze_page(png_path, page_id=pid, pdf_path=part_pdf, pdf_doc=doc)
                    route["recommended_dpi"] = int(item["dpi"])
                    scaf_path = scaf_dir / f"page_{pid}.scaffold.json"
                    write_scaffold_json(scaf, scaf_path)
                    item["scaffold_path"] = str(scaf_path.resolve())
                    rendered_by_id[pid] = item
                    scaffolds_by_id[pid] = scaf
                    routes.append(route)
            finally:
                if doc is not None:
                    doc.close()

            # Take ONLY the first homogeneous slice and delete any unchosen lookahead PNGs/scaffolds right away!
            grouped = group_homogeneous_slices(
                routes, fast_slice_size=args.fast_slice_size, heavy_slice_size=args.heavy_slice_size
            )
            chosen_slice = grouped[0]
            chosen_pids = [int(pid) for pid in chosen_slice["page_ids"]]
            for pid in window_ids:
                if pid not in chosen_pids:
                    Path(rendered_by_id[pid]["png_path"]).unlink(missing_ok=True)
                    Path(rendered_by_id[pid]["scaffold_path"]).unlink(missing_ok=True)

            slice_rendered = [rendered_by_id[pid] for pid in chosen_pids]
            slice_scaffolds = [scaffolds_by_id[pid] for pid in chosen_pids]
            source_pages = [pid + 1 for pid in chosen_pids]
            slice_id = f"slice-{min(source_pages):05d}-{max(source_pages):05d}"

            render_manifest_path = active_slice / "render_manifest.json"
            write_json_atomic(render_manifest_path, {
                "slice_id": slice_id,
                "rendered_pages": slice_rendered,
                "role": chosen_slice["role"],
                "recommended_dpi": chosen_slice["recommended_dpi"],
            })

            if len(entry["parts"]) == 1:
                part_sha = str(entry["source_sha256"])
            else:
                part_sha = str(active_part.get("sha256") or "")
                if not part_sha:
                    part_sha = sha256_file(part_pdf)
                    active_part["sha256"] = part_sha
            native_manifest_path = active_slice / "native_manifest.json"
            write_json_atomic(native_manifest_path, {
                "version": 1,
                "pipeline_version": PIPELINE_VERSION,
                "pdf_vision_only": True,
                "source_basename": part_pdf.name,
                "source_sha256": part_sha,
                "page_count": p_count,
                "pages": source_pages,
                "rendered_pages": slice_rendered,
                "md_dir": str(md_dir.resolve()),
                "scaffold_dir": str(scaf_dir.resolve()),
                "slices": [{
                    "slice_id": slice_id,
                    "source_pages": source_pages,
                    "render_manifest": str(render_manifest_path.resolve()),
                    "rendered_pages": slice_rendered,
                }],
            })

            prompt_path = active_slice / "prompt.txt"
            prompt_text = _build_slice_prompt(
                slice_id, source_pages, png_dir, md_dir, render_manifest_path, slice_scaffolds,
                part_dir=part_dir, page_ids=chosen_pids,
            )
            _write_text_atomic(prompt_path, prompt_text)

            job_desc = {
                "status": "slice",
                "doc_key": chosen_key,
                "book_name": entry["source_basename"],
                "part_index": p_idx,
                "total_parts": len(entry["parts"]),
                "part_page_count": p_count,
                "part_completed_before": len(completed_ids),
                "slice_id": slice_id,
                "role": chosen_slice["role"],
                "heavy_attempt": max((int((resume.get("page_attempts") or {}).get(str(pid), 0)) for pid in chosen_pids), default=0),
                "reasons": chosen_slice["reasons"],
                "recommended_dpi": chosen_slice["recommended_dpi"],
                "page_ids": chosen_pids,
                "source_pages": source_pages,
                "slice_dir": str(active_slice.resolve()),
                "md_dir": str(md_dir.resolve()),
                "prompt_path": str(prompt_path.resolve()),
                "render_manifest": str(render_manifest_path.resolve()),
                "native_manifest": str(native_manifest_path.resolve()),
                "png_paths": [it["png_path"] for it in slice_rendered],
            }
            write_json_atomic(active_slice / "slice_job.json", job_desc)
            _save_state(state_path, state)
            _emit_json(job_desc, args.json_out)
            return 0
        finally:
            fcntl.flock(lk.fileno(), fcntl.LOCK_UN)


def cmd_commit_slice(args: argparse.Namespace) -> int:
    state_root = Path(args.state_root).expanduser().resolve()
    lock_path = state_root / ".batch.lock"
    state_path = state_root / STATE_FILENAME

    with lock_path.open("a+") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        try:
            state = _load_state(state_path)
            slice_dir = Path(args.slice_dir).expanduser().resolve() if args.slice_dir else (state_root / "active-slice")
            job_path = slice_dir / "slice_job.json"
            if not job_path.is_file():
                _emit_json({"error": f"missing slice_job.json under {slice_dir}"}, args.json_out, indent=None)
                return 1
            job = json.loads(job_path.read_text(encoding="utf-8"))
            doc_key = job["doc_key"]
            p_idx = int(job["part_index"])
            role = str(job["role"])
            page_ids = [int(pid) for pid in job["page_ids"]]
            entry = state["documents"][doc_key]
            active_part = next(p for p in entry["parts"] if int(p["part_index"]) == p_idx)
            p_count = int(active_part["page_count"])
            opts = state.get("options") or {}
            soft_policy = str(opts.get("soft_policy") or "allow-with-warning")
            export_v1 = bool(opts.get("export_v1", False))

            part_dir = state_root / "part-work" / doc_key / f"part-{p_idx:04d}"
            canonical_md = part_dir / "pages"
            canonical_scaf = part_dir / "scaffolds"
            canonical_md.mkdir(mode=0o700, parents=True, exist_ok=True)
            canonical_scaf.mkdir(mode=0o700, parents=True, exist_ok=True)
            resume_path = part_dir / "resume.json"
            resume = _load_part_resume(resume_path, p_count)

            # Run deterministic QA sweep on the slice
            qa_mod = _load_module("agy_cli_qa", "step2.75_qa_sweep.py")
            md_dir = Path(job["md_dir"])
            manifest_path = Path(job["native_manifest"])
            qa_report = qa_mod.run_qa(
                md_dir, manifest_path, slice_id=job["slice_id"], soft_policy=soft_policy
            )
            valid_hashes = qa_report.get("valid_page_hashes") or {}
            slice_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            bindings_by_id = {int(it["page_id"]): dict(it) for it in slice_manifest.get("rendered_pages", [])}

            promoted: list[int] = []
            escalated_now: list[int] = []
            failed_heavy: list[int] = []
            escalated_set = {int(x) for x in resume.get("escalated_pages", [])}
            page_attempts = dict(resume.get("page_attempts") or {})

            for pid in page_ids:
                pid_s = str(pid)
                md_file = md_dir / f"page_{pid}.md"
                if pid_s in valid_hashes and md_file.is_file():
                    md_text = md_file.read_text(encoding="utf-8")
                    _copy_atomic(md_file, canonical_md / f"page_{pid}.md")
                    binding = dict(bindings_by_id[pid])
                    scaf_src = binding.get("scaffold_path")
                    if scaf_src and Path(scaf_src).is_file():
                        scaf_dst = canonical_scaf / f"page_{pid}.scaffold.json"
                        png_src = Path(str(binding.get("png_path") or ""))
                        if "<table" in md_text.lower() and png_src.is_file():
                            scaf_obj = json.loads(Path(scaf_src).read_text(encoding="utf-8"))
                            scaf_obj = _enrich_scaffold_tables_from_png(md_text, scaf_obj, png_src)
                            write_scaffold_json(scaf_obj, scaf_dst)
                        else:
                            _copy_atomic(Path(scaf_src), scaf_dst)
                        binding["scaffold_path"] = str(scaf_dst.resolve())
                    resume["pages"][pid_s] = {
                        "status": "complete",
                        "role": role,
                        "model_used": args.model_used or role,
                        "binding": binding,
                        "markdown_sha256": valid_hashes[pid_s],
                    }
                    escalated_set.discard(pid)
                    promoted.append(pid)
                    stat_key = "pages_fast" if role == ROLE_FAST else "pages_heavy"
                    state["stats"][stat_key] = int(state["stats"].get(stat_key, 0)) + 1
                else:
                    if role == ROLE_FAST:
                        escalated_set.add(pid)
                        escalated_now.append(pid)
                        state["stats"]["qa_escalations"] = int(state["stats"].get("qa_escalations", 0)) + 1
                    else:
                        attempts = int(page_attempts.get(pid_s, 0)) + 1
                        page_attempts[pid_s] = attempts
                        failed_heavy.append(pid)

            resume["escalated_pages"] = sorted(escalated_set)
            resume["page_attempts"] = page_attempts
            write_json_atomic(resume_path, resume)

            # IMMEDIATE O(1) DISK CLEANUP: wipe active slice PNGs & scratch right now!
            if slice_dir.exists() and not slice_dir.is_symlink():
                shutil.rmtree(slice_dir, ignore_errors=True)

            # Check if any heavy page exceeded bounded retry cap -> isolate this book cleanly
            book_failed = False
            if any(int(page_attempts.get(str(pid), 0)) >= MAX_HEAVY_PAGE_RETRIES for pid in failed_heavy):
                entry["status"] = "failed"
                entry["error"] = f"part {p_idx} page(s) {failed_heavy} failed QA {MAX_HEAVY_PAGE_RETRIES} times on heavy_vision"
                _cleanup_failed_book_binaries(state_root, doc_key)
                _save_state(state_path, state)
                _emit_json({
                    "status": "book_failed",
                    "doc_key": doc_key,
                    "promoted_pages": promoted,
                    "failed_heavy": failed_heavy,
                    "error": entry["error"],
                    "temp_bytes": _temp_bytes(state_root),
                }, args.json_out)
                return 0

            part_complete = False
            book_complete = False
            final_output: str | None = None
            final_v1: str | None = None

            # Check part completion
            if len(resume["pages"]) == p_count:
                ok_p, err_p = _finalize_part(
                    state_root, entry, active_part, resume, soft_policy=soft_policy
                )
                if not ok_p:
                    entry["status"] = "failed"
                    entry["error"] = err_p
                    _cleanup_failed_book_binaries(state_root, doc_key)
                    _save_state(state_path, state)
                    _emit_json({"status": "book_failed", "doc_key": doc_key, "error": err_p, "temp_bytes": _temp_bytes(state_root)}, args.json_out, indent=None)
                    return 0
                part_complete = True

            # Check full book completion
            if part_complete and all(p.get("status") == "complete" for p in entry["parts"]):
                ok_b, final_output, final_v1, _ = _finalize_book(
                    state_root, state, entry, soft_policy=soft_policy, export_v1=export_v1
                )
                book_complete = ok_b
                book_failed = not ok_b

            _save_state(state_path, state)
            _emit_json({
                "status": "book_failed" if book_failed else "committed",
                "doc_key": doc_key,
                "promoted_pages": promoted,
                "escalated_to_heavy": escalated_now,
                "failed_heavy": failed_heavy,
                "part_complete": part_complete,
                "book_complete": book_complete,
                "final_output": final_output,
                "final_md": entry.get("final_md") if book_complete else None,
                "final_v1": final_v1,
                "schema_version": "ade_landing_ai_v2_structure" if book_complete else None,
                "temp_bytes": _temp_bytes(state_root),
            }, args.json_out)
            return 0
        finally:
            fcntl.flock(lk.fileno(), fcntl.LOCK_UN)


def cmd_pause_quota(args: argparse.Namespace) -> int:
    state_root = Path(args.state_root).expanduser().resolve()
    state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = state_root / ".batch.lock"
    state_path = state_root / STATE_FILENAME
    with lock_path.open("a+") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        try:
            state = _load_state(state_path)
            active_slice = state_root / "active-slice"
            if active_slice.exists() and not active_slice.is_symlink():
                shutil.rmtree(active_slice, ignore_errors=True)
            state["runner_status"] = "paused_quota"
            if args.reason:
                state["pause_reason"] = str(args.reason)[:400]
            _save_state(state_path, state)
            _emit_json({"status": "paused_quota", "temp_bytes": _temp_bytes(state_root)}, args.json_out, indent=None)
            return 0
        finally:
            fcntl.flock(lk.fileno(), fcntl.LOCK_UN)


def cmd_mark_failed(args: argparse.Namespace) -> int:
    state_root = Path(args.state_root).expanduser().resolve()
    lock_path = state_root / ".batch.lock"
    state_path = state_root / STATE_FILENAME
    with lock_path.open("a+") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        try:
            state = _load_state(state_path)
            entry = state["documents"].get(args.doc_key)
            if not entry:
                _emit_json({"error": f"unknown doc_key: {args.doc_key}"}, args.json_out, indent=None)
                return 1
            entry["status"] = "failed"
            entry["error"] = str(args.reason)[:400]
            entry["updated_at"] = time.time()
            active_slice = state_root / "active-slice"
            if active_slice.exists() and not active_slice.is_symlink():
                shutil.rmtree(active_slice, ignore_errors=True)
            if getattr(args, "purge", False):
                _cleanup_book_temps(state_root, args.doc_key)
            else:
                _cleanup_failed_book_binaries(state_root, args.doc_key)
            _save_state(state_path, state)
            _emit_json({"status": "marked_failed", "doc_key": args.doc_key, "temp_bytes": _temp_bytes(state_root)}, args.json_out, indent=None)
            return 0
        finally:
            fcntl.flock(lk.fileno(), fcntl.LOCK_UN)


def cmd_status(args: argparse.Namespace) -> int:
    state_root = Path(args.state_root).expanduser().resolve()
    state_path = state_root / STATE_FILENAME
    state = _load_state(state_path) if state_path.is_file() else {}
    docs = _active_docs(state)
    done = sum(1 for d in docs if d.get("status") == "complete")
    failed = sum(1 for d in docs if d.get("status") == "failed")
    running = sum(1 for d in docs if d.get("status") == "running")
    pending = sum(1 for d in docs if d.get("status") == "pending")
    total = len(docs)
    r_status = state.get("runner_status", "idle")
    t_bytes = _temp_bytes(state_root)
    stats = state.get("stats") or {"pages_fast": 0, "pages_heavy": 0, "qa_escalations": 0}

    if not state:
        health = "IDLE — no batch state recorded yet"
    elif total > 0 and done == total and failed == 0:
        health = f"DONE — all {done}/{total} books complete"
    elif r_status == "paused_limit":
        health = f"PAUSED_LIMIT — {done}/{total} done, {pending + running} remaining (re-run same command to continue)"
    elif r_status == "paused_quota":
        health = f"PAUSED_QUOTA — {done}/{total} done, {pending + running} remaining (re-run after agy quota reset)"
    elif total > 0 and (done + failed) == total and failed > 0:
        health = f"DONE_WITH_FAILURES — {done}/{total} done, {failed} failed isolated"
    elif running > 0:
        health = f"IN_PROGRESS — {done}/{total} done, {running} active, {pending} pending"
    else:
        health = f"READY — {done}/{total} done, {pending} pending, {failed} failed"

    payload = {
        "time_vn": _now_vn(),
        "state_root": str(state_root),
        "runner_status": r_status,
        "books": {"total": total, "complete": done, "running": running, "pending": pending, "failed": failed},
        "stats": stats,
        "temp_bytes": t_bytes,
        "temp_mb": round(t_bytes / 1048576, 2),
        "failed_books": [
            {"file": d.get("source_basename"), "error": d.get("error")}
            for d in docs if d.get("status") == "failed"
        ][:10],
        "health": health,
    }
    if args.json:
        _emit_json(payload, args.json_out)
    else:
        if args.json_out is not None:
            _emit_json(payload, args.json_out, print_stdout=False)
        print(f"=== PDF-CONVERT AGY-NATIVE STATUS ({payload['time_vn']}) ===")
        print(f"state_root: {state_root}")
        print(f"books:      {done} done | {running} active | {pending} pending | {failed} failed (total {total})")
        print(f"routing:    {stats.get('pages_fast', 0)} fast_vision | {stats.get('pages_heavy', 0)} heavy_vision | {stats.get('qa_escalations', 0)} QA escalations")
        print(f"temp_disk:  {payload['temp_mb']:.2f} MB ({t_bytes} bytes)")
        if payload["failed_books"]:
            print("failed:     " + "; ".join(f"{fb['file']} ({fb['error']})" for fb in payload["failed_books"][:5]))
        print(f"HEALTH: {health}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Deterministic O(1) RAM/disk batch CLI for agy-native /pdf-convert")
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="Discover books, isolate corrupt PDFs, and initialize/inspect batch state")
    src_grp = p_plan.add_mutually_exclusive_group(required=True)
    src_grp.add_argument("--folder", type=Path)
    src_grp.add_argument("--file", type=Path)
    p_plan.add_argument("--output-dir", required=True, type=Path)
    p_plan.add_argument("--state-root", default=DEFAULT_STATE_ROOT)
    p_plan.add_argument("--max-pages-per-part", type=int, default=DEFAULT_MAX_PAGES_PER_PART)
    p_plan.add_argument("--order", choices=("size-asc", "name"), default="size-asc")
    p_plan.add_argument("--recursive", action="store_true")
    p_plan.add_argument("--export-v1", action="store_true", help="Also emit legacy Gen1 flat <book>.ade_v1.json (default <book>.json is LandingAI Gen2)")
    p_plan.add_argument("--export-v2", action="store_true", help=argparse.SUPPRESS)
    p_plan.add_argument("--all-neon", action="store_true")
    p_plan.add_argument("--allow-fast-routing", action="store_true", help="Opt-in fast_vision routing on simple digital text pages")
    p_plan.add_argument("--no-presplit", action="store_true", help="Disable automatic 2-up spread splitting during plan")
    p_plan.add_argument("--soft-policy", choices=("allow-with-warning", "reject"), default="allow-with-warning")
    p_plan.add_argument("--retry-failed", action="store_true")
    p_plan.add_argument("--stage-local", action="store_true")
    p_plan.add_argument("--dry-run", action="store_true")
    p_plan.add_argument("--json-out", type=Path, default=None)

    p_repair = sub.add_parser("repair", help="Audit an existing JSON against its PDF, salvage healthy pages, and queue ONLY defective pages")
    p_repair.add_argument("--file", required=True, type=Path)
    p_repair.add_argument("--existing-json", required=True, type=Path, nargs="+")
    p_repair.add_argument("--overwrite-target", type=Path, default=None)
    p_repair.add_argument("--state-root", default=DEFAULT_STATE_ROOT)
    p_repair.add_argument("--max-pages-per-part", type=int, default=DEFAULT_MAX_PAGES_PER_PART)
    p_repair.add_argument("--export-v1", action="store_true")
    p_repair.add_argument("--soft-policy", choices=("allow-with-warning", "reject"), default="allow-with-warning")
    p_repair.add_argument("--stage-local", action="store_true")
    p_repair.add_argument("--dry-run", action="store_true")
    p_repair.add_argument("--json-out", type=Path, default=None)

    p_next = sub.add_parser("next-slice", help="Render & CV-route the next single homogeneous slice (1-4 pages)")
    p_next.add_argument("--state-root", default=DEFAULT_STATE_ROOT)
    p_next.add_argument("--all-neon", action="store_true")
    p_next.add_argument("--allow-fast-routing", action="store_true")
    p_next.add_argument("--no-local-ocr", action="store_true", help="Skip automatic Tier-0/Tier-1 local pre-promotion before slice dispatch")
    p_next.add_argument("--max-pages", type=int, default=0)
    p_next.add_argument("--max-books", type=int, default=0)
    p_next.add_argument("--pages-done-this-run", type=int, default=0)
    p_next.add_argument("--books-done-this-run", type=int, default=0)
    p_next.add_argument("--fast-slice-size", type=int, default=DEFAULT_FAST_SLICE_SIZE)
    p_next.add_argument("--heavy-slice-size", type=int, default=DEFAULT_HEAVY_SLICE_SIZE)
    p_next.add_argument("--json-out", type=Path, default=None)

    p_commit = sub.add_parser("commit-slice", help="QA-check, promote valid pages, escalate failures, delete PNGs, and stitch completed books")
    p_commit.add_argument("--state-root", default=DEFAULT_STATE_ROOT)
    p_commit.add_argument("--slice-dir", default=None)
    p_commit.add_argument("--model-used", default=None)
    p_commit.add_argument("--json-out", type=Path, default=None)

    p_pause = sub.add_parser("pause-quota", help="Cleanly pause batch on quota exhaustion and wipe active-slice PNGs")
    p_pause.add_argument("--state-root", default=DEFAULT_STATE_ROOT)
    p_pause.add_argument("--reason", default=None)
    p_pause.add_argument("--json-out", type=Path, default=None)

    p_fail = sub.add_parser("mark-failed", help="Isolate an unrecoverable book failure and wipe binary temps (preserves part-work unless --purge)")
    p_fail.add_argument("--state-root", default=DEFAULT_STATE_ROOT)
    p_fail.add_argument("--doc-key", required=True)
    p_fail.add_argument("--reason", required=True)
    p_fail.add_argument("--purge", action="store_true", help="Also delete preserved part-work progress for this book")
    p_fail.add_argument("--json-out", type=Path, default=None)

    p_local = sub.add_parser("local-pass", help="Run Tier-0 PyMuPDF + Tier-1 Local Dual-Xiaomi OCR pre-promotion (0% cloud quota)")
    p_local.add_argument("--file", required=True, type=Path)
    p_local.add_argument("--output-dir", required=True, type=Path)
    p_local.add_argument("--state-root", default=DEFAULT_STATE_ROOT)
    p_local.add_argument("--max-local-pages", type=int, default=50, help="Pages to check locally per tick (0 = all)")
    p_local.add_argument("--max-pages-per-part", type=int, default=DEFAULT_MAX_PAGES_PER_PART)
    p_local.add_argument("--lang", choices=("zh", "vi", "en"), default=None, help="Override auto-detected language")
    p_local.add_argument("--tier0-only", action="store_true", help="Run only Tier-0 PyMuPDF Native without llama-server")
    p_local.add_argument("--json-out", type=Path, default=None)

    p_st = sub.add_parser("status", help="Show batch progress, fast/heavy routing counts, temp disk usage, and HEALTH verdict")
    p_st.add_argument("--state-root", default=DEFAULT_STATE_ROOT)
    p_st.add_argument("--json", action="store_true")
    p_st.add_argument("--json-out", type=Path, default=None)
    return parser


def _silence_mupdf_stdout() -> None:
    """Prevent C-level MuPDF format warnings/errors from polluting JSON stdout."""
    try:
        import fitz  # type: ignore[import-not-found]
        tools = getattr(fitz, "TOOLS", None)
        if tools is not None:
            if hasattr(tools, "mupdf_display_errors"):
                tools.mupdf_display_errors(False)
            if hasattr(tools, "mupdf_display_warnings"):
                tools.mupdf_display_warnings(False)
    except Exception:
        pass


_silence_mupdf_stdout()


def main(argv: list[str] | None = None) -> int:
    _silence_mupdf_stdout()
    args = build_parser().parse_args(argv)
    if args.command == "plan":
        return cmd_plan(args)
    if args.command == "local-pass":
        return cmd_local_pass(args)
    if args.command == "repair":
        return cmd_repair(args)
    if args.command == "next-slice":
        return cmd_next_slice(args)
    if args.command == "commit-slice":
        return cmd_commit_slice(args)
    if args.command == "pause-quota":
        return cmd_pause_quota(args)
    if args.command == "mark-failed":
        return cmd_mark_failed(args)
    if args.command == "status":
        return cmd_status(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

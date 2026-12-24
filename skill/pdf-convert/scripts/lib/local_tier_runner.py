#!/usr/bin/env python3
"""Tier-0 (PyMuPDF Native -> ADE Gen2) & Tier-1 (Single-Slot Dual-Xiaomi llama-server -> ADE Gen2)
local pre-promotion engine compatible with /pdf-convert's agy_batch_cli.py state machine.

Key guarantees:
  - Writes exact LandingAI ADE Gen2 page_K.md files verified by step2.75_qa_sweep.py (exit 0)
    directly into part-work/<doc_key>/part-NNNN/pages/ & resume.json.
  - Any page with figures/diagrams, scanned tables, diagonal overlays, handwriting, degraded
    scans, or QA failure is NEVER promoted locally — it stays pending for Tier-2 agy -p Neon.
  - When 100% of a part/book is promoted locally, finalizes directly via agy_batch_cli._finalize_part
    and _finalize_book into <book>.json + <book>.md + <book>.provenance.json (0% Gemini quota!).
  - Single-slot on-demand llama-server (nice -n 15, -np 1, -t 3, 127.0.0.1:18089), unloading to
    0 MB RAM immediately upon completion or Auto-Yield video render detection.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import html
import importlib.util
import io
import json
import math
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import cv2
import fitz
import numpy as np
from PIL import Image

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_SCRIPTS = Path(__file__).resolve().parent.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
if str(SKILL_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SKILL_SCRIPTS))

from lib import render_guard
from lib.pdf_preprocessors import has_full_page_image
from lib.ade_grounding import is_corrupt_pdf_text_layer, round_box, write_scaffold_json  # type: ignore[import-not-found]
from lib.atomic_state import write_json_atomic  # type: ignore[import-not-found]
from lib.part_stitcher import split_pdf_lossless  # type: ignore[import-not-found]

def _detect_gpu_offload() -> bool:
    if os.environ.get("PDF_LOCAL_OCR_NO_GPU") == "1":
        return False
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        return True  # macOS Apple Silicon Metal
    return shutil.which("nvidia-smi") is not None


def _find_llama_server(root: Path) -> tuple[Path, Path]:
    env_bin = os.environ.get("PDF_LLAMA_SERVER_BIN")
    if env_bin:
        p = Path(env_bin).expanduser()
        return p.parent, p
    bin_root = root / "bin"
    for cand in (
        bin_root / "llama-b13597" / "llama-server",
        bin_root / "llama-server",
    ):
        if cand.is_file():
            return cand.parent, cand
    if bin_root.is_dir():
        for p in sorted(bin_root.rglob("llama-server")):
            if p.is_file():
                return p.parent, p
    default_dir = bin_root / "llama-b13597"
    return default_dir, default_dir / "llama-server"


HAS_LOCAL_GPU = _detect_gpu_offload()
LOCAL_OCR_ROOT = Path(os.environ.get("PDF_LOCAL_OCR_ROOT", str(Path.home() / ".local" / "share" / "pdf-local-ocr"))).expanduser()
LLAMA_BIN_DIR, LLAMA_SERVER_BIN = _find_llama_server(LOCAL_OCR_ROOT)
MODELS_DIR = LOCAL_OCR_ROOT / "models"
LLAMA_PORT = int(os.environ.get("PDF_LOCAL_OCR_PORT", "18089"))
LLAMA_THREADS = int(os.environ.get("PDF_LOCAL_OCR_THREADS", "4" if HAS_LOCAL_GPU else str(max(3, (os.cpu_count() or 4) // 2))))
TIER1_MAX_PIXELS = int(os.environ.get("PDF_LOCAL_OCR_MAX_PIXELS", "1200000" if HAS_LOCAL_GPU else "900000"))
HUNYUAN_MAX_PIXELS = int(os.environ.get("PDF_HUNYUAN_MAX_PIXELS", "1000000" if HAS_LOCAL_GPU else "620000"))

PROMPT_XIAOMI = (
    "Extract all information from the main body of the document image and represent it in markdown format, "
    "ignoring headers and footers. Tables should be expressed in OTSL format, formulas in the document "
    "should be represented using LATEX format, and the parsing should be organized according to the reading order."
)
PROMPT_HUNYUAN = (
    "Extract all information from the main body of the document image and represent it in markdown format, "
    "ignoring headers and footers. Tables should be expressed in HTML format, formulas in the document "
    "should be represented using LaTeX format, and the parsing should be organized according to the reading order."
)

# Non-Vietnamese foreign Latin diacritics that appear when an OCR model corrupts Vietnamese accents
BAD_VI_DIACRITIC_RE = re.compile(r"[ñïëöüçåøāēīōūăĕĭŏŭčšžłńśźż]", re.IGNORECASE)
# Exclude valid Vietnamese ă (U+0103) from the bad pattern!
BAD_VI_CHAR_RE = re.compile(r"[ñïëöüçåøāēīōūĕĭŏŭčšžłńśźżÑÏËÖÜÇÅØĀĒĪŌŪ]")
REPETITION_LOOP_RE = re.compile(r"(.{4,40}?)\1{7,}", re.S)
UNEXPECTED_TABLE_RE = re.compile(
    r"<table|<fcel>|<ecel>|<lcel>|<ucel>|<xcel>|<nl>|```otsl|\\begin\{tabular\}|^\s*\|.*\|\s*$",
    re.I | re.M,
)
CJK_LATEX_ARRAY_RE = re.compile(
    r"\\begin\{(?:array|matrix|pmatrix|bmatrix)\}[\s\S]*?[\u4e00-\u9fff]",
    re.I,
)
OUTER_MD_FENCE_RE = re.compile(
    r"^\s*```(?:markdown|md)?\s*\n([\s\S]*?)\n```\s*$",
    re.I,
)

_AGY_CLI_MOD: Any = None
_QA_MOD: Any = None


def _load_script_module(mod_name: str, filename: str) -> Any:
    path = SKILL_SCRIPTS / filename
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load module {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def get_agy_cli() -> Any:
    global _AGY_CLI_MOD
    if _AGY_CLI_MOD is None:
        _AGY_CLI_MOD = _load_script_module("pdf_convert_agy_batch_cli", "agy_batch_cli.py")
    return _AGY_CLI_MOD


def get_qa_mod() -> Any:
    global _QA_MOD
    if _QA_MOD is None:
        _QA_MOD = _load_script_module("pdf_convert_step275_qa", "step2.75_qa_sweep.py")
    return _QA_MOD


def select_local_model(lang: str) -> tuple[str, Path, Path, str]:
    """Return (model_tag, model_gguf, mmproj_gguf, prompt) for dominant page/book language."""
    commercial_vi = os.environ.get("PDF_COMMERCIAL_VI", "0") == "1"
    if lang == "zh":
        return (
            "tier1-xiaomi-ocr-0",
            MODELS_DIR / "Xiaomi-OCR-0.Q8_0.gguf",
            MODELS_DIR / "Xiaomi-OCR-0.mmproj-q8_0.gguf",
            PROMPT_XIAOMI,
        )
    if lang == "vi":
        if commercial_vi:
            return (
                "tier1-hunyuan-ocr",
                MODELS_DIR / "HunyuanOCR-Q8_0.gguf",
                MODELS_DIR / "mmproj-HunyuanOCR-Q8_0.gguf",
                PROMPT_HUNYUAN,
            )
        return (
            "tier1-xiaomi-ocr-0-vi",
            MODELS_DIR / "Xiaomi-OCR-0-vi.Q8_0.gguf",
            MODELS_DIR / "Xiaomi-OCR-0-vi.mmproj-Q8_0.gguf",
            PROMPT_XIAOMI,
        )
    # English prose: Xiaomi-OCR-0-vi (99.0%) or Apache-2.0 Xiaomi-OCR-0 (98.6%) when commercial_vi
    if commercial_vi:
        return (
            "tier1-xiaomi-ocr-0",
            MODELS_DIR / "Xiaomi-OCR-0.Q8_0.gguf",
            MODELS_DIR / "Xiaomi-OCR-0.mmproj-q8_0.gguf",
            PROMPT_XIAOMI,
        )
    return (
        "tier1-xiaomi-ocr-0-vi",
        MODELS_DIR / "Xiaomi-OCR-0-vi.Q8_0.gguf",
        MODELS_DIR / "Xiaomi-OCR-0-vi.mmproj-Q8_0.gguf",
        PROMPT_XIAOMI,
    )


class LlamaServerSlot:
    """Single-slot on-demand llama-server manager (~2.5s model swap, 0 MB RAM when closed)."""

    def __init__(self, threads: int = LLAMA_THREADS, port: int = LLAMA_PORT) -> None:
        self.threads = threads
        self.port = port
        self.base_url = f"http://127.0.0.1:{port}"
        self.proc: subprocess.Popen[bytes] | None = None
        self.current_tag: str | None = None
        self._log_file: Any = None

    def close(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=5)
            self.proc = None
        if self._log_file is not None:
            try:
                self._log_file.close()
            except Exception:
                pass
            self._log_file = None
        self.current_tag = None

    def __enter__(self) -> "LlamaServerSlot":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def ensure_model(self, lang: str) -> tuple[str, str]:
        tag, model_path, mmproj_path, prompt = select_local_model(lang)
        if not model_path.is_file() or not mmproj_path.is_file():
            raise FileNotFoundError(f"Missing local OCR GGUF files: {model_path} / {mmproj_path}")
        if self.proc is not None and self.proc.poll() is None and self.current_tag == tag:
            return tag, prompt

        self.close()
        if not LLAMA_SERVER_BIN.is_file():
            raise FileNotFoundError(f"Missing llama-server binary: {LLAMA_SERVER_BIN}")

        env = os.environ.copy()
        env["LD_LIBRARY_PATH"] = f"{LLAMA_BIN_DIR}:{env.get('LD_LIBRARY_PATH', '')}".rstrip(":")
        log_dir = Path(os.environ.get("PDF_LOCAL_OCR_LOG_DIR", str(Path.home() / ".local" / "state" / "pdf-convert" / "logs")))
        log_dir.mkdir(parents=True, exist_ok=True)
        self._log_file = open(log_dir / "llama_local_ocr.log", "wb")

        cmd = [
            "nice", "-n", "15",
            str(LLAMA_SERVER_BIN),
            "-m", str(model_path),
            "--mmproj", str(mmproj_path),
            "--host", "127.0.0.1",
            "--port", str(self.port),
            "-np", "1",
            "-t", str(self.threads),
            "-c", "4096",
            *(["-ngl", "99"] if HAS_LOCAL_GPU else []),
            "--flash-attn", "on",
            "--repeat-penalty", "1.12",
            "--temp", "0.1",
            "-n", "2048",
        ]
        self.proc = subprocess.Popen(cmd, stdout=self._log_file, stderr=subprocess.STDOUT, env=env)
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                rc = self.proc.returncode
                self.close()
                raise RuntimeError(f"llama-server failed to start for {tag} (rc={rc})")
            try:
                with urllib.request.urlopen(f"{self.base_url}/health", timeout=2) as resp:
                    if resp.status == 200 and json.loads(resp.read().decode()).get("status") == "ok":
                        self.current_tag = tag
                        return tag, prompt
            except Exception:
                pass
            time.sleep(0.2)
        self.close()
        raise RuntimeError(f"Timed out starting llama-server for {tag}")

    def infer_png(self, png_path: Path, lang: str, timeout_s: int = 180) -> tuple[str, str, str | None]:
        """Resize PNG to CPU pixel budget in memory and return (model_tag, text, finish_reason)."""
        tag, prompt = self.ensure_model(lang)
        im = Image.open(png_path).convert("RGB")
        w, h = im.size
        max_px = HUNYUAN_MAX_PIXELS if tag == "tier1-hunyuan-ocr" else TIER1_MAX_PIXELS
        if w * h > max_px:
            scale = math.sqrt(max_px / float(w * h))
            im = im.resize(
                (max(64, int(round(w * scale))), max(64, int(round(h * scale)))),
                Image.Resampling.LANCZOS,
            )
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        payload = {
            "model": tag,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
            "temperature": 0.1,
            "repeat_penalty": 1.12,
            "max_tokens": 2048,
        }
        req = urllib.request.Request(
            f"{self.base_url}/v1/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        choice = data["choices"][0]
        return tag, (choice["message"].get("content") or ""), choice.get("finish_reason")


def _clamp_box(x0: float, y0: float, x1: float, y1: float) -> list[float] | None:
    x0 = max(0.0, min(0.998, float(x0)))
    y0 = max(0.0, min(0.998, float(y0)))
    x1 = max(x0 + 0.002, min(1.0, float(x1)))
    y1 = max(y0 + 0.002, min(1.0, float(y1)))
    if x1 <= x0 or y1 <= y0:
        return None
    return round_box([x0, y0, x1, y1], 4)


def _fmt_box(box: list[float]) -> str:
    return f"[{box[0]:.4f}, {box[1]:.4f}, {box[2]:.4f}, {box[3]:.4f}]"


def _box_inside(inner: list[float], outer: list[float], tol: float = 0.015) -> bool:
    cx = 0.5 * (inner[0] + inner[2])
    cy = 0.5 * (inner[1] + inner[3])
    return (
        outer[0] - tol <= cx <= outer[2] + tol
        and outer[1] - tol <= cy <= outer[3] + tol
    )


def _escape_html_cell(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if not s:
        return ""
    lines = [html.escape(ln.strip()) for ln in s.splitlines() if ln.strip()]
    return "<br>".join(lines)


def _visual_lines(pieces: list[tuple[tuple[float, float, float, float], str]]) -> list[str]:
    """Text of one block in reading order: a PDF may store one printed line as several pieces, in any order."""
    rows: list[list[tuple[tuple[float, float, float, float], str]]] = []
    for box, text in sorted(pieces, key=lambda p: (p[0][1] + p[0][3]) / 2):
        if rows:
            top, bottom = min(b[1] for b, _ in rows[-1]), max(b[3] for b, _ in rows[-1])
            if min(bottom, box[3]) - max(top, box[1]) > 0.6 * min(bottom - top, box[3] - box[1]):
                rows[-1].append((box, text))
                continue
        rows.append([(box, text)])
    out: list[str] = []
    for row in rows:
        row.sort(key=lambda p: p[0][0])
        prev = None
        for box, text in row:
            height = box[3] - box[1]
            if prev is None or box[0] - prev > 2 * height:
                out.append(text)
            else:
                out[-1] += (" " if box[0] - prev > 0.25 * height else "") + text
            prev = box[2]
    return out


def _squash(text: str) -> str:
    return re.sub(r"\s", "", text)


def _cell_spans(ftab: Any, nrows: int, ncols: int) -> dict[tuple[int, int], tuple[int, int]]:
    """Rows and columns each cell covers, measured from cell boxes: a None cell alone cannot tell a rowspan from a colspan."""
    grid = [list(r.cells) for r in ftab.rows]
    tops: dict[int, float] = {}
    lefts: dict[int, float] = {}
    for r, row in enumerate(grid):
        for c, box in enumerate(row):
            if box:
                tops[r] = min(tops.get(r, box[1]), box[1])
                lefts[c] = min(lefts.get(c, box[0]), box[0])
    spans: dict[tuple[int, int], tuple[int, int]] = {}
    for r, row in enumerate(grid):
        for c, box in enumerate(row):
            if not box:
                continue
            down = across = 1
            while r + down < nrows and tops.get(r + down, box[3]) < box[3] - 1:
                down += 1
            while c + across < ncols and lefts.get(c + across, box[2]) < box[2] - 1:
                across += 1
            spans[(r, c)] = (down, across)
    return spans


def _build_html_table_from_fitz(
    ftab: Any,
    page_id: int,
    next_id: int,
    page_w: float,
    page_h: float,
) -> tuple[str | None, list[float] | None, int]:
    """Convert a PyMuPDF find_tables() result into ADE Gen2 HTML <table> with unique cell IDs."""
    try:
        rows = ftab.extract()
        tb = ftab.bbox
    except Exception:
        return None, None, next_id
    if not rows or len(rows) < 2:
        return None, None, next_id
    ncols = max(len(r) for r in rows)
    if ncols < 2 or ncols > 16:
        return None, None, next_id
    non_empty_cells = sum(1 for r in rows for c in r if c and str(c).strip())
    if non_empty_cells < 3:
        return None, None, next_id

    spans = _cell_spans(ftab, len(rows), ncols)
    held_rows = {r + i for (r, c), (down, _) in spans.items() if c < len(rows[r]) and str(rows[r][c] or "").strip() for i in range(down)}
    if not {0, len(rows) - 1} <= held_rows:
        # Arrows and dotted lines drawn over a chart become grid lines and add empty rows around it.
        return None, None, next_id

    t_box = _clamp_box(tb[0] / page_w, tb[1] / page_h, tb[2] / page_w, tb[3] / page_h)
    if t_box is None:
        return None, None, next_id

    anchor_id = next_id
    table_id = next_id + 1
    cid = next_id + 2
    html_rows: list[str] = []
    covered: set[tuple[int, int]] = set()
    for r_idx, row in enumerate(rows):
        padded = list(row) + [None] * (ncols - len(row))
        cells_html: list[str] = []
        for c_idx, val in enumerate(padded):
            if (r_idx, c_idx) in covered:
                continue
            down, across = spans.get((r_idx, c_idx), (1, 1))
            covered.update((r_idx + i, c_idx + j) for i in range(down) for j in range(across))
            tag = "th" if r_idx == 0 else "td"
            span_attr = (f" colspan='{across}'" if across > 1 else "") + (f" rowspan='{down}'" if down > 1 else "")
            cells_html.append(f"<{tag} id='{page_id}-{cid}'{span_attr}>{_escape_html_cell(val)}</{tag}>")
            cid += 1
        html_rows.append("<tr>" + "".join(cells_html) + "</tr>")

    block = (
        f"<a id='{page_id}-{anchor_id}' box='{_fmt_box(t_box)}'></a>\n"
        f"<table id='{page_id}-{table_id}'>\n"
        + "\n".join(html_rows)
        + "\n</table>"
    )
    return block, t_box, cid


def _tier0_can_use(page: Any) -> bool:
    """Cheap check before rendering: Tier 0 needs native text (or a truly empty page), never a scan."""
    images = page.get_images(full=False)
    text = (page.get_text("text") or "").strip()
    return (len(text) >= 30 and not has_full_page_image(page)) or not (text or images)


def _has_side_by_side_text(blocks: list[dict[str, Any]]) -> bool:
    """True for columns: two multi-line blocks that share most of their height but not their width."""
    tall = [b["box"] for b in blocks if len(b["lines"]) >= 2]
    for i, a in enumerate(tall):
        for b in tall[i + 1:]:
            overlap = min(a[3], b[3]) - max(a[1], b[1])
            if overlap >= 0.5 * min(a[3] - a[1], b[3] - b[1]) and (a[2] <= b[0] or b[2] <= a[0]):
                return True
    return False


def build_tier0_ade_markdown(
    pdf_doc: Any,
    page_id: int,
    scaf: dict[str, Any],
    vision_header: str,
    part_dir: Path,
) -> tuple[str | None, str]:
    """Build deterministic ADE Gen2 Markdown from native True-PDF text layer (0 LLM tokens).

    Returns (markdown_or_None, reason_tag).
    """
    text_source = str(scaf.get("text_source") or "none").lower()
    tables_scaf = scaf.get("tables") or []
    visual_blobs = scaf.get("visual_blobs") or []

    if any(t.get("has_diagonal_overlay") for t in tables_scaf):
        return None, "diagonal_overlay"

    page = pdf_doc.load_page(page_id)
    w = float(page.rect.width) or 1.0
    h = float(page.rect.height) or 1.0
    raw_text = (page.get_text("text") or "").strip()

    # Truly blank digital page
    if not raw_text and not page.get_images(full=False) and not tables_scaf and not visual_blobs:
        return f"{vision_header}\n<!-- TRANG TRỐNG - ĐÃ XÁC MINH -->\n", "tier0-blank"

    if text_source != "pdf_native":
        return None, f"not_native:{text_source}"
    if not raw_text or any(is_corrupt_pdf_text_layer(raw_text)):
        return None, "corrupt_text_layer"

    # Searchable-scan PDF guard: never trust hidden OCR text on top of a full-page scanned image!
    if has_full_page_image(page):
        return None, "searchable_scan_fullpage_image"

    # Extract PyMuPDF text blocks + font sizes
    pdict = page.get_text("dict")
    text_blocks: list[dict[str, Any]] = []
    all_sizes: list[float] = []
    for blk in pdict.get("blocks", []):
        if blk.get("type") != 0:
            continue
        blk_sizes: list[float] = []
        pieces: list[tuple[tuple[float, float, float, float], str]] = []
        for ln in blk.get("lines", []):
            lt = "".join(sp.get("text", "") for sp in ln.get("spans", [])).strip()
            if not lt:
                continue
            # Blocks are ordered top to bottom below, which is wrong for vertical CJK or rotated text.
            if ln.get("wmode") == 1 or abs(ln.get("dir", (1.0, 0.0))[1]) > 0.02:
                return None, "vertical_or_rotated_text"
            pieces.append((tuple(ln["bbox"]), lt))
            for sp in ln.get("spans", []):
                if (sp.get("text") or "").strip() and sp.get("size"):
                    sz = float(sp["size"])
                    blk_sizes.append(sz)
                    all_sizes.append(sz)
        lines_txt = _visual_lines(pieces)
        if not lines_txt:
            continue
        bx = blk.get("bbox")
        norm_box = _clamp_box(bx[0] / w, bx[1] / h, bx[2] / w, bx[3] / h)
        if norm_box is None:
            continue
        text_blocks.append({
            "box": norm_box,
            "lines": lines_txt,
            "text": "\n".join(lines_txt),
            "max_size": max(blk_sizes) if blk_sizes else 10.0,
        })

    # True-PDF WITH embedded illustrations/figures (Group 1 & 2 of 461 English books):
    # Save verbatim digital text + figure boxes into hybrid_hints/ and escalate page to Tier-2 Neon
    # so the figure receives a rich semantic <:: [ILLUSTRATION|PHOTOGRAPH] ... : figure ::> description.
    if visual_blobs:
        hint_dir = part_dir / "hybrid_hints"
        hint_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_json_atomic(
            hint_dir / f"page_{page_id}.hint.json",
            {
                "page_id": page_id,
                "text_source": "pdf_native",
                "visual_blobs": visual_blobs,
                "text_blocks": text_blocks,
            },
        )
        return None, f"illustrated_digital_hint:{len(visual_blobs)}"

    # Handle digital tables via PyMuPDF find_tables() when tables are present
    table_items: list[tuple[float, str, list[float]]] = []
    next_id = 0
    found_table_boxes: list[list[float]] = []

    if tables_scaf:
        try:
            # PyMuPDF prints an advert to stdout here, which would corrupt the CLI's JSON output.
            with contextlib.redirect_stdout(io.StringIO()):
                ftabs = page.find_tables()
            tab_list = list(ftabs.tables) if ftabs and ftabs.tables else []
        except Exception:
            tab_list = []
        if not tab_list:
            # OpenCV detected a table that PyMuPDF find_tables missed -> safely route to Tier-2 Neon
            return None, "digital_table_unmapped"
        for ft in tab_list:
            t_md, t_box, next_id = _build_html_table_from_fitz(ft, page_id, next_id, w, h)
            if t_md is None or t_box is None:
                return None, "digital_table_irregular"
            table_items.append((t_box[1], t_md, t_box))
            found_table_boxes.append(t_box)

    if _has_side_by_side_text(
        [b for b in text_blocks if not any(_box_inside(b["box"], tbx) for tbx in found_table_boxes)]
    ):
        # Top-to-bottom ordering would interleave the columns.
        return None, "multi_column_layout"

    median_size = statistics.median(all_sizes) if all_sizes else 10.0
    ordered_chunks: list[tuple[float, float, str]] = []
    for y_top, t_md, t_box in table_items:
        ordered_chunks.append((y_top, t_box[0], t_md))

    # A title that touches a table lies within the box tolerance; it is dropped only when the table really holds it.
    table_text = _squash(html.unescape(re.sub(r"<[^>]+>", "", "".join(md for _, md, _ in table_items))))
    for tb in text_blocks:
        box = tb["box"]
        if any(_box_inside(box, tbx) for tbx in found_table_boxes):
            outside = []
            for ln in tb["lines"]:
                if _squash(ln) in table_text:
                    table_text = table_text.replace(_squash(ln), "\n", 1)
                else:
                    outside.append(ln)
            if not outside:
                continue
            if len(outside) < len(tb["lines"]) or any(_box_inside(box, tbx, tol=0.0) for tbx in found_table_boxes):
                return None, "table_text_mismatch"
        txt = tb["text"].strip()
        if not txt:
            continue
        # Escape raw HTML angle brackets in plain text so QA/merge never mistakes them for broken HTML tags
        safe_txt = txt.replace("<", "&lt;").replace(">", "&gt;")
        is_marg = (box[3] <= 0.075 or box[1] >= 0.925) and len(txt) <= 80 and len(tb["lines"]) <= 2
        is_head = (
            not is_marg
            and tb["max_size"] >= median_size * 1.18
            and len(tb["lines"]) <= 3
            and len(txt) <= 160
        )
        anchor = f"<a id='{page_id}-{next_id}' box='{_fmt_box(box)}'></a>"
        next_id += 1
        if is_marg:
            one_line = " ".join(tb["lines"]).replace("<", "&lt;").replace(">", "&gt;")
            chunk_md = f"{anchor}\n<:: {one_line} : marginalia ::>"
        elif is_head:
            one_line = " ".join(tb["lines"]).replace("<", "&lt;").replace(">", "&gt;")
            chunk_md = f"{anchor}\n### {one_line}"
        else:
            chunk_md = f"{anchor}\n{safe_txt}"
        ordered_chunks.append((box[1], box[0], chunk_md))

    if not ordered_chunks:
        return None, "empty_tier0_chunks"

    ordered_chunks.sort(key=lambda item: (round(item[0], 3), round(item[1], 3)))
    md_out = vision_header + "\n" + "\n\n".join(c[2] for c in ordered_chunks) + "\n"
    return md_out, "tier0-pymupdf-native"


def check_scan_clarity(png_path: Path, lang: str) -> tuple[str, dict[str, float]]:
    """Classify scanned page PNG into 'blank', 'clean', or 'degraded' using calibrated OpenCV metrics."""
    img = cv2.imread(str(png_path), cv2.IMREAD_GRAYSCALE)
    if img is None:
        return "degraded", {}
    h, w = img.shape
    scale = 700.0 / max(1, w)
    rz = cv2.resize(img, (700, max(100, int(h * scale))), interpolation=cv2.INTER_AREA)
    _, bw = cv2.threshold(rz, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    ink = float((bw > 0).mean())
    if ink < 0.0015:
        return "blank", {"ink": round(ink, 5)}

    fg = rz[bw > 0]
    bg = rz[bw == 0]
    contrast = float(np.median(bg) - np.median(fg)) if fg.size and bg.size else 0.0
    lap700 = float(cv2.Laplacian(rz, cv2.CV_64F).var())
    gx = cv2.Sobel(rz, cv2.CV_64F, 1, 0, ksize=3)
    gy = cv2.Sobel(rz, cv2.CV_64F, 0, 1, ksize=3)
    gmag = np.sqrt(gx * gx + gy * gy)
    p90_grad = float(np.percentile(gmag[bw > 0], 90)) if fg.size else 0.0

    metrics = {
        "ink": round(ink, 4),
        "contrast": round(contrast, 1),
        "lap700": round(lap700, 1),
        "p90_grad": round(p90_grad, 1),
    }
    # Stricter sharpness floor for Vietnamese because diacritics (kỵ vs kỳ) blur easily
    min_lap = 1200.0 if lang == "vi" else 900.0
    min_grad = 650.0 if lang == "vi" else 580.0
    if contrast >= 110.0 and lap700 >= min_lap and p90_grad >= min_grad:
        return "clean", metrics
    # Sparse crisp title/ending pages (e.g. 1-2 lines on pure white) have diluted whole-page lap700
    if ink < 0.03 and contrast >= 150.0 and p90_grad >= 750.0:
        return "clean", metrics
    return "degraded", metrics


def _detect_page_content_boxes(png_path: Path, scaf: dict[str, Any], is_vertical_zh: bool) -> list[list[float]]:
    """Get clean normalized content bounding boxes from CV scaffold or OpenCV ink contour fallback."""
    boxes: list[list[float]] = []
    for blk in scaf.get("blocks") or []:
        if str(blk.get("type_hint") or "").lower() == "marginalia":
            continue
        bx = blk.get("box")
        if isinstance(bx, (list, tuple)) and len(bx) == 4:
            cb = _clamp_box(bx[0], bx[1], bx[2], bx[3])
            if cb and (cb[2] - cb[0]) * (cb[3] - cb[1]) >= 0.002:
                boxes.append(cb)
    if boxes:
        if is_vertical_zh:
            boxes.sort(key=lambda b: (-b[2], b[1]))
        else:
            boxes.sort(key=lambda b: (b[1], b[0]))
        return boxes

    img = cv2.imread(str(png_path), cv2.IMREAD_GRAYSCALE)
    if img is None:
        return [[0.08, 0.08, 0.92, 0.92]]
    h, w = img.shape
    _, bw = cv2.threshold(img, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    nz = np.argwhere(bw > 0)
    if nz.size == 0:
        return [[0.08, 0.08, 0.92, 0.92]]
    y0, x0 = nz.min(axis=0)
    y1, x1 = nz.max(axis=0)
    cb = _clamp_box(x0 / w, y0 / h, x1 / w, y1 / h)
    return [cb] if cb else [[0.08, 0.08, 0.92, 0.92]]


def _allocate_boxes_to_paragraphs(
    paragraphs: list[str],
    content_boxes: list[list[float]],
    is_vertical_zh: bool,
) -> list[list[float]]:
    """Map N OCR paragraphs proportionally onto page ink bounding boxes (valid [l, t, r, b])."""
    n = len(paragraphs)
    if n == 0:
        return []
    if len(content_boxes) == n:
        return content_boxes

    # Compute overall content envelope across detected ink boxes
    x0 = min(b[0] for b in content_boxes)
    y0 = min(b[1] for b in content_boxes)
    x1 = max(b[2] for b in content_boxes)
    y1 = max(b[3] for b in content_boxes)
    weights = [max(10, len(p)) for p in paragraphs]
    total_w = float(sum(weights))

    out: list[list[float]] = []
    cursor = 0.0
    for wt in weights:
        f0 = cursor / total_w
        f1 = (cursor + wt) / total_w
        cursor += wt
        if is_vertical_zh:
            # Right-to-left vertical strips
            rx1 = x1 - f0 * (x1 - x0)
            rx0 = x1 - f1 * (x1 - x0)
            cb = _clamp_box(rx0, y0, rx1, y1)
        else:
            # Top-to-bottom horizontal bands
            ty0 = y0 + f0 * (y1 - y0)
            ty1 = y0 + f1 * (y1 - y0)
            cb = _clamp_box(x0, ty0, x1, ty1)
        out.append(cb or [0.08, 0.08, 0.92, 0.92])
    return out


def _has_real_visual_figure(visual_blobs: list[dict[str, Any]]) -> bool:
    """Ignore thin horizontal headings/URL bars and skinny vertical CJK text strips."""
    for vb in visual_blobs or []:
        bx = vb.get("box")
        if not isinstance(bx, (list, tuple)) or len(bx) != 4:
            continue
        bw = float(bx[2]) - float(bx[0])
        bh = float(bx[3]) - float(bx[1])
        if bw >= 0.14 and bh >= 0.10 and (bw * bh) >= 0.035:
            return True
    return False


def _has_real_scan_table(tables: list[dict[str, Any]], lang: str) -> bool:
    """Distinguish real ruled/financial tables from vertical CJK prose character grids."""
    for t in tables or []:
        gtype = str(t.get("grid_type") or "").lower()
        if gtype == "ruled" or t.get("has_diagonal_overlay"):
            return True
        # Vertical Chinese text columns (full-page or split upper/lower halves) frequently trigger
        # cv_grounding's borderless detector; real CJK tables are ruled or caught post-OCR by UNEXPECTED_TABLE_RE.
        if lang == "zh" and gtype == "borderless":
            continue
        rows = int(t.get("rows") or 0)
        cols = int(t.get("cols") or 0)
        if rows >= 2 and cols >= 2:
            return True
    return False


def _split_semantic_paragraphs(text: str) -> list[str]:
    """Split Markdown into paragraphs while isolating # headings for chunkHeading detection."""
    blocks: list[str] = []
    cur: list[str] = []
    for raw_ln in text.splitlines():
        ln = raw_ln.rstrip()
        if not ln.strip():
            if cur:
                blocks.append("\n".join(cur).strip())
                cur = []
            continue
        if re.match(r"^\s*#{1,6}\s+\S", ln):
            if cur:
                blocks.append("\n".join(cur).strip())
                cur = []
            blocks.append(ln.strip())
        else:
            cur.append(ln)
    if cur:
        blocks.append("\n".join(cur).strip())
    return [b for b in blocks if b]


def build_tier1_ade_markdown(
    png_path: Path,
    page_id: int,
    scaf: dict[str, Any],
    lang: str,
    slot: LlamaServerSlot,
    vision_header: str,
) -> tuple[str | None, str]:
    """Run local Tier-1 OCR on clean scan prose and wrap into strict ADE Gen2 Markdown."""
    if _has_real_scan_table(scaf.get("tables") or [], lang) or _has_real_visual_figure(scaf.get("visual_blobs") or []):
        return None, "has_tables_or_figures"

    clarity, cmetrics = check_scan_clarity(png_path, lang)
    if clarity == "blank":
        return f"{vision_header}\n<!-- TRANG TRỐNG - ĐÃ XÁC MINH -->\n", "tier0-blank"
    if clarity != "clean":
        return None, f"degraded_scan:{cmetrics}"

    try:
        model_tag, raw_text, finish_reason = slot.infer_png(png_path, lang)
    except Exception as exc:
        return None, f"local_ocr_error:{exc}"

    cleaned = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.S | re.I).strip()
    m_fence = OUTER_MD_FENCE_RE.match(cleaned)
    if m_fence:
        cleaned = m_fence.group(1).strip()
    if not cleaned or len(cleaned) < 8:
        return None, "empty_ocr_output"
    if finish_reason == "length" or REPETITION_LOOP_RE.search(cleaned):
        return None, "repetition_loop_or_truncated"
    if UNEXPECTED_TABLE_RE.search(cleaned) or CJK_LATEX_ARRAY_RE.search(cleaned):
        return None, "unexpected_table_escalate_neon"
    if lang == "vi" and len(BAD_VI_CHAR_RE.findall(cleaned)) >= 2:
        return None, "vi_diacritic_corruption_escalate_neon"

    # Split into clean semantic paragraphs/headings
    paragraphs = _split_semantic_paragraphs(cleaned)
    if not paragraphs:
        return None, "no_paragraphs"

    # Detect vertical Chinese orientation to align RTL strip boxes cleanly
    is_vertical_zh = False
    if lang == "zh":
        im = cv2.imread(str(png_path), cv2.IMREAD_GRAYSCALE)
        if im is not None:
            _, bw = cv2.threshold(im, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
            ink = (bw > 0).astype(np.float32)
            row_std = float(ink.mean(axis=1).std())
            col_std = float(ink.mean(axis=0).std())
            is_vertical_zh = col_std > row_std * 1.15

    content_boxes = _detect_page_content_boxes(png_path, scaf, is_vertical_zh)
    para_boxes = _allocate_boxes_to_paragraphs(paragraphs, content_boxes, is_vertical_zh)

    chunks: list[str] = []
    for k, (para, box) in enumerate(zip(paragraphs, para_boxes)):
        safe_para = para.replace("<", "&lt;").replace(">", "&gt;")
        chunks.append(f"<a id='{page_id}-{k}' box='{_fmt_box(box)}'></a>\n{safe_para}")

    md_out = vision_header + "\n" + "\n\n".join(chunks) + "\n"
    return md_out, model_tag


def run_local_pass(
    pdf_path: Path,
    output_dir: Path,
    state_root: Path,
    *,
    dominant_lang: str,
    is_handwritten: bool = False,
    max_local_pages: int = 50,
    page_lang_overrides: dict[int, str] | None = None,
    enable_tier1: bool = True,
    max_pages_per_part: int = 200,
    skip_plan: bool = False,
    target_doc_key: str | None = None,
) -> dict[str, Any]:
    """Run Tier-0 + Tier-1 local pre-promotion on pdf_path using agy_batch_cli's exact checkpoint state.

    Returns summary dict with status in:
      - 'book_complete': 100% pages promoted & finalized to <book>.json/.md/.provenance.json (0 Neon needed!)
      - 'needs_neon': all local-eligible pages done, `remaining_neon_pages > 0` waiting for Tier-2 Neon
      - 'partial_cap': hit `max_local_pages` budget for this tick; re-run next tick to continue local pages
      - 'yielded_for_render': stopped immediately & unloaded llama-server for active video render
    """
    cli = get_agy_cli()
    qa_mod = get_qa_mod()
    state_root = state_root.expanduser().resolve()
    output_dir = output_dir.expanduser().resolve()
    state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    # 1. Ensure book is planned in batch-state.json via agy_batch_cli.cmd_plan (0 LLM tokens)
    if not skip_plan:
        plan_args = SimpleNamespace(
            file=str(pdf_path),
            folder=None,
            output_dir=str(output_dir),
            state_root=str(state_root),
            recursive=False,
            order="size-asc",
            max_pages_per_part=max_pages_per_part,
            export_v1=False,
            all_neon=True,
            allow_fast_routing=False,
            no_presplit=False,
            stage_local=False,
            soft_policy="allow-with-warning",
            dry_run=False,
            retry_failed=False,
            json_out=None,
        )
        # Suppress stdout noise from cmd_plan by redirecting temporarily
        old_stdout = sys.stdout
        sys.stdout = io.StringIO()
        try:
            rc = cli.cmd_plan(plan_args)
        finally:
            plan_stdout = sys.stdout.getvalue()
            sys.stdout = old_stdout
        if rc != 0:
            raise RuntimeError(f"agy_batch_cli.cmd_plan failed ({rc}): {plan_stdout[:300]}")

    lock_path = state_root / ".batch.lock"
    state_path = state_root / cli.STATE_FILENAME
    tier0_count = 0
    tier1_count = 0
    escalated_reasons: dict[int, str] = {}
    local_processed_this_call = 0
    tier1_on = enable_tier1 and not is_handwritten
    yielded = False
    yield_reason = ""
    hit_cap = False

    with LlamaServerSlot() as slot:
        with lock_path.open("a+") as lk:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
            try:
                state = cli._load_state(state_path)
                order_keys = state.get("order_keys") or []
                if target_doc_key and target_doc_key in (state.get("documents") or {}):
                    doc_key = target_doc_key
                elif order_keys:
                    doc_key = order_keys[0]
                else:
                    raise RuntimeError("No doc_key found in batch-state.json after cmd_plan")
                entry = state["documents"][doc_key]
                if entry.get("status") == "failed":
                    raise RuntimeError(f"book is marked failed, re-plan it with --retry-failed: {entry.get('error')}")
                opts = state.get("options") or {}
                soft_policy = str(opts.get("soft_policy") or "allow-with-warning")
                export_v1 = bool(opts.get("export_v1", False))

                if entry.get("status") == "complete":
                    return {
                        "status": "book_complete",
                        "doc_key": doc_key,
                        "tier0_promoted": 0,
                        "tier1_promoted": 0,
                        "remaining_neon_pages": 0,
                        "total_pages": int(entry.get("source_pages") or 0),
                    }

                # Ensure lossless parts exist (identical to cmd_next_slice)
                src_pdf = Path(entry["source"])
                work_source = cli._stage_source_if_needed(src_pdf, state_root / "stage", doc_key, force_stage=False)
                parts = entry.get("parts")
                need_resplit = (not parts) or any(
                    p.get("status") != "complete" and not Path(str(p.get("path") or "")).is_file()
                    for p in parts
                )
                if need_resplit:
                    fresh_parts = split_pdf_lossless(
                        work_source,
                        state_root / "split-work" / doc_key,
                        max_pages_per_part=max_pages_per_part,
                    )
                    old_by_idx = {
                        int(p["part_index"]): p
                        for p in (parts or [])
                        if isinstance(p, dict) and "part_index" in p
                    }
                    merged_parts = []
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

                entry["status"] = "running"
                state["runner_status"] = "running"
                state["current_doc_key"] = doc_key
                cli._save_state(state_path, state)

                tmp_slice = state_root / "local-tmp-slice"
                audit_dir = state_root / "routing-audit"
                audit_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                audit_path = audit_dir / f"{doc_key}.json"
                if audit_path.is_file():
                    try:
                        routing_audit = json.loads(audit_path.read_text(encoding="utf-8"))
                    except Exception:
                        routing_audit = {}
                else:
                    routing_audit = {}
                routing_audit.setdefault("doc_key", doc_key)
                routing_audit["source_basename"] = entry.get("source_basename")
                routing_audit["source_pages"] = int(entry.get("source_pages") or 0)
                routing_audit["dominant_lang"] = dominant_lang
                routing_audit["is_handwritten"] = is_handwritten
                routing_audit.setdefault("pages_1based", {})

                for active_part in entry["parts"]:
                    if active_part.get("status") == "complete":
                        continue

                    p_idx = int(active_part["part_index"])
                    p_count = int(active_part["page_count"])
                    p_offset = int(active_part.get("page_offset") or 0)
                    part_pdf = Path(active_part["path"])
                    part_dir = state_root / "part-work" / doc_key / f"part-{p_idx:04d}"
                    canonical_md = part_dir / "pages"
                    canonical_scaf = part_dir / "scaffolds"
                    canonical_md.mkdir(mode=0o700, parents=True, exist_ok=True)
                    canonical_scaf.mkdir(mode=0o700, parents=True, exist_ok=True)
                    resume_path = part_dir / "resume.json"
                    resume = cli._load_part_resume(resume_path, p_count)
                    checked_local = set(int(x) for x in resume.get("local_checked_pages", []))

                    part_sha = (
                        str(entry["source_sha256"])
                        if len(entry["parts"]) == 1
                        else str(active_part.get("sha256") or cli.sha256_file(part_pdf))
                    )
                    active_part["sha256"] = part_sha

                    def record_page(pid: int, outcome: str, detail: str) -> None:
                        routing_audit["pages_1based"][str(p_offset + pid + 1)] = {
                            "part_index": p_idx,
                            "local_pid": pid,
                            "outcome": outcome,
                            "detail": detail,
                        }
                        write_json_atomic(audit_path, routing_audit)
                        checked_local.add(pid)
                        resume["local_checked_pages"] = sorted(checked_local)
                        write_json_atomic(resume_path, resume)

                    pdf_doc = fitz.open(str(part_pdf))
                    try:
                        for pid in range(p_count):
                            pid_s = str(pid)
                            if pid_s in resume["pages"] or pid in checked_local:
                                continue
                            if not tier1_on and not _tier0_can_use(pdf_doc.load_page(pid)):
                                # Without Tier 1 a scan goes straight to Tier 2; rendering it here is wasted work.
                                escalated_reasons[pid] = "scan_without_tier1"
                                record_page(pid, "escalated_neon", escalated_reasons[pid])
                                continue
                            if max_local_pages > 0 and local_processed_this_call >= max_local_pages:
                                hit_cap = True
                                break

                            # Auto-Yield guard check BEFORE every page!
                            # Copying a digital text layer is light work; only the local OCR model has to make way for a render.
                            y_now, y_msg = render_guard.should_yield(stop_llama_cb=slot.close) if tier1_on else (False, "")
                            if y_now:
                                yielded = True
                                yield_reason = y_msg
                                break

                            # Prepare temporary 1-page workspace (wiped immediately after each page -> O(1) disk)
                            if tmp_slice.exists():
                                shutil.rmtree(tmp_slice, ignore_errors=True)
                            png_dir = tmp_slice / "png"
                            md_dir = tmp_slice / "md"
                            scaf_dir = tmp_slice / "scaffolds"
                            for d in (png_dir, md_dir, scaf_dir):
                                d.mkdir(mode=0o700, parents=True, exist_ok=True)

                            png_path = png_dir / f"page_{pid}.png"
                            # Render at 150 DPI if digital, 200 DPI if scanned
                            is_dig = cli._is_likely_clean_digital_page(pdf_doc, pid)
                            dpi = 150 if is_dig else 200
                            binding = cli._render_single_page_png(pdf_doc, pid, png_path, dpi, pdf_path=part_pdf)
                            scaf = cli._safe_analyze_page(png_path, page_id=pid, pdf_path=part_pdf, pdf_doc=pdf_doc)
                            scaf_tmp_path = scaf_dir / f"page_{pid}.scaffold.json"
                            write_scaffold_json(scaf, scaf_tmp_path)
                            binding["scaffold_path"] = str(scaf_tmp_path.resolve())
                            vision_header = f"<!-- VISION_SOURCE: {binding['png_path']} sha256={binding['png_sha256']} -->"

                            page_lang = (page_lang_overrides or {}).get(pid, dominant_lang)
                            candidate_md: str | None = None
                            model_used = ""
                            tier_kind = ""

                            # Try Tier-0 first (0 LLM, ~0.05s)
                            t0_md, t0_tag = build_tier0_ade_markdown(pdf_doc, pid, scaf, vision_header, part_dir)
                            if t0_md is not None:
                                candidate_md = t0_md
                                model_used = t0_tag
                                tier_kind = "tier0"
                            elif tier1_on:
                                # Try Tier-1 Local Xiaomi OCR (~20-28s, 0% Gemini quota)
                                t1_md, t1_tag = build_tier1_ade_markdown(
                                    png_path, pid, scaf, page_lang, slot, vision_header
                                )
                                if t1_md is not None:
                                    candidate_md = t1_md
                                    model_used = t1_tag
                                    tier_kind = "tier0" if t1_tag == "tier0-blank" else "tier1"
                                else:
                                    escalated_reasons[pid] = t1_tag
                            else:
                                escalated_reasons[pid] = t0_tag

                            promoted_ok = False
                            if candidate_md is not None:
                                md_tmp = md_dir / f"page_{pid}.md"
                                md_tmp.write_text(candidate_md, encoding="utf-8")
                                slice_id = f"local-{pid + 1:05d}-{pid + 1:05d}"
                                nat_manifest = tmp_slice / "native_manifest.json"
                                write_json_atomic(
                                    nat_manifest,
                                    {
                                        "version": 1,
                                        "pipeline_version": cli.PIPELINE_VERSION,
                                        "pdf_vision_only": True,
                                        "source_basename": part_pdf.name,
                                        "source_sha256": part_sha,
                                        "page_count": p_count,
                                        "pages": [pid + 1],
                                        "rendered_pages": [binding],
                                        "md_dir": str(md_dir.resolve()),
                                        "scaffold_dir": str(scaf_dir.resolve()),
                                        "slices": [{
                                            "slice_id": slice_id,
                                            "source_pages": [pid + 1],
                                            "rendered_pages": [binding],
                                        }],
                                    },
                                )
                                qa_report = qa_mod.run_qa(
                                    md_dir, nat_manifest, slice_id=slice_id, soft_policy=soft_policy
                                )
                                valid_hashes = qa_report.get("valid_page_hashes") or {}
                                if pid_s in valid_hashes:
                                    cli._copy_atomic(md_tmp, canonical_md / f"page_{pid}.md")
                                    scaf_dst = canonical_scaf / f"page_{pid}.scaffold.json"
                                    if "<table" in candidate_md.lower() and png_path.is_file():
                                        scaf_enriched = cli._enrich_scaffold_tables_from_png(candidate_md, scaf, png_path)
                                        write_scaffold_json(scaf_enriched, scaf_dst)
                                    else:
                                        cli._copy_atomic(scaf_tmp_path, scaf_dst)
                                    binding["scaffold_path"] = str(scaf_dst.resolve())
                                    resume["pages"][pid_s] = {
                                        "status": "complete",
                                        "role": "fast_vision" if tier_kind == "tier0" else "local_ocr",
                                        "model_used": model_used,
                                        "binding": binding,
                                        "markdown_sha256": valid_hashes[pid_s],
                                    }
                                    promoted_ok = True
                                    if tier_kind == "tier0":
                                        tier0_count += 1
                                    else:
                                        tier1_count += 1
                                    state["stats"]["pages_fast"] = int(state["stats"].get("pages_fast", 0)) + 1
                                else:
                                    escalated_reasons[pid] = f"qa_rejected:{qa_report.get('hard_critical_count', 1)}"

                            # Always delete temp slice PNGs immediately (O(1) disk hygiene)
                            if tmp_slice.exists():
                                shutil.rmtree(tmp_slice, ignore_errors=True)

                            if promoted_ok:
                                record_page(pid, tier_kind, model_used)
                            else:
                                record_page(pid, "escalated_neon", escalated_reasons.get(pid, "unknown"))
                            local_processed_this_call += 1
                    finally:
                        pdf_doc.close()

                    if len(resume["pages"]) == p_count:
                        ok_p, err_p = cli._finalize_part(
                            state_root, entry, active_part, resume, soft_policy=soft_policy
                        )
                        if not ok_p:
                            raise RuntimeError(f"Local part finalize failed: {err_p}")
                        cli._save_state(state_path, state)

                    if yielded or hit_cap:
                        break

                # Finalize whole book if all parts are 100% complete!
                book_complete = all(p.get("status") == "complete" for p in entry["parts"])
                final_output = None
                if book_complete:
                    entry["local_pass_done"] = True
                    ok_b, final_output, _, err_b = cli._finalize_book(
                        state_root, state, entry, soft_policy=soft_policy, export_v1=export_v1
                    )
                    if not ok_b:
                        raise RuntimeError(f"Local book finalize failed: {err_b}")
                    cli._save_state(state_path, state)
                    return {
                        "status": "book_complete",
                        "doc_key": doc_key,
                        "final_output": final_output,
                        "tier0_promoted": tier0_count,
                        "tier1_promoted": tier1_count,
                        "remaining_neon_pages": 0,
                        "total_pages": int(entry.get("source_pages") or 0),
                        "escalated_reasons": escalated_reasons,
                    }

                status = "yielded_for_render" if yielded else ("partial_cap" if hit_cap else "needs_neon")
                if status == "needs_neon":
                    entry["local_pass_done"] = True
                cli._save_state(state_path, state)

                # Count remaining uncommitted pages across unfinished parts
                rem_pages = 0
                for p in entry["parts"]:
                    if p.get("status") == "complete":
                        continue
                    p_idx = int(p["part_index"])
                    p_cnt = int(p["page_count"])
                    r_path = state_root / "part-work" / doc_key / f"part-{p_idx:04d}" / "resume.json"
                    res_data = cli._load_part_resume(r_path, p_cnt)
                    rem_pages += max(0, p_cnt - len(res_data.get("pages") or {}))

                return {
                    "status": status,
                    "yield_reason": yield_reason,
                    "doc_key": doc_key,
                    "tier0_promoted": tier0_count,
                    "tier1_promoted": tier1_count,
                    "remaining_neon_pages": rem_pages,
                    "total_pages": int(entry.get("source_pages") or 0),
                    "escalated_reasons": escalated_reasons,
                }
            finally:
                fcntl.flock(lk.fileno(), fcntl.LOCK_UN)

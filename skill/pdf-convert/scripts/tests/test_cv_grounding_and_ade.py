"""Comprehensive tests for v3.1.0 CV grounding, ADE v1/v2 parity, QA/Merge contracts, and Route B."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sys
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import cv2
import fitz
import numpy as np
import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

from lib import ade_grounding, cv_grounding


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


qa = _load("test_qa_v31", "step2.75_qa_sweep.py")
merge = _load("test_merge_v31", "step3_merge.py")
prep = _load("test_prep_v31", "prepare_slice_job.py")
safe_pipe = _load("test_safe_pipe_v31", "safe_pdf_pipeline.py")
supervisor = _load("test_supervisor_v31", "batch_supervisor.py")


def _draw_tuvi_grid(path: Path, *, open_outer: bool = False, diagonal: bool = False, color_arrow: bool = False) -> Path:
    """Synthesize a crisp 4x4 grid with a merged 2x2 center cell (13 cells total)."""
    h, w = 1200, 900
    img = np.full((h, w, 3), 255, dtype=np.uint8)
    xs = [100, 275, 450, 625, 800]
    ys = [150, 325, 500, 675, 850]

    if not open_outer:
        cv2.rectangle(img, (xs[0], ys[0]), (xs[-1], ys[-1]), (0, 0, 0), 3)
    else:
        cv2.line(img, (xs[0], ys[-1]), (xs[-1], ys[-1]), (0, 0, 0), 3)

    cv2.line(img, (xs[0], ys[1]), (xs[-1], ys[1]), (0, 0, 0), 3)
    cv2.line(img, (xs[0], ys[2]), (xs[1], ys[2]), (0, 0, 0), 3)
    cv2.line(img, (xs[3], ys[2]), (xs[-1], ys[2]), (0, 0, 0), 3)
    cv2.line(img, (xs[0], ys[3]), (xs[-1], ys[3]), (0, 0, 0), 3)

    cv2.line(img, (xs[1], ys[0]), (xs[1], ys[-1]), (0, 0, 0), 3)
    cv2.line(img, (xs[2], ys[0]), (xs[2], ys[1]), (0, 0, 0), 3)
    cv2.line(img, (xs[2], ys[3]), (xs[2], ys[-1]), (0, 0, 0), 3)
    cv2.line(img, (xs[3], ys[0]), (xs[3], ys[-1]), (0, 0, 0), 3)

    if diagonal:
        cv2.line(img, (540, 760), (190, 410), (0, 0, 0), 3)
        cv2.line(img, (540, 760), (710, 240), (0, 0, 0), 3)
        cv2.line(img, (190, 410), (710, 240), (0, 0, 0), 3)
        cv2.line(img, (540, 760), (360, 240), (0, 0, 0), 3)

    if color_arrow:
        # Vivid red/purple vertical & diagonal Phi Tinh arrows inside the grid
        cv2.line(img, (700, 180), (700, 820), (180, 0, 200), 4)
        cv2.line(img, (200, 760), (720, 220), (0, 0, 220), 4)
        cv2.line(img, (200, 220), (720, 760), (0, 0, 220), 4)

    cv2.imwrite(str(path), img)
    return path


def test_cv_grid_detects_13_cells_closed_and_open_border(tmp_path: Path):
    closed = _draw_tuvi_grid(tmp_path / "closed.png", open_outer=False, diagonal=False)
    scaf_c = cv_grounding.analyze_page_image(closed, page_id=0, use_ocr=False)
    assert len(scaf_c["tables"]) == 1
    t = scaf_c["tables"][0]
    assert (t["rows"], t["cols"]) == (4, 4)
    assert len(t["cells"]) == 13
    assert t["has_diagonal_overlay"] is False
    center = [c for c in t["cells"] if c["rowspan"] == 2 and c["colspan"] == 2]
    assert len(center) == 1 and (center[0]["row"], center[0]["col"]) == (1, 1)

    opened = _draw_tuvi_grid(tmp_path / "open.png", open_outer=True, diagonal=False)
    scaf_o = cv_grounding.analyze_page_image(opened, page_id=1, use_ocr=False)
    assert len(scaf_o["tables"]) == 1
    assert len(scaf_o["tables"][0]["cells"]) == 13


def test_cv_grid_detects_diagonal_and_chromatic_overlays_without_fake_col(tmp_path: Path):
    diag = _draw_tuvi_grid(tmp_path / "diag.png", open_outer=False, diagonal=True)
    scaf = cv_grounding.analyze_page_image(diag, page_id=0, use_ocr=False)
    assert len(scaf["tables"]) == 1
    assert scaf["tables"][0]["has_diagonal_overlay"] is True

    # C6: Chromatic purple vertical arrow must NOT create a fake 5th column
    colored = _draw_tuvi_grid(tmp_path / "color.png", open_outer=False, color_arrow=True)
    scaf_col = cv_grounding.analyze_page_image(colored, page_id=0, use_ocr=False)
    assert len(scaf_col["tables"]) == 1
    assert (scaf_col["tables"][0]["rows"], scaf_col["tables"][0]["cols"]) == (4, 4)
    assert len(scaf_col["tables"][0]["cells"]) == 13
    assert scaf_col["tables"][0]["has_diagonal_overlay"] is True


def test_c3_dense_25_row_ruled_table_with_narrow_left_col_does_not_collapse(tmp_path: Path):
    """C3 regression: >=22-row ruled tables and narrow left index columns must survive."""
    h, w = 2400, 1600
    img = np.full((h, w, 3), 255, dtype=np.uint8)
    n_rows = 25
    top, bot = 200, 2200
    row_ys = [int(top + (bot - top) * i / n_rows) for i in range(n_rows + 1)]
    col_xs = [120, 180, 700, 1100, 1480]  # col 0 is only 3.75% wide (previously collapsed!)
    for y in row_ys:
        cv2.line(img, (col_xs[0], y), (col_xs[-1], y), (0, 0, 0), 2)
    for x in col_xs:
        cv2.line(img, (x, top), (x, bot), (0, 0, 0), 2)
    path = tmp_path / "dense25.png"
    cv2.imwrite(str(path), img)
    scaf = cv_grounding.analyze_page_image(path, page_id=0, use_ocr=False)
    assert len(scaf["tables"]) == 1
    t = scaf["tables"][0]
    assert t["rows"] == 25
    assert t["cols"] == 4
    assert len(t["cells"]) == 100


def test_c4_table_binding_guards_against_wrong_table_and_row_mismatch():
    """C4 regression: never bind IoU=0 table_box to unrelated CV table; never overlap mismatched rows."""
    scaffold = {
        "tables": [{
            "table_index": 0,
            "box": [0.1, 0.1, 0.9, 0.3],
            "rows": 2,
            "cols": 2,
            "row_edges": [0.1, 0.2, 0.3],
            "col_edges": [0.1, 0.5, 0.9],
            "cells": [],
        }],
        "lines": [],
    }
    html = (
        "<table id='0-1'>"
        + "".join(f"<tr><td id='0-{2*r+2}'>R{r}A</td><td id='0-{2*r+3}'>R{r}B</td></tr>" for r in range(6))
        + "</table>"
    )
    # Explicit table_box at bottom (IoU=0 with top CV table) must keep its own bottom box
    resolved, entries = ade_grounding.bind_html_table_cells(html, [0.1, 0.5, 0.9, 0.8], scaffold, "0-0", 0)
    assert resolved == [0.1, 0.5, 0.9, 0.8]
    # All 6 rows must be strictly monotonic top-to-bottom with zero overlap
    row_tops = [entries[f"0-{2*r+2}"]["bbox"][1] for r in range(6)]
    row_bots = [entries[f"0-{2*r+2}"]["bbox"][3] for r in range(6)]
    assert row_tops == sorted(row_tops)
    assert all(row_tops[i] < row_bots[i] <= row_tops[i + 1] + 1e-5 for i in range(5))

    # Even when table_box matches CV table (IoU=1.0) but HTML has 6 rows vs CV 2 rows, no overlap!
    _, entries2 = ade_grounding.bind_html_table_cells(html, [0.1, 0.1, 0.9, 0.3], scaffold, "0-0", 0)
    tops2 = [entries2[f"0-{2*r+2}"]["bbox"][1] for r in range(6)]
    bots2 = [entries2[f"0-{2*r+2}"]["bbox"][3] for r in range(6)]
    assert all(tops2[i] < bots2[i] <= tops2[i + 1] + 1e-5 for i in range(5))


def test_palace_chart_cells_follow_the_drawn_rules_despite_arrows_and_notebook_lines(tmp_path: Path):
    # Uneven palaces, arrows across the merged center, and notebook lines running through the chart.
    cols, rows = [200, 330, 480, 610, 780], [300, 420, 520, 650, 760]
    img = np.full((1200, 1000, 3), 255, dtype=np.uint8)
    for y in range(120, 1150, 57):
        cv2.line(img, (60, y), (940, y), (190, 190, 190), 1)
    for x in (cols[0], cols[1], cols[3], cols[4]):
        cv2.line(img, (x, rows[0]), (x, rows[4]), (0, 0, 0), 3)
    for y in (rows[0], rows[1], rows[3], rows[4]):
        cv2.line(img, (cols[0], y), (cols[4], y), (0, 0, 0), 3)
    for a, b in ((rows[0], rows[1]), (rows[3], rows[4])):
        cv2.line(img, (cols[2], a), (cols[2], b), (0, 0, 0), 3)
    for a, b in ((cols[0], cols[1]), (cols[3], cols[4])):
        cv2.line(img, (a, rows[2]), (b, rows[2]), (0, 0, 0), 3)
    cv2.arrowedLine(img, (cols[1] + 8, rows[1] + 8), (cols[3] - 8, rows[3] - 8), (0, 0, 200), 2)
    cv2.arrowedLine(img, (cols[3] - 8, rows[1] + 40), (cols[1] + 8, rows[3] - 30), (200, 0, 0), 2)
    png = tmp_path / "chart.png"
    cv2.imwrite(str(png), img)

    td = lambda i, extra="": f"<td id='0-{i}'{extra}>x</td>"
    html = (
        "<table id='0-1'><tr>" + "".join(td(i) for i in range(2, 6)) + "</tr><tr>" + td(6)
        + td(7, " rowspan='2' colspan='2'") + td(8) + "</tr><tr>" + td(9) + td(10) + "</tr><tr>"
        + "".join(td(i) for i in range(11, 15)) + "</tr></table>"
    )
    # The box given by the reader is loose, as it is in practice.
    _, entries = ade_grounding.bind_html_table_cells(html, [0.17, 0.23, 0.81, 0.66], None, "0-0", 0, png_path=png)
    want = {"0-2": (0, 0, 1, 1), "0-6": (1, 0, 1, 1), "0-7": (1, 1, 2, 2), "0-10": (2, 3, 1, 1), "0-13": (3, 2, 1, 1)}
    for cid, (r, c, rs, cs) in want.items():
        box = [cols[c] / 1000, rows[r] / 1200, cols[c + cs] / 1000, rows[r + rs] / 1200]
        assert entries[cid]["bbox"] == pytest.approx(box, abs=0.006), cid


def test_c6_watermark_ignored_and_decorative_border_rejected_and_2col_preserved(tmp_path: Path):
    # Light-gray watermark (gray=210) must create 0 visual blobs, while dark red stamp creates 1 blob
    img = np.full((1200, 900, 3), 255, dtype=np.uint8)
    # Decorative single-box page frame -> must be rejected as table (H6)
    cv2.rectangle(img, (20, 20), (880, 1180), (0, 0, 0), 3)
    # Faint gray watermark across the middle
    cv2.putText(img, "WATERMARK", (150, 500), cv2.FONT_HERSHEY_SIMPLEX, 3.0, (210, 210, 210), 12)
    # Red corporate stamp at bottom-right
    cv2.circle(img, (720, 950), 75, (20, 20, 210), 6)
    cv2.circle(img, (720, 950), 55, (20, 20, 210), 3)
    path = tmp_path / "wm_stamp.png"
    cv2.imwrite(str(path), img)
    scaf = cv_grounding.analyze_page_image(path, page_id=0, use_ocr=False)
    assert scaf["tables"] == []  # page frame rejected
    # Only the red stamp blob is detected (watermark produces 0 blobs)
    assert len(scaf["visual_blobs"]) == 1
    assert scaf["visual_blobs"][0]["box"][1] > 0.65

    # H6: 2-column blocks separated by 0.04 gutter stay distinct and sort left-column-first;
    # body prose at y=0.86 is text, not marginalia.
    two_col_lines = [
        {"box": [0.08, 0.10, 0.46, 0.125], "text": "Left para 1 line 1", "conf": 1.0},
        {"box": [0.08, 0.13, 0.46, 0.155], "text": "Left para 1 line 2", "conf": 1.0},
        {"box": [0.52, 0.10, 0.90, 0.125], "text": "Right para 1 line 1", "conf": 1.0},
        {"box": [0.52, 0.13, 0.90, 0.155], "text": "Right para 1 line 2", "conf": 1.0},
        {"box": [0.08, 0.40, 0.46, 0.425], "text": "Left para 2 line 1", "conf": 1.0},
        {"box": [0.52, 0.40, 0.90, 0.425], "text": "Right para 2 line 1", "conf": 1.0},
        {"box": [0.08, 0.855, 0.88, 0.880], "text": "Full width body prose near bottom of page.", "conf": 1.0},
    ]
    blocks = cv_grounding._cluster_text_blocks(two_col_lines, [])
    assert len(blocks) == 5
    # Reading order: Left 1, Left 2, Right 1, Right 2, Bottom prose (all text, not marginalia)
    assert blocks[0]["text_preview"].startswith("Left para 1")
    assert blocks[1]["text_preview"].startswith("Left para 2")
    assert blocks[2]["text_preview"].startswith("Right para 1")
    assert blocks[-1]["type_hint"] == "text"


def test_h6_l_shape_component_decomposition_and_span_cap():
    # L-shaped Union-Find component: (0,0), (1,0), (1,1) missing (0,1)
    rects = cv_grounding._decompose_component_rectangles([(0, 0), (1, 0), (1, 1)])
    # Must decompose into 2 non-overlapping rectangles rather than swallowing (0,1)!
    covered = {(r, c) for r0, r1, c0, c1 in rects for r in range(r0, r1 + 1) for c in range(c0, c1 + 1)}
    assert covered == {(0, 0), (1, 0), (1, 1)}
    assert len(rects) == 2

    # Malformed huge rowspan/colspan must be clamped safely without OOM
    p = ade_grounding._TableGridParser()
    p.feed("<table id='0-1'><tr><td id='0-2' rowspan='999999' colspan='999999'>X</td></tr></table>")
    assert p.cells[0]["rowspan"] == ade_grounding.MAX_TABLE_SPAN
    assert p.cells[0]["colspan"] == ade_grounding.MAX_TABLE_SPAN


def test_c1_qa_supports_over_64_page_full_job_and_slice_id_filtering(tmp_path: Path):
    """C1 regression: full-book QA works past 64 pages AND --slice-id validates 1 slice in shared md/."""
    md_dir = tmp_path / "md"
    md_dir.mkdir()
    png = tmp_path / "0001.png"
    png.write_bytes(b"png")
    h = hashlib.sha256(b"png").hexdigest()
    total = 70
    rendered = []
    for i in range(total):
        rendered.append({"source_page": i + 1, "page_id": i, "png_path": str(png), "png_sha256": h})
        (md_dir / f"page_{i}.md").write_text(
            f"<!-- VISION_SOURCE: {png} sha256={h} -->\n"
            f"<a id='{i}-0' box='[0.1, 0.1, 0.9, 0.2]'></a>Trang {i + 1}\n",
            encoding="utf-8",
        )
    manifest = {
        "mode": "safe_pdf_metadata_only",
        "pdf_vision_only": True,
        "pages": list(range(1, total + 1)),
        "source_basename": "book70.pdf",
        "source_sha256": "src",
        "rendered_pages": rendered,
        "slices": [{"slice_id": "slice-00001-00004", "source_pages": [1, 2, 3, 4], "page_ids": [0, 1, 2, 3]}],
    }
    mpath = tmp_path / "native_manifest.json"
    mpath.write_text(json.dumps(manifest), encoding="utf-8")

    # Full 70-page QA must PASS (previously crashed at page 65!)
    full_rep = qa.run_qa(md_dir, mpath)
    assert full_rep["overall_status"] == "PASS"
    assert len(full_rep["present_pages"]) == 70

    # Per-slice QA works even if only slice 1 exists
    slice_rep = qa.run_qa(md_dir, mpath, slice_id="slice-00001-00004")
    assert slice_rep["overall_status"] == "PASS"
    assert slice_rep["present_pages"] == [1, 2, 3, 4]


def test_c2_and_m1_no_agy_bypass_and_worker_limits_accepts_stage(monkeypatch):
    assert not hasattr(safe_pipe, "_resolve_agy")
    assert not hasattr(safe_pipe, "_prepare_agy_home")
    assert not hasattr(safe_pipe, "_validate_vertex_gate_url")
    assert not (SCRIPTS / "vertex_gate_vision.py").exists()

    # M1 regression: batch_supervisor._worker_limits(stage="file") must accept stage param
    fake = SimpleNamespace(worker="ok-worker")
    monkeypatch.setattr(supervisor, "_worker_resource_limits", lambda stage="file", **kw: fake)
    assert supervisor._worker_limits(stage="file") == "ok-worker"


def test_c5_prepare_slice_job_isolation_provenance_and_workdir_guard(tmp_path: Path):
    """C5 + H4 regression: per-slice manifests/prompts, full provenance keys, and stale work_dir guard."""
    pdf_a = tmp_path / "a.pdf"
    doc = fitz.open()
    for i in range(4):
        p = doc.new_page(width=400, height=600)
        p.insert_text((50, 80), f"Sample PDF page {i + 1} with enough native text for detection.")
    doc.save(pdf_a)
    doc.close()

    work = tmp_path / "work"
    res = prep.prepare_job(pdf_a, work, pages_spec="1,3", slice_size_override=2, skip_ocr=True)
    # H4: all 6 provenance keys populated
    for key in ("pipeline_version", "model_set", "render_dpi", "slice_size", "soft_qa_policy", "policy_fingerprint"):
        assert res[key] is not None
    # C5: per-slice isolated render_manifest.json and instantiated prompt.txt (no placeholders)
    slc = res["slices"][0]
    assert Path(slc["render_manifest"]).is_file()
    prompt_txt = Path(slc["prompt_path"]).read_text(encoding="utf-8")
    assert "__SLICE_ID__" not in prompt_txt
    assert slc["slice_id"] in prompt_txt

    # Reusing work_dir with a different page set must fail closed without --clean
    with pytest.raises(ValueError, match="different PDF or page set"):
        prep.prepare_job(pdf_a, work, pages_spec="2,4", slice_size_override=2, skip_ocr=True)
    # Passing --clean succeeds cleanly
    res2 = prep.prepare_job(pdf_a, work, pages_spec="2,4", slice_size_override=2, skip_ocr=True, clean=True)
    assert res2["pages"] == [2, 4]


def test_h3_qa_checks_table_and_td_prefix_uniqueness_and_blank_with_content(tmp_path: Path):
    assert qa._validate_box("[0.1, 0.2, 0.9, 0.3]") is True
    assert qa._validate_box(" [0.1, 0.2, 0.9, 0.3] ") is True
    assert qa._validate_box("[0.9, 0.2, 0.1, 0.3]") is False
    assert qa._validate_box("[0.1 0.2 0.9 0.3]") is False
    assert merge.parse_box(" [0.1, 0.2, 0.9, 0.3] ") is not None
    assert merge.parse_box("[0.9, 0.2, 0.1, 0.3]") is None

    md_dir = tmp_path / "md"
    md_dir.mkdir()
    png = tmp_path / "0001.png"
    png.write_bytes(b"png")
    h = hashlib.sha256(b"png").hexdigest()
    manifest = {
        "mode": "safe_pdf_metadata_only", "pdf_vision_only": True,
        "pages": [1], "source_basename": "t.pdf", "source_sha256": "s",
        "rendered_pages": [{"source_page": 1, "page_id": 0, "png_path": str(png), "png_sha256": h}],
    }
    mpath = tmp_path / "manifest.json"
    mpath.write_text(json.dumps(manifest), encoding="utf-8")

    # Wrong-page prefix on <td> and duplicate ID must fail QA; data-id must NOT count as id
    (md_dir / "page_0.md").write_text(
        f"<!-- VISION_SOURCE: {png} sha256={h} -->\n"
        "<a id='0-0' box='[0.1, 0.1, 0.9, 0.5]'></a>\n"
        "<table id='0-t1'><tr><td id='99-1'>wrong</td><td data-id='0-2'>no id</td></tr></table>\n",
        encoding="utf-8",
    )
    rep_bad = qa.run_qa(md_dir, mpath)
    assert rep_bad["overall_status"] == "HARD_FAIL"
    assert rep_bad["hard_issue_count"] >= 2

    # M3: Blank marker alongside content must fail QA
    (md_dir / "page_0.md").write_text(
        f"<!-- VISION_SOURCE: {png} sha256={h} -->\n"
        "<!-- TRANG TRỐNG - ĐÃ XÁC MINH -->\n"
        "<a id='0-0' box='[0.1, 0.1, 0.9, 0.2]'></a>Real text\n",
        encoding="utf-8",
    )
    rep_blank = qa.run_qa(md_dir, mpath)
    assert rep_blank["overall_status"] == "HARD_FAIL"

    # Valid page with structured IDs (`0-t1`, `0-t1-r0-c0`) + prefix ontology (`<::logo: ...::>`) passes!
    (md_dir / "page_0.md").write_text(
        f"<!-- VISION_SOURCE: {png} sha256={h} -->\n"
        "<a id='0-0' box='[0.1, 0.1, 0.3, 0.2]'></a><::logo: HOA PHAT brand mark::>\n"
        "<a id='0-1' box='[0.1, 0.25, 0.9, 0.6]'></a>"
        "<table id='0-t1'><tr><td id='0-t1-r0-c0'>A</td></tr></table>\n"
        "<a id='0-2' box='[0.12, 0.89, 0.16, 0.92]'></a><:: 46 : marginalia ::>\n",
        encoding="utf-8",
    )
    rep_ok = qa.run_qa(md_dir, mpath)
    assert rep_ok["overall_status"] == "PASS"


def test_h1_h2_h4_single_pass_merge_openapi_v2_parity_and_atomic_v2(tmp_path: Path, monkeypatch):
    png = _draw_tuvi_grid(tmp_path / "0001.png", open_outer=False, diagonal=False)
    h = hashlib.sha256(png.read_bytes()).hexdigest()
    scaf = cv_grounding.analyze_page_image(png, page_id=0, use_ocr=False)
    scaf["lines"] = [
        {"box": [0.11, 0.05, 0.88, 0.09], "text": "Tiêu đề thử nghiệm", "conf": 0.99},
        {"box": [0.12, 0.89, 0.16, 0.92], "text": "46", "conf": 0.99},
    ]
    scaf_dir = tmp_path / "scaffolds"
    scaf_path = scaf_dir / "page_0.scaffold.json"
    cv_grounding.write_scaffold_json(scaf, scaf_path)

    md_dir = tmp_path / "md"
    md_dir.mkdir()
    (md_dir / "page_0.md").write_text(
        f"<!-- VISION_SOURCE: {png} sha256={h} -->\n"
        "Leading line before anchor.\n"
        "<a id='0-0' box='[0.10, 0.04, 0.89, 0.10]'></a>\n# Tiêu đề thử nghiệm\n\n"
        "<a id='0-1' box='[0.11, 0.12, 0.89, 0.71]'></a>\n"
        "<table id='0-t1'>\n"
        "<tr><td id='0-t1-r0-c0'>A</td><td id='0-t1-r0-c1'>B</td><td id='0-t1-r0-c2'>C</td><td id='0-t1-r0-c3'>D</td></tr>\n"
        "<tr><td id='0-t1-r1-c0'>E</td><td id='0-t1-r1-c1' rowspan='2' colspan='2'>CENTER</td><td id='0-t1-r1-c3'>F</td></tr>\n"
        "<tr><td id='0-t1-r2-c0'>G</td><td id='0-t1-r2-c3'>H</td></tr>\n"
        "<tr><td id='0-t1-r3-c0'>I</td><td id='0-t1-r3-c1'>J</td><td id='0-t1-r3-c2'>K</td><td id='0-t1-r3-c3'>L</td></tr>\n"
        "</table>\n\n"
        "<a id='0-2' box='[0.10, 0.72, 0.40, 0.85]'></a>\n"
        "<:: [ILLUSTRATION] Portrait illustration of Bach Ngoc Thiem wearing traditional robe, centered in frame with clear line work. : figure ::>\n\n"
        "<a id='0-3' box='[0.60, 0.72, 0.85, 0.85]'></a>\n<::scan_code: QR-12345::>\n\n"
        "<a id='0-4' box='[0.12, 0.89, 0.16, 0.92]'></a>\n<:: 46 : marginalia ::>\n",
        encoding="utf-8",
    )
    (md_dir / "page_1.md").write_text(
        f"<!-- VISION_SOURCE: {png} sha256={h} -->\n"
        "<a id='1-0' box='[0.10, 0.10, 0.90, 0.20]'></a>\nPage two exact start.\n",
        encoding="utf-8",
    )
    manifest = {
        "mode": "safe_pdf_metadata_only", "pdf_vision_only": True,
        "pipeline_version": 5, "model_set": ["native-vision"], "render_dpi": 300,
        "slice_size": 2, "soft_qa_policy": "reject", "policy_fingerprint": "fp-test",
        "pages": [1, 2], "source_basename": "grid.pdf", "source_sha256": "src",
        "scaffold_dir": str(scaf_dir),
        "rendered_pages": [
            {"source_page": 1, "page_id": 0, "png_path": str(png), "png_sha256": h, "scaffold_path": str(scaf_path)},
            {"source_page": 2, "page_id": 1, "png_path": str(png), "png_sha256": h},
        ],
    }
    mpath = tmp_path / "manifest.json"
    mpath.write_text(json.dumps(manifest), encoding="utf-8")

    # H1 spy: verify process_page is called ONCE per page (2 calls, not 10!)
    orig_process = merge.process_page
    call_count = {"n": 0}
    def counting_process(*args, **kwargs):
        call_count["n"] += 1
        return orig_process(*args, **kwargs)
    monkeypatch.setattr(merge, "process_page", counting_process)

    out_dir = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", [
        "step3_merge.py", "--name", "grid", "--md-dir", str(md_dir),
        "--manifest", str(mpath), "--scaffold-dir", str(scaf_dir),
        "--output-dir", str(out_dir), "--export-v2",
    ])
    assert merge.main() == 0
    assert call_count["n"] == 2

    v1 = json.loads((out_dir / "grid.json").read_text(encoding="utf-8"))
    assert "box=" not in v1["top_level"]["full_markdown"]
    assert "VISION_SOURCE" not in v1["top_level"]["full_markdown"]
    # H3: leading text before first anchor preserved
    assert any(c["chunk_id"] == "0-lead" for c in v1["chunk_level"])
    assert v1["grounding"]["0-t1-r1-c1"]["position"] == {"row": 1, "col": 1, "rowspan": 2, "colspan": 2, "chunk_id": "0-1"}
    assert v1["grounding"]["0-3"]["type"] == "chunkScanCode"

    # H2: OpenAPI v1.1.0 strict parity
    v2 = json.loads((out_dir / "grid.ade_v2.json").read_text(encoding="utf-8"))
    doc_node = v2["structure"]
    assert doc_node["type"] == "document" and "id" not in doc_node
    p0, p1 = doc_node["children"]
    assert "id" not in p0 and "id" not in p1
    # page_start on page 2 must NOT include inter-page "\n\n"
    p1_range = p1["grounding"]["range"]
    assert v2["markdown"][p1_range["start"]:p1_range["end"]] == "Page two exact start."

    tbl_node = next(b for b in p0["children"] if b["type"] == "table")
    assert "atomic_grounding" not in tbl_node
    assert len(tbl_node["children"]) == 13
    scan_node = next(b for b in p0["children"] if b["type"] == "scan_code")
    assert scan_node["type"] == "scan_code"
    fig_node = next(b for b in p0["children"] if b["type"] == "figure")
    fig_r = fig_node["grounding"]["range"]
    assert v2["markdown"][fig_r["start"]:fig_r["end"]].startswith('<figure type="ILLUSTRATION">')
    # Marginalia atomic_grounding must NEVER invert (start <= end <= block end)
    marg_node = next(b for b in p0["children"] if b["type"] == "marginalia")
    for ag in marg_node["atomic_grounding"]:
        assert marg_node["grounding"]["range"]["start"] <= ag["range"]["start"] <= ag["range"]["end"] <= marg_node["grounding"]["range"]["end"]
    # Leading chunk has null box (not fabricated [0,0,1,1])
    lead_node = p0["children"][0]
    assert lead_node["grounding"]["box"] is None

    # H4: provenance.json has zero null policy fields
    prov = json.loads((out_dir / "grid.provenance.json").read_text(encoding="utf-8"))
    assert prov["pipeline_version"] == 5 and prov["policy_fingerprint"] == "fp-test"

    # H4 atomicity: if --export-v2 fails, final_path must NOT be written
    out_fail = tmp_path / "out_fail"
    monkeypatch.setattr(merge, "build_landingai_v2_export", lambda _p: (_ for _ in ()).throw(RuntimeError("v2 boom")))
    monkeypatch.setattr(sys, "argv", [
        "step3_merge.py", "--name", "gridfail", "--md-dir", str(md_dir),
        "--manifest", str(mpath), "--output-dir", str(out_fail), "--export-v2",
    ])
    assert merge.main() == 1
    assert not (out_fail / "gridfail.json").exists()


def test_malformed_anchor_qa_reject_and_merge_strip(tmp_path: Path):
    """QA rejects malformed `<a ...><a/>` anchors, and merge strips them cleanly if ever encountered."""
    png = _draw_tuvi_grid(tmp_path / "m0.png", open_outer=False, diagonal=False)
    h = hashlib.sha256(png.read_bytes()).hexdigest()
    md_dir = tmp_path / "md"
    md_dir.mkdir()
    raw_bad = (
        f"<!-- VISION_SOURCE: {png} sha256={h} -->\n"
        "<a id='0-0' box='[0.10, 0.10, 0.90, 0.20]'></a>\nValid heading\n\n"
        "<a id='0-1' box='[0.10, 0.25, 0.90, 0.40]'><a/>\nParagraph after malformed anchor.\n"
    )
    (md_dir / "page_0.md").write_text(raw_bad, encoding="utf-8")
    manifest = {
        "mode": "safe_pdf_metadata_only", "pdf_vision_only": True,
        "pipeline_version": 5, "model_set": ["native-vision"], "render_dpi": 250,
        "slice_size": 1, "soft_qa_policy": "reject", "policy_fingerprint": "fp",
        "pages": [1], "source_basename": "malformed.pdf", "source_sha256": "src",
        "rendered_pages": [{"source_page": 1, "page_id": 0, "png_path": str(png), "png_sha256": h}],
    }
    mpath = tmp_path / "manifest.json"
    mpath.write_text(json.dumps(manifest), encoding="utf-8")

    rep = qa.run_qa(md_dir, mpath)
    assert rep["overall_status"] == "HARD_FAIL"
    assert any("sai cú pháp đóng" in iss["detail"] for iss in rep["pages"]["0"]["hard_issues"])

    # Defense-in-depth: step3_merge still parses and strips box='...' without leaking `<a/>`.
    gmap: dict = {}
    chunks, clean_md = merge.process_page(0, raw_bad.split("\n", 1)[1], gmap)
    assert "<a/>" not in clean_md and "box=" not in clean_md
    assert len(chunks) == 2
    assert "0-1" in gmap and gmap["0-1"]["box"] is not None


def test_pdftoppm_fallback_passes_cropbox(tmp_path: Path, monkeypatch):
    """Fallback pdftoppm renderer MUST pass -cropbox so 2-page spread PDFs never duplicate content."""
    import shutil
    import fitz

    if shutil.which("pdftoppm") is None:
        return
    pdf_path = tmp_path / "spread_crop.pdf"
    doc = fitz.open()
    # 1000x700 spread MediaBox cropped to left half (400x700)
    page = doc.new_page(width=1000, height=700)
    page.insert_text((100, 100), "LEFT PAGE")
    page.insert_text((650, 100), "RIGHT PAGE")
    page.set_cropbox(fitz.Rect(50, 0, 450, 700))
    doc.save(str(pdf_path))
    doc.close()

    import agy_batch_cli as cli
    out_png = tmp_path / "page_0.png"
    info = cli._render_single_page_png(None, 0, out_png, 72, pdf_path=pdf_path)
    # With -cropbox, width ~ 400 px (not 1000 px MediaBox width!)
    assert 380 <= info["width"] <= 420, f"Expected cropped width ~400, got {info['width']}"
    assert 680 <= info["height"] <= 720, f"Expected cropped height ~700, got {info['height']}"


def test_watermarked_full_page_scan_triggers_ocr_instead_of_false_pdf_native(tmp_path: Path):
    """A full-page raster scan overlaid with a single >=30-char watermark URL MUST run RapidOCR."""
    import fitz

    # Create a clean scanned prose PNG with crisp printed text lines
    img = np.full((1100, 800, 3), 255, dtype=np.uint8)
    sample_lines = [
        "Chapter One: Introduction to Classical Analysis",
        "This scanned page contains clean printed body text lines",
        "that must be detected by RapidOCR even when a single URL",
        "watermark was stamped onto the PDF layer by a sharing site.",
        "Without masking scanned lines, OpenCV mistakes paragraphs",
        "for visual blobs and routes every page to heavy vision.",
        "Proportional native text coverage prevents that bypass.",
        "Every single prose paragraph now aligns cleanly in order.",
    ]
    for idx, line in enumerate(sample_lines):
        cv2.putText(img, line, (50, 120 + idx * 80), cv2.FONT_HERSHEY_SIMPLEX, 0.72, (20, 20, 20), 2, cv2.LINE_AA)
    scan_png = tmp_path / "watermarked_scan.png"
    cv2.imwrite(str(scan_png), img)

    pdf_path = tmp_path / "watermarked_scan.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_image(page.rect, filename=str(scan_png))
    # Single 39-char native watermark line (exact failure pattern from real scanned Vietnamese books)
    page.insert_text((90, 40), "https://www.facebook.com/tongkhosachpdf", fontsize=11)
    doc.save(str(pdf_path))
    doc.close()

    native_lines, untexted = cv_grounding._extract_native_pdf_lines(pdf_path, 0)
    assert native_lines == [] and untexted == []

    scaf = cv_grounding.analyze_page_image(scan_png, page_id=0, pdf_path=pdf_path, page_index=0, use_ocr=True)
    assert scaf["text_source"] == "rapidocr"
    assert len(scaf["lines"]) >= 6
    assert scaf["visual_blobs"] == []


def test_norm_tokens_normalizes_nfd_vietnamese_for_table_row_alignment():
    """NFD decomposed Vietnamese PDF lines MUST match NFC HTML table rows in borderless alignment."""
    import unicodedata

    nfd = unicodedata.normalize("NFD", "Tài liệu Tử Vi Đẩu Số")
    nfc = unicodedata.normalize("NFC", "Tài liệu Tử Vi Đẩu Số")
    assert nfd != nfc
    toks_nfd = ade_grounding._norm_tokens(nfd)
    toks_nfc = ade_grounding._norm_tokens(nfc)
    assert toks_nfd == toks_nfc
    assert "tài" in toks_nfd and "ta" not in toks_nfd

    html_table = (
        "<table id='0-1'>"
        "<tr><td id='0-2'>Tài liệu</td><td id='0-3'>Thiên Phủ</td></tr>"
        "<tr><td id='0-4'>Vũ Khúc</td><td id='0-5'>Hóa Lộc</td></tr>"
        "</table>"
    )
    parser = ade_grounding._TableGridParser()
    parser.feed(html_table)
    scaffold_lines = [
        {"box": [0.10, 0.20, 0.85, 0.24], "text": unicodedata.normalize("NFD", "Tài liệu Thiên Phủ"), "conf": 1.0},
        {"box": [0.10, 0.30, 0.85, 0.34], "text": unicodedata.normalize("NFD", "Vũ Khúc Hóa Lộc"), "conf": 1.0},
    ]
    edges = ade_grounding._align_html_rows_to_lines(parser, [0.08, 0.18, 0.90, 0.38], scaffold_lines)
    assert edges is not None and len(edges) == 3
    assert edges[0] < edges[1] < edges[2]


def test_zero_omission_qa_hard_gates_empty_false_blank_thought_leak_truncation_and_ruled_table(tmp_path: Path):
    """Zero-omission QA hard gates block anchor-only, false blank, thought leaks, truncation, and omitted ruled tables."""
    md_dir = tmp_path / "md"
    md_dir.mkdir()
    png = _draw_tuvi_grid(tmp_path / "grid_qa.png", open_outer=False, diagonal=False)
    h = hashlib.sha256(png.read_bytes()).hexdigest()

    dense_lines = [
        {"box": [0.10, 0.08 + i * 0.05, 0.88, 0.11 + i * 0.05], "text": f"Dòng nội dung đầy đủ thứ {i + 1} của chương luận giải Tử Vi Đẩu Số rất chi tiết.", "conf": 0.99}
        for i in range(15)
    ]
    scaf_dense = tmp_path / "dense.scaffold.json"
    cv_grounding.write_scaffold_json(
        {"page_id": 0, "text_source": "pdf_native", "lines": dense_lines, "tables": [], "visual_blobs": [], "blocks": []},
        scaf_dense,
    )
    scaf_blank = tmp_path / "blank.scaffold.json"
    cv_grounding.write_scaffold_json(
        {"page_id": 0, "text_source": "none", "lines": [], "tables": [], "visual_blobs": [], "blocks": []},
        scaf_blank,
    )
    scaf_grid = tmp_path / "grid.scaffold.json"
    cv_grounding.write_scaffold_json(
        cv_grounding.analyze_page_image(png, page_id=0, use_ocr=False),
        scaf_grid,
    )

    def _run_case(md_body: str, scaf_path: Path | None) -> dict:
        (md_dir / "page_0.md").write_text(
            f"<!-- VISION_SOURCE: {png} sha256={h} -->\n{md_body}",
            encoding="utf-8",
        )
        rendered_item = {"source_page": 1, "page_id": 0, "png_path": str(png), "png_sha256": h}
        if scaf_path is not None:
            rendered_item["scaffold_path"] = str(scaf_path)
        manifest = {
            "mode": "safe_pdf_metadata_only", "pdf_vision_only": True,
            "pages": [1], "source_basename": "z.pdf", "source_sha256": "s",
            "rendered_pages": [rendered_item],
        }
        mpath = tmp_path / "m.json"
        mpath.write_text(json.dumps(manifest), encoding="utf-8")
        return qa.run_qa(md_dir, mpath)

    # 1. Anchor-only empty page -> HARD_FAIL (EMPTY_PAGE_CONTENT)
    rep_empty = _run_case("<a id='0-0' box='[0.1, 0.1, 0.9, 0.9]'></a>\n", None)
    assert rep_empty["overall_status"] == "HARD_FAIL"
    assert any(iss["code"] == "EMPTY_PAGE_CONTENT" for iss in rep_empty["pages"]["0"]["hard_issues"])

    # 2. Marginalia-only page against dense scaffold -> HARD_FAIL (OMITTED_SHORT_PAGE_TEXT)
    rep_marg = _run_case("<a id='0-0' box='[0.1, 0.90, 0.2, 0.95]'></a>\n<:: 12 : marginalia ::>\n", scaf_dense)
    assert rep_marg["overall_status"] == "HARD_FAIL"
    assert any(iss["code"] in {"OMITTED_SHORT_PAGE_TEXT", "TRUNCATED_PAGE_TEXT"} for iss in rep_marg["pages"]["0"]["hard_issues"])

    # 3. False TRANG TRỐNG when scaffold has dense text or 13-cell ruled grid -> HARD_FAIL (FALSE_BLANK_PAGE)
    rep_fb_text = _run_case("<!-- TRANG TRỐNG - ĐÃ XÁC MINH -->\n", scaf_dense)
    assert rep_fb_text["overall_status"] == "HARD_FAIL"
    assert any(iss["code"] == "FALSE_BLANK_PAGE" for iss in rep_fb_text["pages"]["0"]["hard_issues"])

    rep_fb_grid = _run_case("<!-- TRANG TRỐNG - ĐÃ XÁC MINH -->\n", scaf_grid)
    assert rep_fb_grid["overall_status"] == "HARD_FAIL"
    assert any(iss["code"] == "FALSE_BLANK_PAGE" for iss in rep_fb_grid["pages"]["0"]["hard_issues"])

    # True blank page with empty scaffold -> PASS
    rep_true_blank = _run_case("<!-- TRANG TRỐNG - ĐÃ XÁC MINH -->\n", scaf_blank)
    assert rep_true_blank["overall_status"] == "PASS"

    # 4. Leaked chain-of-thought -> HARD_FAIL (MODEL_THOUGHT_LEAK); normal English "thought" -> PASS
    rep_leak1 = _run_case(
        "<a id='0-0' box='[0.1, 0.1, 0.9, 0.4]'></a>\n.94>thought CRITICAL INSTRUCTION 1: do not hallucinate\n",
        scaf_blank,
    )
    assert rep_leak1["overall_status"] == "HARD_FAIL"
    assert any(iss["code"] == "MODEL_THOUGHT_LEAK" for iss in rep_leak1["pages"]["0"]["hard_issues"])

    rep_leak2 = _run_case(
        "<a id='0-0' box='[0.1, 0.1, 0.9, 0.4]'></a>\n.ểm-thought I have received the image. Now I need to generate markdown.\n",
        scaf_blank,
    )
    assert rep_leak2["overall_status"] == "HARD_FAIL"
    assert any(iss["code"] == "MODEL_THOUGHT_LEAK" for iss in rep_leak2["pages"]["0"]["hard_issues"])

    rep_normal = _run_case(
        "<a id='0-0' box='[0.1, 0.1, 0.9, 0.4]'></a>\nThe author thought deeply about this theory and wrote two chapters.\n",
        scaf_blank,
    )
    assert rep_normal["overall_status"] == "PASS"

    # 5. Truncated prose (~120 chars vs ~800 chars in 15-line scaffold) -> HARD_FAIL (TRUNCATED_PAGE_TEXT)
    rep_trunc = _run_case(
        "<a id='0-0' box='[0.1, 0.08, 0.88, 0.25]'></a>\n"
        + " ".join(f"Dòng nội dung thứ {i} ngắn gọn" for i in range(1, 7)) + "\n",
        scaf_dense,
    )
    assert rep_trunc["overall_status"] == "HARD_FAIL"
    assert any(iss["code"] in {"TRUNCATED_PAGE_TEXT", "OMITTED_SHORT_PAGE_TEXT"} for iss in rep_trunc["pages"]["0"]["hard_issues"])

    # 6. 13-cell ruled grid in scaffold omitted from HTML table -> HARD_FAIL (MISSING_RULED_TABLE)
    rep_no_tbl = _run_case(
        "<a id='0-0' box='[0.1, 0.1, 0.9, 0.3]'></a>\nChỉ chép văn bản bình thường và bỏ qua hoàn toàn lá số 12 cung.\n",
        scaf_grid,
    )
    assert rep_no_tbl["overall_status"] == "HARD_FAIL"
    assert any(iss["code"] == "MISSING_RULED_TABLE" for iss in rep_no_tbl["pages"]["0"]["hard_issues"])

    # 7. TOC page with dot leaders converted cleanly into HTML <table> without dots -> PASS (no false TRUNCATED_PAGE_TEXT)
    toc_lines = [
        {
            "box": [0.10, 0.08 + i * 0.05, 0.88, 0.11 + i * 0.05],
            "text": f"Mục lục chương {i + 1} ............................................................ {100 + i}",
            "conf": 0.99,
        }
        for i in range(12)
    ]
    scaf_toc = tmp_path / "toc.scaffold.json"
    cv_grounding.write_scaffold_json(
        {"page_id": 0, "text_source": "pdf_native", "lines": toc_lines, "tables": [], "visual_blobs": [], "blocks": []},
        scaf_toc,
    )
    toc_rows = "\n".join(
        f"<tr><td id='0-c{i * 2}'>Mục lục chương {i + 1}</td><td id='0-c{i * 2 + 1}'>{100 + i}</td></tr>"
        for i in range(12)
    )
    rep_toc = _run_case(
        f"<a id='0-0' box='[0.10, 0.08, 0.88, 0.72]'></a>\n<table id='0-t0'>\n{toc_rows}\n</table>\n",
        scaf_toc,
    )
    assert rep_toc["overall_status"] == "PASS"

    # 8. Pure geometric OpenCV mode (use_ocr=False) masks scanned prose without RapidOCR and emits zero OCR hints
    scan_img = np.full((1100, 800, 3), 255, dtype=np.uint8)
    for idx in range(8):
        cv2.putText(
            scan_img,
            f"Scanned line {idx + 1}: pure Gemini Neon Vision reads this directly.",
            (60, 120 + idx * 80),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.70,
            (20, 20, 20),
            2,
            cv2.LINE_AA,
        )
    scan_path = tmp_path / "pure_vision_scan.png"
    cv2.imwrite(str(scan_path), scan_img)
    scaf_pure = cv_grounding.analyze_page_image(scan_path, page_id=0, use_ocr=False)
    assert scaf_pure["text_source"] == "ink_projection_fallback"
    assert len(scaf_pure["lines"]) >= 6
    assert scaf_pure["visual_blobs"] == []
    assert scaf_pure["dark_ratio"] > 0.004
    prompt_block = cv_grounding.format_scaffold_for_prompt(scaf_pure)
    assert "| hint:" not in prompt_block

    # 9. Mojibake PDF text layer & repeated border spam helpers filter cleanly
    is_ctrl, is_tcvn = ade_grounding.is_corrupt_pdf_text_layer("L\x03O\u0b53L\x03QK\u0b5fQ\x03WK\u0b57\x03U\u0b63QJ")
    assert is_ctrl is True and is_tcvn is False
    assert ade_grounding.extract_visible_body_chars("TTTTTTTTTTTTTTTTTTTTT\nNội dung thật") == len("Nộidungthật")

    # 10. Real HTML/ADE tags are stripped while literal angle-bracket prose (e.g. `<chú: ...>`) is preserved
    html_sample = (
        "<!DOCTYPE html><a id='0-1' box='[0,0,1,1]'></a>"
        "<table id=\"t1\"><tr><td colspan='2'>Ô</td></tr></table><br/>"
    )
    assert ade_grounding.extract_visible_body_chars(html_sample) == 1
    prose_sample = '<chú: Dĩ phúc đức tam mới là "Nhân quả" cung vị> <đào hoa tinh> <note: see page 5>'
    assert ade_grounding.extract_visible_body_chars(prose_sample) > 50

    # 11. Cached degenerate 2-cell/3-cell camera-margin pseudo-table with has_diagonal_overlay=True
    # must NOT falsely require a figure on plain-text prose, while a genuine 13-cell ruled grid
    # with diagonal overlay still requires `<:: ... : figure ::>`.
    scaf_fake_tbl = tmp_path / "fake_camera_tbl.scaffold.json"
    cv_grounding.write_scaffold_json(
        {
            "page_id": 0,
            "text_source": "ink_projection_fallback",
            "lines": [],
            "tables": [
                {
                    "table_index": 0,
                    "grid_type": "ruled",
                    "box": [0.029, 0.281, 0.970, 0.946],
                    "rows": 2,
                    "cols": 1,
                    "row_edges": [0.281, 0.910, 0.946],
                    "col_edges": [0.029, 0.970],
                    "has_diagonal_overlay": True,
                    "cells": [
                        {"row": 0, "col": 0, "rowspan": 1, "colspan": 1, "box": [0.029, 0.281, 0.970, 0.910]},
                        {"row": 1, "col": 0, "rowspan": 1, "colspan": 1, "box": [0.029, 0.910, 0.970, 0.946]},
                    ],
                },
                {
                    "table_index": 1,
                    "grid_type": "ruled",
                    "box": [0.004, 0.624, 0.975, 0.985],
                    "rows": 2,
                    "cols": 2,
                    "row_edges": [0.624, 0.940, 0.985],
                    "col_edges": [0.004, 0.500, 0.975],
                    "has_diagonal_overlay": True,
                    "cells": [
                        {"row": 0, "col": 0, "rowspan": 1, "colspan": 2, "box": [0.004, 0.624, 0.975, 0.940]},
                        {"row": 1, "col": 0, "rowspan": 1, "colspan": 1, "box": [0.004, 0.940, 0.500, 0.985]},
                        {"row": 1, "col": 1, "rowspan": 1, "colspan": 1, "box": [0.500, 0.940, 0.975, 0.985]},
                    ],
                },
            ],
            "visual_blobs": [],
            "blocks": [],
        },
        scaf_fake_tbl,
    )
    rep_fake = _run_case(
        "<a id='0-0' box='[0.08, 0.08, 0.90, 0.85]'></a>\n"
        "Trang văn bản thuần túy chụp sách trên nền bàn tối, hoàn toàn không có bảng biểu hay sơ đồ.\n",
        scaf_fake_tbl,
    )
    assert rep_fake["overall_status"] == "PASS"

    png_diag = _draw_tuvi_grid(tmp_path / "grid_diag_qa.png", open_outer=False, diagonal=True)
    scaf_diag = tmp_path / "grid_diag.scaffold.json"
    cv_grounding.write_scaffold_json(
        cv_grounding.analyze_page_image(png_diag, page_id=0, use_ocr=False),
        scaf_diag,
    )
    rep_diag_missing_fig = _run_case(
        "<a id='0-0' box='[0.10, 0.12, 0.90, 0.72]'></a>\n"
        "<table id='0-t0'><tr><td id='0-1'>Tý</td><td id='0-2'>Sửu</td></tr></table>\n",
        scaf_diag,
    )
    assert rep_diag_missing_fig["overall_status"] == "SOFT_REJECT"
    assert any("đường chéo/mũi tên" in iss["detail"] for iss in rep_diag_missing_fig["pages"]["0"]["soft_issues"])


def test_camera_margin_fake_table_rejected_and_prose_lines_preserved(tmp_path: Path):
    """Camera-photographed prose pages with dark desk margins and a footer rule must not become fake ruled tables."""
    h, w = 1200, 900
    img = np.full((h, w, 3), 248, dtype=np.uint8)
    # Dark outer desk margins on left, right, and bottom (thin vertical edges + bottom desk strip)
    img[:, :9] = 25
    img[:, w - 9:] = 25
    img[h - 30:, :] = 25
    # Thin horizontal footer rule spanning page width
    cv2.line(img, (8, 1110), (w - 8, 1110), (30, 30, 30), 3)
    # Slanted crease / shadow strokes near outer border
    cv2.line(img, (35, 360), (260, 560), (60, 60, 60), 2)
    cv2.line(img, (640, 420), (860, 650), (60, 60, 60), 2)
    # Normal prose lines inside the page
    for idx in range(8):
        cv2.putText(
            img,
            f"Paragraph line {idx + 1}: plain prose page on a dark photographed desk.",
            (70, 140 + idx * 95),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.68,
            (25, 25, 25),
            2,
            cv2.LINE_AA,
        )
    path = tmp_path / "camera_prose_footer.png"
    cv2.imwrite(str(path), img)
    scaf = cv_grounding.analyze_page_image(path, page_id=0, use_ocr=False)
    assert scaf["tables"] == []
    assert len(scaf["lines"]) >= 6


def test_photocopied_subheader_faint_column_rule_not_flagged_as_arrow_while_floating_arrow_detected(tmp_path: Path):
    """Broken/faded sub-header table column rules must not trigger arrow_cross_count, while genuine floating arrows still do."""
    # Case A: 10-row almanac table with a merged top super-header and a faded/broken interior column divider
    h, w = 2200, 1600
    img = np.full((h, w, 3), 255, dtype=np.uint8)
    top, bot, left, right = 200, 2000, 160, 1440
    row_ys = [int(top + (bot - top) * i / 10) for i in range(11)]
    for y in row_ys:
        cv2.line(img, (left, y), (right, y), (20, 20, 20), 3)
    for x in (left, 460, 1080, right):
        cv2.line(img, (x, top), (x, bot), (20, 20, 20), 3)
    # Faded/broken sub-column divider at x=770 starting below merged super-header (rows 2..8, dashed gaps -> cov ~0.32, span ~0.62)
    for seg_r in (2, 4, 6, 7):
        cv2.line(img, (770, row_ys[seg_r] + 10), (770, row_ys[seg_r + 1] - 10), (25, 25, 25), 2)
    almanac_path = tmp_path / "almanac_faint_col.png"
    cv2.imwrite(str(almanac_path), img)
    scaf = cv_grounding.analyze_page_image(almanac_path, page_id=0, use_ocr=False)
    ruled = [t for t in scaf["tables"] if t.get("grid_type") == "ruled"]
    assert len(ruled) == 1
    assert ruled[0]["arrow_cross_count"] == 0
    assert ruled[0]["has_diagonal_overlay"] is False

    # Case B: 4x4 Tử Vi 13-cell chart with a short floating vertical arrow crossing 1 interior divider (H.41/H.42 style)
    tuvi_path = _draw_tuvi_grid(tmp_path / "tuvi_floating_arrow.png", open_outer=False, diagonal=False)
    tv_img = cv2.imread(str(tuvi_path))
    cv2.line(tv_img, (190, 240), (190, 430), (0, 0, 0), 3)
    cv2.imwrite(str(tuvi_path), tv_img)
    scaf_tv = cv_grounding.analyze_page_image(tuvi_path, page_id=0, use_ocr=False)
    assert len(scaf_tv["tables"]) == 1
    assert len(scaf_tv["tables"][0]["cells"]) == 13
    assert scaf_tv["tables"][0]["arrow_cross_count"] == 1
    assert scaf_tv["tables"][0]["has_diagonal_overlay"] is True






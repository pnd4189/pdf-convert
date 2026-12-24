"""Tests for the hybrid pipeline: 2-up presplit, Tier 0 native text, repair of split books, resource guard."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import cv2
import fitz
import numpy as np
import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

import agy_batch_cli as cli
from lib import local_tier_runner, pdf_preprocessors, render_guard

PROSE = [f"Paragraph line {i} with enough words to look like real book text." for i in range(1, 9)]


@pytest.fixture(autouse=True)
def _isolated_runtime(tmp_path, monkeypatch):
    """No local OCR runtime and an idle machine, whatever the test host is doing."""
    monkeypatch.setattr(local_tier_runner, "LLAMA_SERVER_BIN", tmp_path / "missing" / "llama-server")
    monkeypatch.setattr(render_guard, "should_yield", lambda **_: (False, ""))


def _run(argv: list[str], capsys) -> tuple[int, dict]:
    capsys.readouterr()
    rc = cli.main(argv)
    return rc, json.loads(capsys.readouterr().out)


def _write_lines(page: fitz.Page, x: float, y: float, lines: list[str], size: float = 11) -> None:
    for i, line in enumerate(lines):
        page.insert_text((x, y + i * 16), line, fontsize=size)


def _digital_book(path: Path, pages: int) -> Path:
    doc = fitz.open()
    for n in range(pages):
        _write_lines(doc.new_page(width=595, height=842), 72, 90, [f"Page {n + 1} opening sentence of the book.", *PROSE])
    doc.save(str(path))
    return path


def _scan_page(doc: fitz.Document, width: float, height: float, halves: list[str]) -> None:
    """Add an image-only page whose equal-width halves carry the given words."""
    img = np.full((int(height * 2), int(width * 2), 3), 255, np.uint8)
    step = img.shape[1] // len(halves)
    for i, word in enumerate(halves):
        for row in range(10):
            cv2.putText(img, f"{word} {row}", (i * step + 80, 200 + row * 110), cv2.FONT_HERSHEY_SIMPLEX, 2.4, (0, 0, 0), 5)
    ok, png = cv2.imencode(".png", img)
    assert ok
    doc.new_page(width=width, height=height).insert_image(fitz.Rect(0, 0, width, height), stream=png.tobytes())


def _spread_scan(path: Path, spreads: int = 2) -> Path:
    doc = fitz.open()
    _scan_page(doc, 420, 595, ["COVER"])
    for _ in range(spreads):
        _scan_page(doc, 842, 595, ["LEFT", "RIGHT"])
    doc.save(str(path))
    return path


def _plan(pdf: Path, tmp_path: Path, capsys, *extra: str) -> tuple[int, dict]:
    return _run(
        ["plan", "--file", str(pdf), "--output-dir", str(tmp_path / "out"), "--state-root", str(tmp_path / "state"), *extra],
        capsys,
    )


def _entry(tmp_path: Path) -> dict:
    docs = json.loads((tmp_path / "state" / cli.STATE_FILENAME).read_text(encoding="utf-8"))["documents"]
    assert len(docs) == 1
    return next(iter(docs.values()))


def test_plan_splits_scanned_spreads_and_leaves_the_original_untouched(tmp_path: Path, capsys):
    pdf = _spread_scan(tmp_path / "sach-scan.pdf")
    before = pdf.read_bytes()
    rc, summary = _plan(pdf, tmp_path, capsys)
    assert rc == 0
    assert summary["pending_pages"] == 5  # cover + 2 spreads x 2 halves
    entry = _entry(tmp_path)
    assert (entry["orig_pages"], entry["spread_pages"], entry["source_pages"]) == (3, 2, 5)
    assert entry["split_direction"] == "ltr"
    with fitz.open(entry["source"]) as split:
        assert [round(p.rect.width) for p in split] == [420, 421, 421, 421, 421]
    assert pdf.read_bytes() == before


def test_digital_spread_splits_in_reading_order_and_slides_stay_whole(tmp_path: Path):
    spread = fitz.open()
    page = spread.new_page(width=842, height=595)
    _write_lines(page, 40, 80, ["LEFT page text line one", "LEFT page text line two"])
    _write_lines(page, 470, 80, ["RIGHT page text line one", "RIGHT page text line two"])
    spread.save(str(tmp_path / "spread.pdf"))
    res = pdf_preprocessors.presplit_2up_spreads(tmp_path / "spread.pdf", tmp_path / "split.pdf")
    assert res["split_performed"] and res["direction"] == "ltr"
    with fitz.open(tmp_path / "split.pdf") as split:
        texts = [p.get_text() for p in split]
    assert "LEFT" in texts[0] and "RIGHT" not in texts[0]
    assert "RIGHT" in texts[1] and "LEFT" not in texts[1]

    slides = fitz.open()
    for n in range(4):
        slide = slides.new_page(width=960, height=540)
        slide.insert_text((120, 90), f"Slide {n + 1}: a headline that runs across the middle of the page", fontsize=26)
        _write_lines(slide, 120, 160, ["Short bullet", "Another bullet"])
    slides.save(str(tmp_path / "slides.pdf"))
    assert not pdf_preprocessors.presplit_2up_spreads(tmp_path / "slides.pdf", tmp_path / "x.pdf")["split_performed"]


def test_failed_presplit_stops_the_book_instead_of_reading_unsplit_spreads(tmp_path: Path, capsys, monkeypatch):
    pdf = _spread_scan(tmp_path / "sach-scan.pdf")
    real = pdf_preprocessors.presplit_2up_spreads

    def boom(*_a, **_k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(pdf_preprocessors, "presplit_2up_spreads", boom)
    rc, summary = _plan(pdf, tmp_path, capsys)
    assert rc == 0
    assert summary["books"][0]["status"] == "presplit_failed"
    assert _entry(tmp_path)["status"] == "failed"
    rc, job = _run(["next-slice", "--state-root", str(tmp_path / "state")], capsys)
    assert job == {"status": "done", "failed_books": 1, "temp_bytes": 0}

    monkeypatch.setattr(pdf_preprocessors, "presplit_2up_spreads", real)
    _plan(pdf, tmp_path, capsys, "--retry-failed")
    assert (_entry(tmp_path)["status"], _entry(tmp_path)["source_pages"]) == ("pending", 5)


def test_book_in_progress_keeps_its_page_numbering(tmp_path: Path, capsys):
    pdf = _spread_scan(tmp_path / "sach-scan.pdf")
    _plan(pdf, tmp_path, capsys, "--no-presplit")
    _run(["next-slice", "--state-root", str(tmp_path / "state"), "--no-local-ocr"], capsys)
    assert _entry(tmp_path)["parts"]
    _plan(pdf, tmp_path, capsys)
    entry = _entry(tmp_path)
    assert entry["source_pages"] == 3 and "presplit_source" not in entry

    # The other way round: a split book stays split on every later plan.
    other = tmp_path / "other"
    other.mkdir()
    _plan(pdf, other, capsys)
    _run(["next-slice", "--state-root", str(other / "state"), "--no-local-ocr"], capsys)
    _plan(pdf, other, capsys, "--no-presplit")
    assert _entry(other)["source_pages"] == 5


def test_no_presplit_undoes_a_split_that_has_not_started(tmp_path: Path, capsys):
    pdf = _spread_scan(tmp_path / "sach-scan.pdf")
    _plan(pdf, tmp_path, capsys)
    _plan(pdf, tmp_path, capsys, "--no-presplit")
    entry = _entry(tmp_path)
    assert (entry["source"], entry["source_pages"]) == (str(pdf), 3)
    assert "presplit_source" not in entry


def test_local_pass_finishes_a_digital_book_without_any_model(tmp_path: Path, capsys):
    pdf = _digital_book(tmp_path / "digital.pdf", 3)
    rc, res = _run(
        ["local-pass", "--file", str(pdf), "--output-dir", str(tmp_path / "out"), "--state-root", str(tmp_path / "state")],
        capsys,
    )
    assert rc == 0
    assert (res["status"], res["tier0_promoted"], res["tier1_enabled"]) == ("book_complete", 3, False)
    data = json.loads((tmp_path / "out" / "digital.json").read_text(encoding="utf-8"))
    assert data["metadata"]["page_count"] == 3
    assert (tmp_path / "out" / "digital.md").read_text(encoding="utf-8") == data["markdown"]
    for n in range(3):
        assert f"Page {n + 1} opening sentence of the book." in data["markdown"]
    assert all(line in data["markdown"] for line in PROSE)
    _, status = _run(["status", "--state-root", str(tmp_path / "state"), "--json"], capsys)
    assert status["temp_bytes"] == 0 and status["health"].startswith("DONE")


def test_next_slice_finishes_digital_pages_first_and_sends_only_the_rest(tmp_path: Path, capsys):
    doc = fitz.open()
    for n in range(2):
        _write_lines(doc.new_page(width=595, height=842), 72, 90, [f"Digital page {n + 1} of the book.", *PROSE])
    _scan_page(doc, 595, 842, ["SCAN"])
    pdf = tmp_path / "mixed.pdf"
    doc.save(str(pdf))
    _plan(pdf, tmp_path, capsys)
    _, job = _run(["next-slice", "--state-root", str(tmp_path / "state")], capsys)
    assert (job["status"], job["source_pages"], job["part_completed_before"]) == ("slice", [3], 2)

    whole = tmp_path / "whole"
    whole.mkdir()
    _plan(_digital_book(whole / "digital.pdf", 2), whole, capsys)
    _, job = _run(["next-slice", "--state-root", str(whole / "state")], capsys)
    assert job["status"] == "done" and job["failed_books"] == 0
    assert (whole / "out" / "digital.json").is_file()


def test_finished_split_book_is_recognised_by_a_later_plan(tmp_path: Path, capsys):
    doc = fitz.open()
    for n in range(2):
        page = doc.new_page(width=842, height=595)
        _write_lines(page, 40, 80, [f"Left {n} {line}"[:50] for line in PROSE])
        _write_lines(page, 470, 80, [f"Right {n} {line}"[:50] for line in PROSE])
    pdf = tmp_path / "digital-spread.pdf"
    doc.save(str(pdf))
    _, res = _run(
        ["local-pass", "--file", str(pdf), "--output-dir", str(tmp_path / "out"), "--state-root", str(tmp_path / "state")],
        capsys,
    )
    assert (res["status"], res["total_pages"]) == ("book_complete", 4)
    for extra in ((), ("--dry-run",)):
        _, summary = _plan(pdf, tmp_path, capsys, *extra)
        assert summary["already_complete"] == 1, extra
    assert not list((tmp_path / "state" / "presplit").iterdir())


def test_repair_compares_a_split_book_with_the_same_split(tmp_path: Path, capsys):
    doc = fitz.open()
    for n in range(2):
        page = doc.new_page(width=842, height=595)
        _write_lines(page, 40, 80, [f"Left {n} {line}"[:50] for line in PROSE])
        _write_lines(page, 470, 80, [f"Right {n} {line}"[:50] for line in PROSE])
    pdf = tmp_path / "digital-spread.pdf"
    doc.save(str(pdf))
    _run(
        ["local-pass", "--file", str(pdf), "--output-dir", str(tmp_path / "out"), "--state-root", str(tmp_path / "state")],
        capsys,
    )
    repair = ["repair", "--file", str(pdf), "--existing-json", str(tmp_path / "out" / "digital-spread.json"),
              "--state-root", str(tmp_path / "repair-state")]
    _, dry = _run([*repair, "--dry-run"], capsys)
    assert (dry["total_pages"], dry["salvaged_pages"], dry["already_healthy"]) == (4, 4, True)
    _, planned = _run(repair, capsys)
    assert (planned["total_pages"], planned["salvaged_pages"]) == (4, 4)


@pytest.mark.parametrize(("layout", "reason"), [("columns", "multi_column_layout"), ("rotated", "vertical_or_rotated_text")])
def test_tier0_leaves_layouts_it_would_misorder_to_vision(tmp_path: Path, capsys, layout: str, reason: str):
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    if layout == "columns":
        for k in range(4):
            words = "prose that wraps inside its own column and never crosses over to the other side of the page"
            page.insert_textbox((50, 80 + k * 130, 280, 200 + k * 130), f"Left paragraph {k}: {words} {words}", fontsize=11)
            page.insert_textbox((315, 87 + k * 130, 545, 207 + k * 130), f"Right paragraph {k}: {words} {words}", fontsize=11)
    else:
        for i in range(6):
            page.insert_text((100 + i * 30, 700), f"Rotated line {i} of the page text", rotate=90, fontsize=11)
    pdf = tmp_path / f"{layout}.pdf"
    doc.save(str(pdf))
    _, res = _run(
        ["local-pass", "--file", str(pdf), "--output-dir", str(tmp_path / "out"), "--state-root", str(tmp_path / "state")],
        capsys,
    )
    assert res["status"] == "needs_neon"
    assert res["escalated_reasons"] == {"0": reason}


def test_scans_skip_local_rendering_when_tier1_is_missing(tmp_path: Path, capsys, monkeypatch):
    pdf = _spread_scan(tmp_path / "sach-scan.pdf")
    monkeypatch.setattr(
        local_tier_runner, "build_tier0_ade_markdown", lambda *_a, **_k: pytest.fail("a scan reached Tier 0")
    )
    _, res = _run(
        ["local-pass", "--file", str(pdf), "--output-dir", str(tmp_path / "out"), "--state-root", str(tmp_path / "state")],
        capsys,
    )
    assert (res["status"], res["remaining_neon_pages"]) == ("needs_neon", 5)
    assert set(res["escalated_reasons"].values()) == {"scan_without_tier1"}
    _, job = _run(["next-slice", "--state-root", str(tmp_path / "state"), "--all-neon"], capsys)
    assert job["status"] == "slice" and job["role"] == "heavy_vision"


def test_tier1_needs_runtime_and_known_language(tmp_path: Path, monkeypatch):
    assert not cli._tier1_usable({"lang_known": True})
    binary = tmp_path / "llama-server"
    binary.touch()
    monkeypatch.setattr(local_tier_runner, "LLAMA_SERVER_BIN", binary)
    assert cli._tier1_usable({"lang_known": True})
    assert not cli._tier1_usable({"lang_known": False})
    assert cli._tier1_usable({"lang_known": False}, lang_given=True)
    scan = _spread_scan(tmp_path / "trung_chau.pdf", spreads=1)
    assert not pdf_preprocessors.triage_pdf(scan)["lang_known"]
    assert pdf_preprocessors.triage_pdf(scan, filename_hint="中州派.pdf")["lang_known"]


def test_tier0_only_keeps_tier1_off_for_the_whole_book(tmp_path: Path, capsys, monkeypatch):
    pdf = _spread_scan(tmp_path / "sach-scan.pdf")
    monkeypatch.setattr(cli, "_tier1_usable", lambda *_a, **_k: True)
    monkeypatch.setattr(local_tier_runner, "build_tier1_ade_markdown", lambda *_a, **_k: pytest.fail("Tier 1 ran"))
    _, res = _run(
        ["local-pass", "--file", str(pdf), "--output-dir", str(tmp_path / "out"), "--state-root", str(tmp_path / "state"),
         "--tier0-only", "--max-local-pages", "0"],
        capsys,
    )
    assert (res["status"], res["tier1_enabled"]) == ("needs_neon", False)
    _plan(pdf, tmp_path, capsys)
    _, job = _run(["next-slice", "--state-root", str(tmp_path / "state"), "--all-neon"], capsys)
    assert job["status"] == "slice" and job["part_completed_before"] == 0


def test_tier0_only_pass_does_not_wait_for_a_render(tmp_path: Path, capsys, monkeypatch):
    monkeypatch.setattr(render_guard, "should_yield", lambda **_: (True, "render active"))
    pdf = _digital_book(tmp_path / "book.pdf", 2)
    rc, out = _run(["local-pass", "--file", str(pdf), "--output-dir", str(tmp_path / "out"),
                    "--state-root", str(tmp_path / "state"), "--tier0-only", "--max-local-pages", "0"], capsys)
    assert rc == 0 and out["status"] == "book_complete"


def test_chart_table_keeps_its_merged_centre_and_the_title_above_it(tmp_path: Path, capsys):
    """A 4x4 chart whose 2x2 centre is one cell, with a title touching its top edge."""
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    x0, y0, w, h = 60, 200, 100, 60
    for r in range(4):
        for c in range(4):
            if r in (1, 2) and c in (1, 2):
                continue
            page.draw_rect(fitz.Rect(x0 + c * w, y0 + r * h, x0 + (c + 1) * w, y0 + (r + 1) * h))
            page.insert_text((x0 + c * w + 8, y0 + r * h + 20), f"cell {r}{c}", fontsize=11)
    page.insert_text((x0 + w + 8, y0 + h + 20), "centre", fontsize=11)
    page.insert_text((x0, y0 - 4), "Chart title", fontsize=11)
    _write_lines(page, 60, 500, PROSE)
    pdf = tmp_path / "chart.pdf"
    doc.save(pdf)
    rc, out = _run(["local-pass", "--file", str(pdf), "--output-dir", str(tmp_path / "out"), "--state-root", str(tmp_path / "state"),
                    "--tier0-only", "--max-local-pages", "0"], capsys)
    assert (rc, out["status"]) == (0, "book_complete"), out
    md = (tmp_path / "out" / "chart.md").read_text(encoding="utf-8")
    assert md.count("Chart title") == 1 and md.index("Chart title") < md.index("<table")
    rows = [re.findall(r"<t[hd] id='[^']+'([^>]*)>([^<]*)<", row) for row in re.findall(r"<tr>(.*?)</tr>", md)]
    assert [len(r) for r in rows] == [4, 3, 2, 4]
    assert rows[1][1] == (" colspan='2' rowspan='2'", "centre")
    assert [text for _, text in rows[2]] == ["cell 20", "cell 23"] and rows[2][0][0] == ""


def test_grid_with_an_empty_outer_row_goes_to_the_vision_model():
    """A dotted arrow drawn above a chart adds an empty row, so the detected grid no longer matches the picture."""
    def table(texts):
        cells = [[(60 * c, 40 * r, 60 * c + 60, 40 * r + 40) for c in range(3)] for r in range(len(texts))]
        return SimpleNamespace(bbox=(0, 0, 180, 40 * len(texts)), extract=lambda: texts, rows=[SimpleNamespace(cells=row) for row in cells])

    body = [["a", "b", "c"], ["d", "", "e"]]
    build = local_tier_runner._build_html_table_from_fitz
    assert build(table(body), 0, 0, 595, 842)[0].count("<tr>") == 2
    assert build(table([["", "", ""], *body]), 0, 0, 595, 842)[0] is None
    assert build(table([*body, ["", None, ""]]), 0, 0, 595, 842)[0] is None


def test_shuffled_line_pieces_are_read_left_to_right():
    """Some PDFs store one printed line as several pieces, last piece first."""
    pieces = [((100, 10, 160, 22), "third"), ((10, 10, 60, 22), "first"), ((60, 11, 100, 23), "second"), ((10, 30, 60, 42), "next line"), ((300, 30, 360, 42), "far column")]
    assert local_tier_runner._visual_lines(pieces) == ["firstsecondthird", "next line", "far column"]


def test_guard_only_targets_llama_servers_of_this_skill(monkeypatch):
    own = f"{render_guard.LOCAL_OCR_ROOT}/bin/llama-b13597/llama-server -m x.gguf"
    listing = f"  PID COMMAND ARGS\n  101 llama-server {own}\n  102 llama-server /opt/other/llama-server -m y.gguf\n"
    monkeypatch.setattr(render_guard.subprocess, "check_output", lambda *_a, **_k: listing)
    assert render_guard.own_llama_server_pids() == [101]

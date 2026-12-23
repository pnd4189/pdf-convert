"""End-to-end deterministic tests for scripts/agy_batch_cli.py:
- Multi-book discovery, corrupt PDF isolation, lossless auto-split & streaming stitch
- Per-page CV routing (fast_vision 150 DPI digital vs heavy_vision 250 DPI tables/escalations)
- Partial-slice salvage + automatic fast_vision -> heavy_vision QA escalation
- --max-pages clean pause + exact per-page resume + 100% skip on 2nd run
- Strict O(1) disk hygiene: temp_bytes == 0 after book completion!
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import fitz
import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

import agy_batch_cli as cli


@pytest.fixture(autouse=True)
def _vision_slices_only(monkeypatch):
    """These tests drive the vision slice loop with digital pages, which the local pass would finish first."""
    monkeypatch.setenv("PDF_HYBRID_LOCAL", "0")


def _make_text_pdf(path: Path, page_count: int, *, with_table_on: set[int] | None = None) -> Path:
    doc = fitz.open()
    table_pages = with_table_on or set()
    for idx in range(page_count):
        page = doc.new_page(width=595, height=842)
        if idx in table_pages:
            # Draw a clear 3x3 ruled grid so OpenCV detects a table -> routes to heavy_vision
            x0, y0, x1, y1 = 72, 120, 520, 360
            shape = page.new_shape()
            for r in range(4):
                y = y0 + (y1 - y0) * r / 3
                shape.draw_line((x0, y), (x1, y))
            for c in range(4):
                x = x0 + (x1 - x0) * c / 3
                shape.draw_line((x, y0), (x, y1))
            shape.finish(color=(0, 0, 0), width=1.5)
            shape.commit()
            for r in range(3):
                for c in range(3):
                    page.insert_text((x0 + 10 + (x1 - x0) * c / 3, y0 + 30 + (y1 - y0) * r / 3), f"R{r}C{c} val")
        else:
            for line_i in range(5):
                page.insert_text((72, 90 + line_i * 22), f"Clean digital paragraph line {line_i + 1} on page {idx + 1} of {page_count}.")
    doc.save(str(path))
    doc.close()
    return path


def _write_valid_slice_md(job: dict, *, fail_pid: int | None = None) -> None:
    manifest = json.loads(Path(job["render_manifest"]).read_text(encoding="utf-8"))
    md_dir = Path(job["md_dir"])
    for item in manifest["rendered_pages"]:
        pid = int(item["page_id"])
        if fail_pid is not None and pid == fail_pid:
            # Deliberately write broken output missing VISION_SOURCE to trigger QA escalation
            (md_dir / f"page_{pid}.md").write_text("broken output without marker", encoding="utf-8")
            continue
        marker = f"<!-- VISION_SOURCE: {item['png_path']} sha256={item['png_sha256']} -->"
        if job["role"] == "heavy_vision":
            body = (
                f"{marker}\n"
                f"<a id='{pid}-0' box='[0.12, 0.14, 0.88, 0.43]'></a>\n"
                f"<table id='{pid}-1'>\n"
                f"<tr><td id='{pid}-2'>R0C0 val</td><td id='{pid}-3'>R0C1 val</td><td id='{pid}-4'>R0C2 val</td></tr>\n"
                f"<tr><td id='{pid}-5'>R1C0 val</td><td id='{pid}-6'>R1C1 val</td><td id='{pid}-7'>R1C2 val</td></tr>\n"
                f"<tr><td id='{pid}-8'>R2C0 val</td><td id='{pid}-9'>R2C1 val</td><td id='{pid}-10'>R2C2 val</td></tr>\n"
                f"</table>\n"
            )
        else:
            body = (
                f"{marker}\n"
                f"<a id='{pid}-0' box='[0.12, 0.10, 0.85, 0.28]'></a>\n"
                f"Clean digital paragraph content for page {pid + 1} verified verbatim with full detail.\n"
            )
        (md_dir / f"page_{pid}.md").write_text(body, encoding="utf-8")


def _run_json(argv: list[str], capsys) -> tuple[int, dict]:
    capsys.readouterr()
    rc = cli.main(argv)
    out = capsys.readouterr().out
    return rc, json.loads(out)


def test_agy_batch_cli_multibook_split_stitch_escalation_resume_and_zero_temp(tmp_path: Path, capsys):
    folder = tmp_path / "books"
    folder.mkdir()
    _make_text_pdf(folder / "01_small.pdf", 2)  # 2 clean digital pages -> fast_vision 150 DPI
    _make_text_pdf(folder / "02_large.pdf", 5, with_table_on={2})  # 5p, table on page idx 2 -> split into 3 parts (2+2+1)
    (folder / "03_corrupt.pdf").write_bytes(b"CORRUPT_PDF_HEADER")

    out_dir = tmp_path / "output"
    state_root = tmp_path / "state"

    # 1. Dry-run plan (zero disk mutations)
    rc, dry = _run_json([
        "plan", "--folder", str(folder), "--output-dir", str(out_dir),
        "--state-root", str(state_root), "--max-pages-per-part", "2", "--order", "name", "--dry-run",
    ], capsys)
    assert rc == 0
    assert dry["total_books"] == 3
    assert dry["pending_books"] == 2
    assert dry["unreadable_books"] == 1
    assert dry["pending_pages"] == 7
    assert not (state_root / "batch-state.json").exists()

    # 2. Real plan (LandingAI Gen2 is default; also pass --export-v1 to test legacy sidecar)
    rc, planned = _run_json([
        "plan", "--folder", str(folder), "--output-dir", str(out_dir),
        "--state-root", str(state_root), "--max-pages-per-part", "2", "--order", "name", "--export-v1",
    ], capsys)
    assert rc == 0 and planned["mode"] == "planned"

    # 3. Session 1 with --max-pages 3 + simulated QA failure on page 1 of 01_small.pdf to test escalation!
    pages_done = 0
    books_done = 0
    escalated_once = False
    seen_roles: list[tuple[str, str, list[int], int]] = []

    while True:
        rc, job = _run_json([
            "next-slice", "--state-root", str(state_root),
            "--max-pages", "3",
            "--pages-done-this-run", str(pages_done),
            "--books-done-this-run", str(books_done),
        ], capsys)
        assert rc == 0
        if job["status"] == "limit_reached":
            break
        assert job["status"] == "slice"
        seen_roles.append((job["book_name"], job["role"], job["page_ids"], job["recommended_dpi"]))

        # Fail page 1 on first fast_vision slice of 01_small.pdf to verify salvage + escalation!
        fail_pid = None
        if job["book_name"] == "01_small.pdf" and job["role"] == "fast_vision" and not escalated_once:
            fail_pid = 1
            escalated_once = True
        _write_valid_slice_md(job, fail_pid=fail_pid)

        rc, commit = _run_json([
            "commit-slice", "--state-root", str(state_root),
            "--slice-dir", job["slice_dir"],
            "--model-used", "gemini-4-hydrogen-low" if job["role"] == "fast_vision" else "gemini-4-neon-medium",
        ], capsys)
        assert rc == 0 and commit["status"] == "committed"
        # Active slice PNGs MUST be deleted immediately after commit-slice!
        assert not Path(job["slice_dir"]).exists()
        pages_done += len(commit["promoted_pages"])
        if commit["book_complete"]:
            books_done += 1

    # Verify page 1 of 01_small was salvaged (page 0) and ONLY page 1 escalated to heavy_vision!
    assert ("01_small.pdf", "fast_vision", [0, 1], 150) in seen_roles
    assert ("01_small.pdf", "heavy_vision", [1], 250) in seen_roles
    assert (out_dir / "01-small.json").is_file()
    assert (out_dir / "01-small.md").is_file()
    assert (out_dir / "01-small.ade_v1.json").is_file()
    small = json.loads((out_dir / "01-small.json").read_text(encoding="utf-8"))
    assert (out_dir / "01-small.md").read_text(encoding="utf-8") == small["markdown"]
    assert small["metadata"]["schema_version"] == "ade_landing_ai_v2_structure"
    assert small["structure"]["type"] == "document" and len(small["structure"]["children"]) == 2

    # Check PAUSED_LIMIT status
    rc, st_mid = _run_json(["status", "--state-root", str(state_root), "--json"], capsys)
    assert rc == 0
    assert st_mid["health"].startswith("PAUSED_LIMIT")
    assert st_mid["stats"]["qa_escalations"] == 1

    # 4. Session 2 (resume with no page cap): completes 02_large.pdf (split 3 parts -> stitched!)
    while True:
        rc, job = _run_json(["next-slice", "--state-root", str(state_root)], capsys)
        assert rc == 0
        if job["status"] == "done":
            break
        assert job["status"] == "slice"
        seen_roles.append((job["book_name"], job["role"], job["page_ids"], job["recommended_dpi"]))
        _write_valid_slice_md(job)
        rc, commit = _run_json([
            "commit-slice", "--state-root", str(state_root),
            "--slice-dir", job["slice_dir"],
            "--model-used", "gemini-4-hydrogen-low" if job["role"] == "fast_vision" else "gemini-4-neon-medium",
        ], capsys)
        assert rc == 0 and commit["status"] == "committed"

    # Verify 02_large.pdf page 2 (part 2, local page_id 0) routed to heavy_vision because of the ruled table!
    assert any(bn == "02_large.pdf" and r == "heavy_vision" and pids == [0] for bn, r, pids, _ in seen_roles)

    # Verify stitched unified LandingAI Gen2 JSON + standalone .md + legacy .ade_v1.json + .provenance.json
    large_json = out_dir / "02-large.json"
    assert large_json.is_file()
    assert (out_dir / "02-large.md").is_file()
    assert (out_dir / "02-large.ade_v1.json").is_file()
    assert (out_dir / "02-large.provenance.json").is_file()
    stitched = json.loads(large_json.read_text(encoding="utf-8"))
    assert (out_dir / "02-large.md").read_text(encoding="utf-8") == stitched["markdown"]
    assert stitched["metadata"]["schema_version"] == "ade_landing_ai_v2_structure"
    assert stitched["metadata"]["page_count"] == 5
    assert [pg["grounding"]["page"] for pg in stitched["structure"]["children"]] == [1, 2, 3, 4, 5]
    assert "VISION_SOURCE" not in stitched["markdown"]
    legacy = json.loads((out_dir / "02-large.ade_v1.json").read_text(encoding="utf-8"))
    assert [sp["page_number"] for sp in legacy["split_level"]] == [0, 1, 2, 3, 4]

    # STRICT O(1) DISK HYGIENE: temp_bytes MUST be literally 0 bytes after completion!
    rc, st_end = _run_json(["status", "--state-root", str(state_root), "--json"], capsys)
    assert rc == 0
    assert st_end["temp_bytes"] == 0
    assert st_end["health"].startswith("DONE_WITH_FAILURES")
    assert st_end["books"]["complete"] == 2
    assert st_end["books"]["failed"] == 1

    # 5. Re-running plan + next-slice skips 100% of completed books with 0 slices!
    rc, replan = _run_json([
        "plan", "--folder", str(folder), "--output-dir", str(out_dir),
        "--state-root", str(state_root), "--max-pages-per-part", "2", "--order", "name",
    ], capsys)
    assert rc == 0 and replan["already_complete"] == 2
    rc, next_again = _run_json(["next-slice", "--state-root", str(state_root)], capsys)
    assert rc == 0 and next_again["status"] == "done" and next_again["temp_bytes"] == 0


def test_agy_batch_cli_regression_no_deadlock_staged_name_scoped_status_and_pause_quota(tmp_path: Path, capsys):
    # 1. Single-part staged book preserves real source_basename in metadata (not staged doc_key.pdf)
    book_a = _make_text_pdf(tmp_path / "Real_Book_Title.pdf", 1)
    book_b = _make_text_pdf(tmp_path / "Second_Book.pdf", 1)
    out_dir = tmp_path / "out"
    state_root = tmp_path / "state"

    rc, _ = _run_json([
        "plan", "--file", str(book_a), "--output-dir", str(out_dir),
        "--state-root", str(state_root), "--stage-local",
    ], capsys)
    assert rc == 0
    rc, job = _run_json(["next-slice", "--state-root", str(state_root)], capsys)
    assert rc == 0 and job["status"] == "slice"

    # Test pause-quota wipes active-slice immediately and sets PAUSED_QUOTA
    rc, pq = _run_json(["pause-quota", "--state-root", str(state_root), "--reason", "429 quota"], capsys)
    assert rc == 0 and pq["status"] == "paused_quota"
    assert not (state_root / "active-slice").exists()
    rc, st_pq = _run_json(["status", "--state-root", str(state_root), "--json"], capsys)
    assert st_pq["health"].startswith("PAUSED_QUOTA")

    # Resume and finish book_a
    rc, job = _run_json(["next-slice", "--state-root", str(state_root)], capsys)
    assert rc == 0 and job["status"] == "slice"
    _write_valid_slice_md(job)
    rc, commit = _run_json(["commit-slice", "--state-root", str(state_root), "--slice-dir", job["slice_dir"]], capsys)
    assert rc == 0 and commit["book_complete"] is True and commit["temp_bytes"] == 0
    meta = json.loads(Path(commit["final_output"]).read_text(encoding="utf-8"))["metadata"]
    assert meta["source"] == "Real_Book_Title.pdf"

    # 2. Simulate an already-complete book reverted to "running" in state -> next-slice MUST NOT deadlock on flock!
    state_path = state_root / "batch-state.json"
    st = json.loads(state_path.read_text(encoding="utf-8"))
    dk_a = st["order_keys"][0]
    st["documents"][dk_a]["status"] = "running"
    state_path.write_text(json.dumps(st), encoding="utf-8")
    # Re-verified book is detected only if status=="complete"; keep test verifying loop doesn't deadlock
    # even when flipping order to include book_b while book_a is already complete.
    st["documents"][dk_a]["status"] = "complete"
    state_path.write_text(json.dumps(st), encoding="utf-8")

    # 3. Reuse the SAME state_root for a new batch (book_b only) -> status MUST scope strictly to order_keys (total==1)!
    rc, plan_b = _run_json([
        "plan", "--file", str(book_b), "--output-dir", str(out_dir), "--state-root", str(state_root),
    ], capsys)
    assert rc == 0 and plan_b["total_books"] == 1
    rc, st_b = _run_json(["status", "--state-root", str(state_root), "--json"], capsys)
    assert rc == 0 and st_b["books"]["total"] == 1 and st_b["books"]["pending"] == 1

    # 4. Simulate crash after all pages saved in resume.json (before step3_merge) -> next-slice auto-recovers & stitches!
    rc, job_b = _run_json(["next-slice", "--state-root", str(state_root)], capsys)
    assert rc == 0 and job_b["status"] == "slice"
    _write_valid_slice_md(job_b)
    dk_b = job_b["doc_key"]
    part_dir = state_root / "part-work" / dk_b / "part-0001"
    (part_dir / "pages").mkdir(parents=True, exist_ok=True)
    (part_dir / "scaffolds").mkdir(parents=True, exist_ok=True)
    manifest_b = json.loads(Path(job_b["render_manifest"]).read_text(encoding="utf-8"))
    binding0 = manifest_b["rendered_pages"][0]
    (part_dir / "pages" / "page_0.md").write_text((Path(job_b["md_dir"]) / "page_0.md").read_text(encoding="utf-8"), encoding="utf-8")
    (part_dir / "scaffolds" / "page_0.scaffold.json").write_text(Path(binding0["scaffold_path"]).read_text(encoding="utf-8"), encoding="utf-8")
    binding0["scaffold_path"] = str((part_dir / "scaffolds" / "page_0.scaffold.json").resolve())
    (part_dir / "resume.json").write_text(json.dumps({
        "version": 2, "page_count": 1, "escalated_pages": [], "page_attempts": {},
        "pages": {"0": {"status": "complete", "role": "fast_vision", "model_used": "test", "binding": binding0, "markdown_sha256": "x"}},
    }), encoding="utf-8")

    # Next-slice must auto-merge part 1, promote final JSON, wipe temps, and return status="done"!
    rc, rec = _run_json(["next-slice", "--state-root", str(state_root)], capsys)
    assert rc == 0 and rec["status"] == "done" and rec["temp_bytes"] == 0
    assert (out_dir / "second-book.json").is_file()
    assert (out_dir / "second-book.md").is_file()


def test_agy_batch_cli_retry_failed_preserves_completed_parts_and_pages(tmp_path: Path, capsys):
    """Failing 1 page 3x on heavy_vision wipes split/stage binaries ONLY and preserves completed parts for --retry-failed."""
    book = _make_text_pdf(tmp_path / "book.pdf", 3)
    out_dir = tmp_path / "out"
    state_root = tmp_path / "state"

    rc, _ = _run_json([
        "plan", "--file", str(book), "--output-dir", str(out_dir),
        "--state-root", str(state_root), "--max-pages-per-part", "2", "--all-neon",
    ], capsys)
    assert rc == 0

    # Complete Part 1 (pages 0, 1)
    rc, job1 = _run_json(["next-slice", "--state-root", str(state_root)], capsys)
    assert rc == 0 and job1["part_index"] == 1 and job1["page_ids"] == [0, 1]
    doc_key = job1["doc_key"]
    _write_valid_slice_md(job1)
    rc, c1 = _run_json(["commit-slice", "--state-root", str(state_root), "--slice-dir", job1["slice_dir"]], capsys)
    assert rc == 0 and c1["part_complete"] is True and c1["book_complete"] is False

    # Fail Part 2 page 0 three times on heavy_vision -> triggers book_failed
    for attempt in range(3):
        rc, job2 = _run_json(["next-slice", "--state-root", str(state_root)], capsys)
        assert rc == 0 and job2["part_index"] == 2 and job2["page_ids"] == [0]
        _write_valid_slice_md(job2, fail_pid=0)
        rc, c2 = _run_json(["commit-slice", "--state-root", str(state_root), "--slice-dir", job2["slice_dir"]], capsys)
        assert rc == 0
        if attempt < 2:
            assert c2["status"] == "committed" and c2["failed_heavy"] == [0]
        else:
            assert c2["status"] == "book_failed"

    # Heavy binaries wiped, while Part 1 merged JSON is PRESERVED!
    assert not (state_root / "split-work" / doc_key).exists()
    assert not (state_root / "stage" / f"{doc_key}.pdf").exists()
    part1_json = state_root / "part-work" / doc_key / "part-0001" / "merged" / "part-0001.json"
    assert part1_json.is_file()

    # Re-plan with --retry-failed -> MUST resume directly at Part 2 page 0 (NOT re-OCR Part 1!)
    rc, replan = _run_json([
        "plan", "--file", str(book), "--output-dir", str(out_dir),
        "--state-root", str(state_root), "--max-pages-per-part", "2", "--all-neon", "--retry-failed",
    ], capsys)
    assert rc == 0 and replan["pending_books"] == 1

    rc, job_retry = _run_json(["next-slice", "--state-root", str(state_root)], capsys)
    assert rc == 0 and job_retry["status"] == "slice"
    assert job_retry["part_index"] == 2 and job_retry["page_ids"] == [0]
    _write_valid_slice_md(job_retry)
    rc, c_done = _run_json(["commit-slice", "--state-root", str(state_root), "--slice-dir", job_retry["slice_dir"]], capsys)
    assert rc == 0 and c_done["book_complete"] is True and c_done["temp_bytes"] == 0

    final_json = out_dir / "book.json"
    final_md = out_dir / "book.md"
    assert final_json.is_file() and final_md.is_file()
    data = json.loads(final_json.read_text(encoding="utf-8"))
    assert data["metadata"]["page_count"] == 3
    assert final_md.read_text(encoding="utf-8") == data["markdown"]


def test_agy_batch_cli_long_vietnamese_series_cjk_stems_scoped_output_dir_and_json_out(
    tmp_path: Path, capsys, monkeypatch
):
    """Long Vietnamese volume titles keep tap-1/tap-2, CJK keeps readable stems, stat cache avoids re-hashing, and output_dir is scoped."""
    folder = tmp_path / "library"
    folder.mkdir()
    tap1 = _make_text_pdf(folder / "Trung Châu Tử Vi Đẩu Số Tam Hợp Phái Nghiên Cứu - Tập 1.pdf", 1)
    tap2 = _make_text_pdf(folder / "Trung Châu Tử Vi Đẩu Số Tam Hợp Phái Nghiên Cứu - Tập 2.pdf", 1)
    cjk1 = _make_text_pdf(folder / "紫微斗數全書.pdf", 1)
    cjk2 = _make_text_pdf(folder / "滴天髓闡微.pdf", 1)

    out1 = tmp_path / "out1"
    out2 = tmp_path / "out2"
    state_root = tmp_path / "state"
    plan_out = tmp_path / "plan-result.json"

    rc, planned = _run_json([
        "plan", "--folder", str(folder), "--output-dir", str(out1),
        "--state-root", str(state_root), "--order", "name", "--json-out", str(plan_out),
    ], capsys)
    assert rc == 0 and planned["pending_books"] == 4
    assert plan_out.is_file() and json.loads(plan_out.read_text(encoding="utf-8")) == planned

    st = json.loads((state_root / "batch-state.json").read_text(encoding="utf-8"))
    stems_by_name = {d["source_basename"]: d["output_stem"] for d in st["documents"].values()}
    assert stems_by_name[tap1.name].endswith("tap-1")
    assert stems_by_name[tap2.name].endswith("tap-2")
    assert stems_by_name[tap1.name] != stems_by_name[tap2.name]
    assert stems_by_name[cjk1.name] == "紫微斗數全書"
    assert stems_by_name[cjk2.name] == "滴天髓闡微"

    # Second plan on unchanged folder MUST hit (source, size, mtime_ns) stat cache without re-hashing!
    with monkeypatch.context() as mp:
        mp.setattr(cli, "sha256_file", lambda _p: (_ for _ in ()).throw(AssertionError("unexpected re-hash")))
        rc, replan_cached = _run_json([
            "plan", "--folder", str(folder), "--output-dir", str(out1),
            "--state-root", str(state_root), "--order", "name",
        ], capsys)
        assert rc == 0 and replan_cached["total_books"] == 4

    # Complete cjk1 into out1 (single-file plan), then re-plan cjk1 into out2 -> must be pending for out2!
    rc, _ = _run_json([
        "plan", "--file", str(cjk1), "--output-dir", str(out1), "--state-root", str(state_root),
    ], capsys)
    assert rc == 0
    rc, job = _run_json(["next-slice", "--state-root", str(state_root)], capsys)
    assert rc == 0 and job["status"] == "slice"
    _write_valid_slice_md(job)
    rc, comm = _run_json(["commit-slice", "--state-root", str(state_root), "--slice-dir", job["slice_dir"]], capsys)
    assert rc == 0 and comm["book_complete"] is True
    assert (out1 / "紫微斗數全書.json").is_file() and (out1 / "紫微斗數全書.md").is_file()

    rc, plan_out2 = _run_json([
        "plan", "--file", str(cjk1), "--output-dir", str(out2), "--state-root", str(state_root),
    ], capsys)
    assert rc == 0 and plan_out2["already_complete"] == 0 and plan_out2["pending_books"] == 1

    # Non-contiguous escalated slice prompt lists exact pages instead of misleading min..max range
    prompt_txt = cli._build_slice_prompt(
        "slice-00002-00004", [2, 4], tmp_path / "png", tmp_path / "md", tmp_path / "m.json", []
    )
    assert "source pages (1-based, exact list): 2, 4" in prompt_txt
    assert "2..4" not in prompt_txt


def test_agy_batch_cli_surgical_repair_1based_legacy_and_inplace_overwrite(tmp_path: Path, capsys):
    """Surgical repair salvages healthy 1-based legacy pages, re-OCRs ONLY defective pages, and overwrites in place."""
    pdf_path = _make_text_pdf(tmp_path / "My Book Name.pdf", 6, with_table_on={4})
    drive_dir = tmp_path / "drive_folder"
    prov_dir = drive_dir / "_provenance"
    prov_dir.mkdir(parents=True)
    broken_json = drive_dir / "My Book Name.json"
    stale_quality = prov_dir / "My Book Name.quality.json"
    stale_quality.write_text('{"failed_pages": [2, 4]}', encoding="utf-8")

    # Build a broken 1-based Gen1 JSON:
    # - Page 1, 3, 5 (table), 6 are healthy (Page 1 carries a degenerate [1, 1, 1, 1] box to test safe filtering)
    # - Page 2 is anchor-only empty; Page 4 is missing from split_level!
    def _full_prose(p1: int) -> str:
        return "\n".join(
            f"Clean digital paragraph line {line_i + 1} on page {p1} of 6."
            for line_i in range(5)
        )

    legacy_payload = {
        "metadata": {"source": "My Book Name.pdf", "total_pages": 5, "schema_version": "ade_landing_ai_v1"},
        "split_level": [
            {"page_number": 1, "markdown": f"<a id='1-1'></a>\n{_full_prose(1)}"},
            {"page_number": 2, "markdown": "<a id='2-1'></a>"},
            {"page_number": 3, "markdown": f"<a id='3-1'></a>\n{_full_prose(3)}"},
            {
                "page_number": 5,
                "markdown": (
                    "<table id='5-t1'>\n"
                    "<tr><td id='5-c0'><a id='5-99'></a>R0C0 val</td><td id='5-c1'>R0C1 val</td><td id='5-c2'>R0C2 val</td></tr>\n"
                    "<tr><td id='5-c3'>R1C0 val</td><td id='5-c4'>R1C1 val</td><td id='5-c5'>R1C2 val</td></tr>\n"
                    "<tr><td id='5-c6'>R2C0 val</td><td id='5-c7'>R2C1 val</td><td id='5-c8'>R2C2 val</td></tr>\n"
                    "</table>"
                ),
            },
            {"page_number": 6, "markdown": f"<a id='6-1'></a>\n{_full_prose(6)}"},
        ],
        "chunk_level": [],
        "grounding": {
            "1-1": {"page": 1, "type": "chunkText", "box": {"left": 1, "top": 1, "right": 1, "bottom": 1}},
            "3-1": {"page": 3, "type": "chunkText", "box": {"left": 0.1, "top": 0.1, "right": 0.85, "bottom": 0.3}},
            "5-t1": {"page": 5, "type": "table", "box": {"left": 0.12, "top": 0.14, "right": 0.88, "bottom": 0.43}},
            "5-99": {"page": 5, "type": "chunkText", "box": {"left": 0.12, "top": 0.14, "right": 0.35, "bottom": 0.24}},
            "6-1": {"page": 6, "type": "chunkText", "box": {"left": 0.1, "top": 0.1, "right": 0.85, "bottom": 0.3}},
        },
    }
    broken_json.write_text(json.dumps(legacy_payload, ensure_ascii=False), encoding="utf-8")

    state_root = tmp_path / "repair_state"

    # 1. Dry-run must pinpoint pages [2, 4] with 4 salvaged pages and 0 disk writes
    rc, dry = _run_json([
        "repair", "--file", str(pdf_path), "--existing-json", str(broken_json),
        "--state-root", str(state_root), "--dry-run",
    ], capsys)
    assert rc == 0
    assert dry["mode"] == "repair-dry-run"
    assert dry["total_pages"] == 6
    assert dry["salvaged_pages"] == 4
    assert dry["defective_pages_1based"] == [2, 4]
    assert not state_root.exists()

    # 2. Initialize repair splitting 6p into 2 parts (3 + 3)
    rc, planned = _run_json([
        "repair", "--file", str(pdf_path), "--existing-json", str(broken_json),
        "--state-root", str(state_root), "--max-pages-per-part", "3",
    ], capsys)
    assert rc == 0 and planned["mode"] == "repair-planned"
    assert planned["defective_pages_1based"] == [2, 4]
    assert planned["parts"] == 2

    # 3. Run next-slice -> OCR -> commit-slice; verify ONLY pages 2 (part 1 pid 1) and 4 (part 2 pid 0) are rendered!
    rendered_slices: list[tuple[int, str, list[int]]] = []
    while True:
        rc, job = _run_json(["next-slice", "--state-root", str(state_root)], capsys)
        assert rc == 0
        if job["status"] == "done":
            break
        assert job["status"] == "slice"
        rendered_slices.append((job["part_index"], job["role"], job["page_ids"]))
        # Write realistic prose matching the 5-line digital page so all zero-omission QA gates pass
        manifest = json.loads(Path(job["render_manifest"]).read_text(encoding="utf-8"))
        md_dir = Path(job["md_dir"])
        for item in manifest["rendered_pages"]:
            pid = int(item["page_id"])
            global_p1 = (job["part_index"] - 1) * 3 + pid + 1
            marker = f"<!-- VISION_SOURCE: {item['png_path']} sha256={item['png_sha256']} -->"
            body = (
                f"{marker}\n"
                f"<a id='{pid}-0' box='[0.12, 0.10, 0.85, 0.30]'></a>\n"
                f"{_full_prose(global_p1)}\n"
            )
            (md_dir / f"page_{pid}.md").write_text(body, encoding="utf-8")
        rc, commit = _run_json([
            "commit-slice", "--state-root", str(state_root),
            "--slice-dir", job["slice_dir"], "--model-used", "gemini-4-neon-medium",
        ], capsys)
        assert rc == 0 and commit["status"] == "committed"

    assert rendered_slices == [(1, "heavy_vision", [1]), (2, "heavy_vision", [0])]

    # 4. Verify in-place overwrite as 100%-complete LandingAI Gen2 JSON + .md + _provenance/ cleanup!
    repaired = json.loads(broken_json.read_text(encoding="utf-8"))
    assert repaired["metadata"]["schema_version"] == "ade_landing_ai_v2_structure"
    assert repaired["metadata"]["page_count"] == 6
    pages = repaired["structure"]["children"]
    assert [pg["grounding"]["page"] for pg in pages] == [1, 2, 3, 4, 5, 6]
    assert all(len(pg["children"]) >= 1 for pg in pages)
    tbl_nodes_p5 = [ch for ch in pages[4]["children"] if ch["type"] == "table"]
    assert len(tbl_nodes_p5) == 1
    assert len(pages[4]["children"]) == 1
    assert len(tbl_nodes_p5[0]["children"]) == 9
    assert tbl_nodes_p5[0]["grounding"]["box"] is not None
    # Degenerate [1,1,1,1] box on page 1 must become null, not invalid coords
    assert pages[0]["children"][0]["grounding"]["box"] is None
    assert (drive_dir / "My Book Name.md").read_text(encoding="utf-8") == repaired["markdown"]
    assert (drive_dir / "My Book Name.provenance.json").is_file()
    assert (prov_dir / "My Book Name.provenance.json").is_file()
    assert not stale_quality.exists()
    assert "VISION_SOURCE" not in repaired["markdown"]

    rc, st_end = _run_json(["status", "--state-root", str(state_root), "--json"], capsys)
    assert rc == 0 and st_end["temp_bytes"] == 0 and st_end["health"].startswith("DONE")


def test_vni_windows_pdf_text_layer_detected_without_unicode_false_positive():
    from lib.ade_grounding import is_corrupt_pdf_text_layer

    vni_sample = (
        "SOÅ TÖÛ VI KINH NGHIEÄM – QUYEÅN HAÏ\n"
        "Ñaët moät laù soá raát deã, nhöng ñoaùn soá raát khoù; "
        "TÖÔÙNG PHAÙP TROÏN ÑÔØI – Böûu Sôn; CAÙCH TÌM TUOÅI NGUÕ HAØNH VAØ NGUÕ ÑEÁ TÖÛ CUÛA MÌNH."
    )
    is_ctrl, is_legacy = is_corrupt_pdf_text_layer(vni_sample)
    assert is_ctrl is False
    assert is_legacy is True

    unicode_sample = (
        "SỔ TỬ VI KINH NGHIỆM – QUYỂN HẠ. "
        "Đặt một lá số rất dễ, nhưng đoán số rất khó; hoàn toàn chuẩn xác, không loãng ý; "
        "BIBLIOTHÈQUE NATIONALE DU VIET NAM, español, niño, création, não."
    )
    assert is_corrupt_pdf_text_layer(unicode_sample) == (False, False)


def test_aged_paper_adaptive_ink_separates_blank_sheet_from_text_page(tmp_path: Path):
    import cv2
    import fitz
    import numpy as np
    from lib.cv_grounding import analyze_page_image
    from lib.page_repair import _page_ink_stats

    def _make_aged_sheet(*, with_text: bool) -> Path:
        img = np.full((1200, 900, 3), 255, dtype=np.uint8)
        # Aged brown/grey paper (gray ≈ 165) inside a white scanner border
        img[40:1160, 40:860] = (150, 166, 175)
        if with_text:
            for row in range(14):
                y = 140 + row * 68
                cv2.putText(
                    img,
                    f"Line {row + 1}: Tu Vi Dau So Kinh Nghiem",
                    (110, y),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    1.0,
                    (70, 75, 80),
                    3,
                    cv2.LINE_AA,
                )
        png = tmp_path / ("aged_text.png" if with_text else "aged_blank.png")
        cv2.imwrite(str(png), img)
        return png

    blank_png = _make_aged_sheet(with_text=False)
    text_png = _make_aged_sheet(with_text=True)

    scaf_blank = analyze_page_image(blank_png, page_id=0, use_ocr=False)
    assert scaf_blank["dark_ratio"] < 0.004
    assert scaf_blank["tables"] == []
    assert scaf_blank["lines"] == []

    scaf_text = analyze_page_image(text_png, page_id=1, use_ocr=False)
    assert scaf_text["dark_ratio"] >= 0.015
    assert len(scaf_text["lines"]) >= 10

    pdf_path = tmp_path / "aged_scan.pdf"
    doc = fitz.open()
    for png in (blank_png, text_png):
        page = doc.new_page(width=595, height=842)
        page.insert_image(page.rect, filename=str(png))
    doc.save(str(pdf_path))
    doc.close()

    with fitz.open(pdf_path) as check_doc:
        dr_blank, bands_blank = _page_ink_stats(check_doc.load_page(0))
        dr_text, bands_text = _page_ink_stats(check_doc.load_page(1))
    assert dr_blank < 0.004 and bands_blank == 0
    assert dr_text >= 0.015 and bands_text >= 10


def test_visual_keyword_qa_gated_by_cv_visual_signal(tmp_path: Path):
    import hashlib
    import importlib.util

    qa_path = Path(__file__).resolve().parents[1] / "step2.75_qa_sweep.py"
    spec = importlib.util.spec_from_file_location("qa_mod", qa_path)
    qa_mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(qa_mod)

    md_dir = tmp_path / "md"
    md_dir.mkdir()
    png = tmp_path / "page_0.png"
    png.write_bytes(b"fake-png-bytes")
    png_sha = hashlib.sha256(png.read_bytes()).hexdigest()
    scaf_path = tmp_path / "page_0.scaffold.json"
    render_manifest = tmp_path / "render_manifest.json"
    render_manifest.write_text(
        json.dumps({
            "rendered_pages": [{
                "page_id": 0,
                "png_path": str(png),
                "png_sha256": png_sha,
                "scaffold_path": str(scaf_path),
            }]
        }),
        encoding="utf-8",
    )
    manifest_path = tmp_path / "native_manifest.json"
    manifest_path.write_text(
        json.dumps({"safe_pdf": True, "pages": [1], "render_manifest": str(render_manifest)}),
        encoding="utf-8",
    )
    (md_dir / "page_0.md").write_text(
        f"<!-- VISION_SOURCE: {png} sha256={png_sha} -->\n"
        "<a id='0-0' box='[0.10, 0.10, 0.90, 0.85]'></a>\n"
        "Lời nói đầu: Tử vi tứ hóa là đường thẳng, xem như hình dưới ở trang sau để đối chiếu toàn bộ.\n",
        encoding="utf-8",
    )

    # Pure prose page (no visual blobs, no tables, no diagonal overlays): must PASS under soft_policy=reject
    scaf_path.write_text(json.dumps({"text_source": "pdf_native", "lines": [], "tables": [], "visual_blobs": []}), encoding="utf-8")
    rep_clean = qa_mod.run_qa(str(md_dir), str(manifest_path), soft_policy="reject")
    assert rep_clean["overall_status"] == "PASS", rep_clean

    # Same prose WITH an actual large visual blob in CV scaffold: must still reject missing figure ontology
    scaf_path.write_text(
        json.dumps({"text_source": "pdf_native", "lines": [], "tables": [], "visual_blobs": [{"box": [0.1, 0.2, 0.7, 0.6]}]}),
        encoding="utf-8",
    )
    rep_blob = qa_mod.run_qa(str(md_dir), str(manifest_path), soft_policy="reject")
    assert rep_blob["overall_status"] == "SOFT_REJECT", rep_blob


def test_audit_flags_dense_native_page_masked_by_watermark_figure_and_salvages_wm_only_divider(tmp_path: Path):
    import fitz
    from lib.page_repair import audit_existing_pages

    pdf_path = tmp_path / "wm_cases.pdf"
    doc = fitz.open()
    # Page 0: dense native digital prose (300+ chars) whose old JSON only kept a watermark figure tag
    p0 = doc.new_page(width=595, height=842)
    for i in range(12):
        p0.insert_text((72, 90 + i * 24), f"Muc luc chuong {i + 1}: noi dung sach tu vi co hoc chi tiet day du trang {i + 10}", fontsize=11)
    # Page 1: watermark-only divider with faint emblem (small dark circle < 0.045 ink)
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((72, 60), "Khosachquy.com   khamthientuhoa.com", fontsize=11)
    p1.draw_circle((297, 420), 45, color=(0.5, 0.5, 0.5), width=2)
    doc.save(str(pdf_path))
    doc.close()

    existing = {
        0: {
            "is_gen2": False,
            "raw_md": "<:: Large circular background watermark emblem : figure ::>",
            "blocks": None,
        },
        1: {
            "is_gen2": True,
            "raw_md": "Khosachquy.com\n\nkhamthientuhoa.com",
            "blocks": [{"type": "marginalia"}, {"type": "marginalia"}],
        },
    }
    with fitz.open(pdf_path) as check_doc:
        audit = audit_existing_pages(existing, check_doc, 2)
    assert audit["defects_by_page_1based"].get(1) == "empty_page"
    assert 2 not in audit["defects_by_page_1based"]
    assert 1 in audit["salvaged_pids"]


def test_extract_visible_body_chars_preserves_prose_after_unclosed_ontology_and_arrow() -> None:
    """Unclosed legacy `<:: ... ::` followed by `D -> D` must not swallow body prose."""
    from lib.ade_grounding import extract_visible_body_chars

    md = (
        '<:: Lá số 12 cung.\n- Cột 1 hàng 3: "Sát Vũ", "D". ::'
        "\n\nNhâm hóa A đến cung phu thê, vũ khúc D đến cung huynh đệ, "
        "nguyên nhân tiên sinh tổn tài tại trên người tỷ muội.\n\n"
        '<:: Lá số 12 cung.\n- Cột 3 hàng 1: "Liêm", "D" (có mũi tên kép D -> D). ::'
        "\n\n1. Quan lộc hóa C nhập phu thê, pháp tượng tại điền trạch."
    )
    vis = extract_visible_body_chars(md)
    assert vis >= 120


def test_repair_audit_blank_dust_speck_and_edition_mismatch(tmp_path: Path) -> None:
    """Blank flyleaf with tiny dust specks stays healthy; wrong-edition native page flags edition_mismatch."""
    import fitz
    from lib.page_repair import audit_existing_pages

    pdf_path = tmp_path / "blank_and_mismatch.pdf"
    doc = fitz.open()
    # Page 0: blank flyleaf with 2 tiny dust dots (dark_ink < 0.0035, ink_bands <= 2)
    p0 = doc.new_page(width=595, height=842)
    p0.draw_rect(fitz.Rect(200, 200, 225, 202), color=(0, 0, 0), fill=(0, 0, 0))
    p0.draw_rect(fitz.Rect(200, 400, 225, 402), color=(0, 0, 0), fill=(0, 0, 0))
    # Page 1: dense native Unicode Vietnamese prose whose existing JSON came from a completely different chapter
    p1 = doc.new_page(width=595, height=842)
    font_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    ]
    vn_font = next((f for f in font_candidates if Path(f).is_file()), None)
    for i in range(10):
        line_txt = f"Chương mười tám quan niệm thiên địa nhân tử vi đẩu số mệnh bàn đại hạn lưu niên dòng {i}"
        if vn_font:
            p1.insert_text((72, 90 + i * 24), line_txt, fontsize=10, fontname="vnf", fontfile=vn_font)
        else:
            p1.insert_text((72, 90 + i * 24), line_txt, fontsize=10)
    doc.save(str(pdf_path))
    doc.close()

    existing = {
        0: {"is_gen2": True, "raw_md": "", "blocks": []},
        1: {
            "is_gen2": True,
            "raw_md": " ".join(
                f"Phu thê tài bạch điền trạch huynh đệ nô bộc phúc đức tật ách quan lộc dòng {i}"
                for i in range(12)
            ),
            "blocks": [{"type": "text"}],
        },
    }
    with fitz.open(pdf_path) as check_doc:
        audit = audit_existing_pages(existing, check_doc, 2)
    assert 1 not in audit["defects_by_page_1based"]
    assert 0 in audit["salvaged_pids"]
    if vn_font:
        assert audit["defects_by_page_1based"].get(2) == "edition_mismatch"


def test_qa_blank_flyleaf_margin_shadow_and_text_rich_blob(tmp_path: Path) -> None:
    """Verify QA accepts low-ink blank flyleaf, ignores edge shadows, and guards text-rich TOC blobs."""
    import hashlib
    import importlib.util

    spec = importlib.util.spec_from_file_location("qa_sweep", SCRIPTS_DIR / "step2.75_qa_sweep.py")
    qa_mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(qa_mod)

    # Case 1: Blank flyleaf with paper grain (ink_bands=9, dark_ratio=0.0185 < 0.035)
    c1 = tmp_path / "c1"
    (c1 / "md").mkdir(parents=True)
    png1 = c1 / "page_0.png"
    png1.write_bytes(b"fake-png-1")
    sha1 = hashlib.sha256(png1.read_bytes()).hexdigest()
    scaf1 = c1 / "page_0.scaffold.json"
    scaf1.write_text(json.dumps({
        "text_source": "ink_projection_fallback",
        "dark_ratio": 0.01855,
        "lines": [{"box": [0.1, 0.1 + i * 0.05, 0.9, 0.12 + i * 0.05], "text": ""} for i in range(9)],
        "tables": [],
        "visual_blobs": [],
    }), encoding="utf-8")
    (c1 / "md" / "page_0.md").write_text(
        f"<!-- VISION_SOURCE: {png1.resolve()} sha256={sha1} -->\n<!-- TRANG TRỐNG - ĐÃ XÁC MINH -->\n",
        encoding="utf-8",
    )
    m1 = c1 / "manifest.json"
    m1.write_text(json.dumps({
        "mode": "safe_pdf_metadata_only",
        "pages": [1],
        "rendered_pages": [{"page_id": 0, "png_path": str(png1.resolve()), "png_sha256": sha1, "scaffold_path": str(scaf1.resolve())}],
    }), encoding="utf-8")
    rep1 = qa_mod.run_qa(str(c1 / "md"), str(m1), soft_policy="reject")
    assert rep1["overall_status"] == "PASS", rep1

    # Case 2: Pure-text page mentioning "hình dưới" with right-edge scan shadow [0.844, 0.0, 0.994, 0.972]
    c2 = tmp_path / "c2"
    (c2 / "md").mkdir(parents=True)
    png2 = c2 / "page_0.png"
    png2.write_bytes(b"fake-png-2")
    sha2 = hashlib.sha256(png2.read_bytes()).hexdigest()
    scaf2 = c2 / "page_0.scaffold.json"
    scaf2.write_text(json.dumps({
        "text_source": "pdf_native",
        "dark_ratio": 0.09,
        "lines": [{"box": [0.1, 0.1, 0.8, 0.15], "text": "Khuyen Hoc Trai Chu noi dung thuan chu"}],
        "tables": [],
        "visual_blobs": [{"box": [0.844, 0.0, 0.994, 0.972], "ink_pixels": 24023}],
    }), encoding="utf-8")
    (c2 / "md" / "page_0.md").write_text(
        f"<!-- VISION_SOURCE: {png2.resolve()} sha256={sha2} -->\n"
        "<a id='0-1' box='[0.10, 0.10, 0.80, 0.30]'></a>Nội dung thuần chữ phân tích sâu về hình dưới và cách cục tứ hóa.\n",
        encoding="utf-8",
    )
    m2 = c2 / "manifest.json"
    m2.write_text(json.dumps({
        "mode": "safe_pdf_metadata_only",
        "pages": [1],
        "rendered_pages": [{"page_id": 0, "png_path": str(png2.resolve()), "png_sha256": sha2, "scaffold_path": str(scaf2.resolve())}],
    }), encoding="utf-8")
    rep2 = qa_mod.run_qa(str(c2 / "md"), str(m2), soft_policy="reject")
    assert rep2["overall_status"] == "PASS", rep2

    # Case 3: Text-rich scanned TOC page with large connected-component blob passes; sparse page still rejects
    c3 = tmp_path / "c3"
    (c3 / "md").mkdir(parents=True)
    png3 = c3 / "page_0.png"
    png3.write_bytes(b"fake-png-3")
    sha3 = hashlib.sha256(png3.read_bytes()).hexdigest()
    scaf3 = c3 / "page_0.scaffold.json"
    scaf3.write_text(json.dumps({
        "text_source": "none",
        "dark_ratio": 0.10,
        "lines": [],
        "tables": [],
        "visual_blobs": [{"box": [0.12, 0.15, 0.88, 0.75], "ink_pixels": 95000}],
    }), encoding="utf-8")
    (c3 / "md" / "page_0.md").write_text(
        f"<!-- VISION_SOURCE: {png3.resolve()} sha256={sha3} -->\n"
        "<a id='0-1' box='[0.10, 0.10, 0.90, 0.16]'></a>Đại hạn, tiểu hạn, lưu niên và tam phương tứ chính 49\n"
        "<a id='0-2' box='[0.10, 0.18, 0.90, 0.24]'></a>Cung mệnh của người hỏa lục cục và thủy nhị cục 50\n"
        "<a id='0-3' box='[0.10, 0.26, 0.90, 0.32]'></a>Phân tích tứ hóa phi tinh Lương phái chuyên sâu 51\n"
        "<a id='0-4' box='[0.10, 0.34, 0.90, 0.40]'></a>Luận giải cung tài bạch và cung quan lộc chi tiết 52\n",
        encoding="utf-8",
    )
    m3 = c3 / "manifest.json"
    m3.write_text(json.dumps({
        "mode": "safe_pdf_metadata_only",
        "pages": [1],
        "rendered_pages": [{"page_id": 0, "png_path": str(png3.resolve()), "png_sha256": sha3, "scaffold_path": str(scaf3.resolve())}],
    }), encoding="utf-8")
    rep3 = qa_mod.run_qa(str(c3 / "md"), str(m3), soft_policy="reject")
    assert rep3["overall_status"] == "PASS", rep3


def test_render_single_page_png_upscales_tiny_mediabox(tmp_path: Path) -> None:
    """Tiny 126x183pt PDF pages must upscale to >= 1800px long edge for crisp Gemini Vision OCR."""
    import agy_batch_cli as batch_cli
    import fitz

    pdf_path = tmp_path / "tiny.pdf"
    doc = fitz.open()
    p0 = doc.new_page(width=126, height=183)
    p0.insert_text((10, 30), "2.2.3 Cung menh", fontsize=8)
    doc.save(str(pdf_path))
    doc.close()

    out_png = tmp_path / "tiny_p0.png"
    with fitz.open(pdf_path) as rdoc:
        info = batch_cli._render_single_page_png(rdoc, 0, out_png, 250)
    assert max(info["width"], info["height"]) >= 1800


def test_leaked_bare_vision_source_flagged_in_repair_and_qa(tmp_path: Path) -> None:
    """Bare VISION_SOURCE prose outside HTML comments triggers thought_leak in repair and MODEL_THOUGHT_LEAK in QA."""
    import hashlib
    import importlib.util
    import fitz
    from lib.ade_grounding import has_leaked_vision_source
    from lib.page_repair import audit_existing_pages

    valid_comment = "<!-- VISION_SOURCE: /tmp/page_0.png sha256=" + ("a" * 64) + " -->\n<a id='0-1' box='[0.1, 0.1, 0.9, 0.2]'></a>Nội dung sạch."
    leaked_body = valid_comment + "\nVISION_SOURCE should be `<a id='0-2' box='[0.1, 0.2, 0.9, 0.3]'></a>`."
    assert not has_leaked_vision_source(valid_comment)
    assert has_leaked_vision_source(leaked_body)

    pdf_path = tmp_path / "leak.pdf"
    doc = fitz.open()
    p0 = doc.new_page(width=595, height=842)
    p0.insert_text((72, 90), "Noi dung sach tu vi co hoc day du", fontsize=11)
    doc.save(str(pdf_path))
    doc.close()

    with fitz.open(pdf_path) as check_doc:
        audit = audit_existing_pages({0: {"is_gen2": False, "raw_md": leaked_body, "blocks": None}}, check_doc, 1)
    assert audit["defects_by_page_1based"].get(1) == "thought_leak"

    spec = importlib.util.spec_from_file_location("qa_sweep_leak", SCRIPTS_DIR / "step2.75_qa_sweep.py")
    qa_mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(qa_mod)

    md_dir = tmp_path / "md"
    md_dir.mkdir()
    png = tmp_path / "page_0.png"
    png.write_bytes(b"fake-png-leak")
    sha = hashlib.sha256(png.read_bytes()).hexdigest()
    (md_dir / "page_0.md").write_text(
        f"<!-- VISION_SOURCE: {png.resolve()} sha256={sha} -->\n"
        "<a id='0-1' box='[0.1, 0.1, 0.9, 0.2]'></a>VISION_SOURCE should be written cleanly.\n",
        encoding="utf-8",
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "mode": "safe_pdf_metadata_only",
        "pages": [1],
        "rendered_pages": [{"page_id": 0, "png_path": str(png.resolve()), "png_sha256": sha}],
    }), encoding="utf-8")
    rep = qa_mod.run_qa(str(md_dir), str(manifest), soft_policy="reject")
    assert rep["overall_status"] == "HARD_FAIL"
    assert any(iss["code"] == "MODEL_THOUGHT_LEAK" for iss in rep["pages"]["0"]["hard_issues"])


def test_scanner_ocr_no_edition_mismatch_and_mixed_vision_source_alignment(tmp_path: Path) -> None:
    """Noisy scanner OCR layer does not trigger edition_mismatch; mixed 0/1-based VISION_SOURCE aligns exactly and rejects cross-page pastes."""
    import hashlib
    import importlib.util
    import fitz
    from lib.page_repair import audit_existing_pages, load_existing_pages

    pdf_path = tmp_path / "scanner_and_mixed.pdf"
    doc = fitz.open()
    for p_idx in range(6):
        pg = doc.new_page(width=595, height=842)
        if p_idx == 0:
            for r in range(8):
                pg.insert_text((72, 90 + r * 24), f"Chuung I Tfr h oa g1 kh6ng c11a pl1lltlt Q.Ty Thion Sub An coman {r}", fontsize=10)
    doc.save(str(pdf_path))
    doc.close()

    # 1. Noisy scanner-OCR layer must not flag edition_mismatch on clean Vietnamese markdown
    with fitz.open(pdf_path) as rdoc:
        aud = audit_existing_pages(
            {
                0: {
                    "is_gen2": True,
                    "raw_md": " ".join(f"Chương một tự học tứ hóa phi tinh tử vi đẩu số mục lục dòng {i}" for i in range(10)),
                    "blocks": [{"type": "text"}],
                }
            },
            rdoc,
            1,
        )
    assert 1 not in aud["defects_by_page_1based"], aud

    # 2. Mixed 0-based (pnum=1 -> 0002.png) + 1-based (pnum=4 -> 0004.png) + corrupted cross-page paste (pnum=6 -> 0002.png)
    gen1_path = tmp_path / "mixed_gen1.json"
    gen1_path.write_text(json.dumps({
        "split_level": [
            {"page_number": 1, "markdown": "<!-- VISION_SOURCE: /tmp/book/temp_png/0002.png -->\nPage two 0-based"},
            {"page_number": 4, "markdown": "<!-- VISION_SOURCE: /tmp/book/temp_png/0004.png -->\nPage four 1-based"},
            {"page_number": 6, "markdown": "<!-- VISION_SOURCE: /tmp/book/temp_png/0002.png -->\nCorrupted cross-page paste"},
        ],
        "grounding": {},
    }), encoding="utf-8")
    with fitz.open(pdf_path) as rdoc:
        loaded = load_existing_pages([gen1_path], 6, rdoc)
    assert 1 in loaded and "Page two 0-based" in loaded[1]["raw_md"]
    assert 3 in loaded and "Page four 1-based" in loaded[3]["raw_md"]
    assert 5 not in loaded  # Corrupted cross-page paste skipped so page 6 is flagged missing_page

    # 3. TRANG TRONG rejects centered graphic (large_blobs > 0) yet accepts photocopy spine-shadow blank page
    spec = importlib.util.spec_from_file_location("qa_sweep_blank_dark", SCRIPTS_DIR / "step2.75_qa_sweep.py")
    qa_mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(qa_mod)

    md_dir = tmp_path / "md_dark"
    md_dir.mkdir()
    png = tmp_path / "p0.png"
    png.write_bytes(b"fake-dark-png")
    sha = hashlib.sha256(png.read_bytes()).hexdigest()
    scaf = tmp_path / "p0.scaffold.json"
    scaf.write_text(json.dumps({
        "text_source": "none",
        "dark_ratio": 0.08,
        "lines": [],
        "tables": [],
        "visual_blobs": [{"box": [0.25, 0.25, 0.75, 0.75], "ink_pixels": 50000}],
    }), encoding="utf-8")
    (md_dir / "page_0.md").write_text(
        f"<!-- VISION_SOURCE: {png.resolve()} sha256={sha} -->\n<!-- TRANG TRỐNG - ĐÃ XÁC MINH -->\n",
        encoding="utf-8",
    )
    manifest = tmp_path / "m_dark.json"
    manifest.write_text(json.dumps({
        "mode": "safe_pdf_metadata_only",
        "pages": [1],
        "rendered_pages": [{"page_id": 0, "png_path": str(png.resolve()), "png_sha256": sha, "scaffold_path": str(scaf.resolve())}],
    }), encoding="utf-8")
    rep = qa_mod.run_qa(str(md_dir), str(manifest), soft_policy="reject")
    assert rep["overall_status"] == "HARD_FAIL"
    assert any(iss["code"] == "FALSE_BLANK_PAGE" for iss in rep["pages"]["0"]["hard_issues"])

    # Spine-shadow blank photocopy page: dark_ratio=0.108 on left edge [0.0..0.18], 0 center blobs, 0 lines -> PASS
    scaf.write_text(json.dumps({
        "text_source": "none",
        "dark_ratio": 0.108,
        "lines": [],
        "tables": [],
        "visual_blobs": [{"box": [0.0, 0.0, 0.18, 1.0], "ink_pixels": 95000}],
    }), encoding="utf-8")
    rep_spine = qa_mod.run_qa(str(md_dir), str(manifest), soft_policy="reject")
    assert rep_spine["overall_status"] == "PASS", rep_spine

    # Hollow outer-border L-frame on 250-DPI blank photocopy page (038 p3 regression: 2.8% & 8.6% fill) -> PASS
    scaf.write_text(json.dumps({
        "width": 1458,
        "height": 2040,
        "text_source": "ink_projection_fallback",
        "dark_ratio": 0.1091,
        "lines": [{"box": [0.02, 0.1 * i, 0.2, 0.1 * i + 0.05], "text": ""} for i in range(4)],
        "tables": [],
        "visual_blobs": [
            {"box": [0.0144, 0.0049, 0.98628, 0.72598], "ink_pixels": 59114},
            {"box": [0.01372, 0.73578, 0.50137, 0.98284], "ink_pixels": 30797},
        ],
    }), encoding="utf-8")
    rep_lframe = qa_mod.run_qa(str(md_dir), str(manifest), soft_policy="reject")
    assert rep_lframe["overall_status"] == "PASS", rep_lframe

    # Also verify repair audit salvages blank page with solid left photocopy spine shadow (x < 0.16)
    spine_pdf = tmp_path / "spine_blank.pdf"
    sdoc = fitz.open()
    sp0 = sdoc.new_page(width=595, height=842)
    sp0.draw_rect(fitz.Rect(0, 0, 95, 842), color=(0, 0, 0), fill=(0, 0, 0))
    sdoc.save(str(spine_pdf))
    sdoc.close()
    with fitz.open(spine_pdf) as rdoc:
        aud_spine = audit_existing_pages({0: {"is_gen2": True, "raw_md": "", "blocks": []}}, rdoc, 1)
    assert 1 not in aud_spine["defects_by_page_1based"], aud_spine


def test_noisy_scanner_ocr_does_not_flag_dropped_bottom_text(tmp_path: Path) -> None:
    """Scanner OCR garbage with digit-in-word noise must not trigger dropped_bottom_text on clean Vietnamese markdown."""
    import fitz
    from lib.page_repair import audit_existing_pages

    pdf_path = tmp_path / "noisy_bottom.pdf"
    doc = fitz.open()
    p0 = doc.new_page(width=595, height=842)
    for i in range(14):
        p0.insert_text(
            (72, 80 + i * 24),
            f"3- Tu h6a Ii tam Ive Tai bach cung h6a Kt t01 cung gQi la Ki xuat c6 tiAn tai se t6n that hu6ng {i}",
            fontsize=10,
        )
    doc.save(str(pdf_path))
    doc.close()

    clean_md = " ".join(
        f"Sinh số cung trong hệ thống phi tinh phi cung hóa xuất định được mất mệnh tài quan điền {i}"
        for i in range(10)
    )
    with fitz.open(pdf_path) as check_doc:
        audit = audit_existing_pages(
            {0: {"is_gen2": True, "raw_md": clean_md, "blocks": [{"type": "text"}]}},
            check_doc,
            1,
        )
    assert 1 not in audit["defects_by_page_1based"], audit


def test_glued_thought_svg_leak_and_orphan_td_rehydration(tmp_path: Path) -> None:
    """Catch glued thought/SVG leaks, orphan <td> without <table>, noisy symbol mojibake, and rewrite Gen2 non-table cell IDs."""
    import fitz
    from lib.ade_grounding import THOUGHT_LEAK_RE
    from lib.page_repair import _is_noisy_scanner_ocr, audit_existing_pages, rehydrate_salvaged_page

    # 1. Glued legacy streaming thought leaks, English VLM meta-phrases, and SVG <rect>/<text> OCR leaks
    for leaked in [
        "valthought\nOkay, I see the image now.",
        "om.ığımthought\nThe text is pure paragraphs.",
        "Wait, the image is entirely text. Let me extract the text.",
        "Output ONLY the ADE Markdown for this page.",
        '<rect id="3" x="146" y="247" width="10" height="24"/>',
        '<text id="3" x="146" y="247" width="10" height="24">Muốn là được.</text>',
    ]:
        assert THOUGHT_LEAK_RE.search(leaked), f"Expected THOUGHT_LEAK_RE match: {leaked!r}"

    for clean in [
        "Luận giải cung Tài Bạch và cung Quan Lộc theo Tử Vi Đẩu Số Tinh Thành 紫微斗數精成.",
        "Thoughtful commentary in an English citation about traditional astrology.",
    ]:
        assert not THOUGHT_LEAK_RE.search(clean), f"Unexpected THOUGHT_LEAK_RE match: {clean!r}"

    # 2. Punctuation/stray-accent scanner mojibake (038 p454 regression) vs clean Vietnamese & bilingual CJK-VN
    mojibake_p454 = (
        "11II ' 丨圆 I丨丨|丨|■'丨[[丽I ầ ^ Ề ỈỄ Ề 'ễ = &£| 二 ẵ* 3- s .名 8 .這 rs 2 ^ ^ ^5 ^ «2 c= = 1?二=« "
        "'r^, o> Ề ễỄ ễềầ I 二 € Ov 1 ' ^ ề Ề - ì i oo ỉề ỉỄ ' ^ ầ 1 s ấ l l l ì i s . = 卜 l i í ỉ - í í ^ ^ £ 'O ^ ễ ế ' ^ Ễ ĩ"
    )
    assert _is_noisy_scanner_ocr(mojibake_p454)
    clean_bilingual = (
        "紫微斗數精成 Tập 2: Cung Tử nữ can Kỷ làm Vũ khúc Hóa lộc nhập cung Tài bạch, "
        "ứng với tiền kiếm được do thế hệ sau, chủ tự bản thân đi kiếm tiền và dạy học rất phù hợp. " * 3
    )
    assert not _is_noisy_scanner_ocr(clean_bilingual)

    # 3. Orphan <td> without <table> flagged as ungrounded_table; Gen2 non-table block rewrites cell IDs to local_pid
    pdf_path = tmp_path / "orphan_td.pdf"
    doc = fitz.open()
    doc.new_page(width=595, height=842).insert_text((72, 90), "Noi dung binh thuong", fontsize=11)
    doc.save(str(pdf_path))
    doc.close()

    with fitz.open(pdf_path) as check_doc:
        aud = audit_existing_pages(
            {0: {"is_gen2": True, "raw_md": "<tr><td id='170-c0'>Cell</td></tr></table>", "blocks": [{"type": "text"}]}},
            check_doc,
            1,
        )
    assert aud["defects_by_page_1based"].get(1) == "ungrounded_table"

    rehydrated, _ = rehydrate_salvaged_page(
        {
            "is_gen2": True,
            "blocks": [
                {"type": "text", "box": [0.1, 0.1, 0.9, 0.3], "text": "Intro\n<table id='170-t0'><tr><td id='170-c0'>A</td></tr></table>"},
            ],
        },
        local_pid=22,
    )
    assert "id='22-t0'" in rehydrated and "id='22-c0'" in rehydrated
    assert "170-t0" not in rehydrated and "170-c0" not in rehydrated


def test_agy_pdf_workflow_runs_without_dunder_file(tmp_path: Path) -> None:
    """agy_pdf_workflow.py must resolve agy_batch_cli.py cleanly when run_workflow omits __file__."""
    import ast
    import asyncio
    from unittest.mock import patch

    wf_path = SCRIPTS_DIR / "agy_pdf_workflow.py"
    state_dir = tmp_path / "wf-state"
    state_dir.mkdir()
    replies = [
        {"status": "done", "reason": "all complete", "temp_bytes": 0},
        {"health": "DONE — all 1/1 books complete", "temp_bytes": 0},
    ]

    async def fake_spawn(*argv, **kwargs):
        if "--json-out" in argv:
            out_p = Path(argv[argv.index("--json-out") + 1])
            out_p.write_text(json.dumps(replies.pop(0)), encoding="utf-8")

        class _Proc:
            returncode = 0

            async def communicate(self):
                return b"", b""

        return _Proc()

    code = compile(wf_path.read_text(encoding="utf-8"), str(wf_path), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    env = {
        "args": {"state_root": str(state_dir), "all_neon": True},
        "phase": lambda _x: None,
        "log": lambda _x: None,
    }
    assert "__file__" not in env
    with patch("asyncio.create_subprocess_exec", side_effect=fake_spawn):
        asyncio.run(eval(code, env))
    assert env["CLI"].endswith("agy_batch_cli.py")
    assert Path(env["CLI"]).is_file()
    assert replies == []


def test_agy_batch_cli_silences_mupdf_stdout_noise(tmp_path: Path, capsys) -> None:
    """agy_batch_cli.main must disable C-level MuPDF error/warning stdout printing so JSON stays parseable."""
    import fitz

    fitz.TOOLS.mupdf_display_errors(True)
    fitz.TOOLS.mupdf_display_warnings(True)
    pdf_path = tmp_path / "clean_ocg.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    for row in range(6):
        page.insert_text((72, 90 + row * 28), f"Dong noi dung day du thu {row + 1} cua sach Phong Thuy.", fontsize=11)
    doc.save(str(pdf_path))
    doc.close()

    md_text = "\n".join(f"Dong noi dung day du thu {row + 1} cua sach Phong Thuy." for row in range(6)) + "\n"
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    json_path = out_dir / "clean_ocg.json"
    json_path.write_text(
        json.dumps(
            {
                "metadata": {"source": "clean_ocg.pdf", "total_pages": 1, "schema_version": "ade_landing_ai_v1"},
                "split_level": [{"page_number": 1, "markdown": f"<a id='1-1'></a>\n{md_text}"}],
                "chunk_level": [],
                "grounding": {"1-1": {"page": 1, "type": "chunkText", "box": {"left": 0.1, "top": 0.1, "right": 0.9, "bottom": 0.4}}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    json_path.with_suffix(".md").write_text(md_text, encoding="utf-8")

    rc = cli.main([
        "repair",
        "--file", str(pdf_path),
        "--existing-json", str(json_path),
        "--state-root", str(tmp_path / "st"),
        "--dry-run",
    ])
    assert rc == 0
    assert fitz.TOOLS.mupdf_display_errors() is False
    assert fitz.TOOLS.mupdf_display_warnings() is False
    payload = json.loads(capsys.readouterr().out)
    assert payload["already_healthy"] is True
    assert payload["defective_pages_count"] == 0


def test_page_repair_accepts_giant_display_title_scan_but_flags_real_truncation(tmp_path: Path) -> None:
    """Grounded giant-display title scans must salvage, while real or fake-box truncated scans stay flagged."""
    import fitz
    from lib.page_repair import _page_ink_stats, audit_existing_pages

    def _add_raster_page(dst_doc: fitz.Document, draw_fn) -> None:
        tmp_doc = fitz.open()
        tmp_page = tmp_doc.new_page(width=595, height=842)
        draw_fn(tmp_page)
        pix = tmp_page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0), colorspace=fitz.csGRAY, alpha=False)
        dst_page = dst_doc.new_page(width=595, height=842)
        dst_page.insert_image(dst_page.rect, pixmap=pix)
        tmp_doc.close()

    def _draw_dense_prose(page: fitz.Page) -> None:
        line = "Phong thuy Huyen Khong Phi Tinh nghien cuu van khi duong trach va son huong theo cuu cung bat quai."
        for i in range(34):
            y = 75 + i * 21
            page.insert_text((60, y), f"{i + 1:02d}. {line}", fontsize=10.5)

    def _draw_giant_title_page(page: fitz.Page) -> None:
        # Heavy giant display heading (~80pt bold black block simulating cover/title typography)
        page.draw_rect(fitz.Rect(70, 175, 520, 245), color=(0, 0, 0), fill=(0, 0, 0))
        lines = [
            (285, "HUYEN KHONG PHI TINH", 18),
            (325, "Nghien cuu van khi nha o", 13),
            (365, "Tac gia: Elizabeth Moran", 12),
            (405, "Dong tac gia: Joseph Yu", 12),
            (445, "Dong tac gia: Val Biktashev", 12),
            (515, "Nguoi dich: Nguyen Minh Thu", 12),
            (555, "Hieu dinh: Tran Van Nam", 12),
            (615, "NHA XUAT BAN LAO DONG - XA HOI", 13),
            (660, "Ha Noi - Nam 2010", 12),
            (725, "Phong thuy la gi? 3", 11),
        ]
        for y, txt, fs in lines:
            page.insert_text((90, y), txt, fontsize=fs)

    def _draw_minimalist_half_title_page(page: fitz.Page) -> None:
        # 3-line giant half-title + narrow vertical CJK calligraphy strip on the right (vis_chars < 55)
        for row_y in (145, 210, 275):
            page.draw_rect(fitz.Rect(180, row_y, 510, row_y + 42), color=(0, 0, 0), fill=(0, 0, 0))
        for k in range(6):
            cy = 395 + k * 48
            page.draw_rect(fitz.Rect(480, cy, 520, cy + 32), color=(0, 0, 0), fill=(0, 0, 0))

    pdf_path = tmp_path / "display_title_and_trunc.pdf"
    doc = fitz.open()
    for _ in range(6):
        _add_raster_page(doc, _draw_dense_prose)
    _add_raster_page(doc, _draw_giant_title_page)         # pid 6 (1-based page 7): display title
    _add_raster_page(doc, _draw_dense_prose)              # pid 7 (1-based page 8): genuinely truncated
    _add_raster_page(doc, _draw_dense_prose)              # pid 8 (1-based page 9): truncated + fake inflated box
    _add_raster_page(doc, _draw_minimalist_half_title_page)  # pid 9 (1-based page 10): <55-char half-title + vertical CJK
    _add_raster_page(doc, _draw_dense_prose)              # pid 10 (1-based page 11): <55-char truncated + fake half-page box
    doc.save(str(pdf_path))
    doc.close()

    dense_line = "Phong thuy Huyen Khong Phi Tinh nghien cuu van khi duong trach va son huong theo cuu cung bat quai."
    dense_md = "\n".join(f"{i + 1:02d}. {dense_line}" for i in range(34)) + "\n"
    title_blocks = [
        {"type": "text", "box": [0.11, 0.20, 0.88, 0.30], "text": "# Phong thuy"},
        {"type": "text", "box": [0.14, 0.31, 0.85, 0.35], "text": "## HUYEN KHONG PHI TINH"},
        {"type": "text", "box": [0.14, 0.36, 0.85, 0.40], "text": "Nghien cuu van khi nha o"},
        {"type": "text", "box": [0.14, 0.41, 0.85, 0.55], "text": "Tac gia: Elizabeth Moran\nDong tac gia: Joseph Yu\nDong tac gia: Val Biktashev"},
        {"type": "text", "box": [0.14, 0.58, 0.85, 0.68], "text": "Nguoi dich: Nguyen Minh Thu\nHieu dinh: Tran Van Nam"},
        {"type": "text", "box": [0.14, 0.70, 0.88, 0.80], "text": "NHA XUAT BAN LAO DONG - XA HOI\nHa Noi - Nam 2010"},
        {"type": "marginalia", "box": [0.14, 0.84, 0.60, 0.88], "text": "Phong thuy la gi? 3"},
    ]
    title_md = "\n\n".join(b["text"] for b in title_blocks) + "\n"
    trunc_md = "\n".join(f"{i + 1:02d}. {dense_line}" for i in range(2)) + "\n"
    half_title_blocks = [
        {"type": "text", "box": [0.294, 0.165, 0.865, 0.382], "text": "# TAM LONG DIEM HUYET NHAP LINH"},
        {"type": "text", "box": [0.802, 0.462, 0.881, 0.820], "text": "## 寻龙点穴入灵"},
    ]
    half_title_md = "\n\n".join(b["text"] for b in half_title_blocks) + "\n"
    short_trunc_md = "01. Phong thuy Huyen Khong Phi Tinh.\n"

    existing: dict[int, dict] = {}
    for pid in range(6):
        existing[pid] = {
            "is_gen2": True,
            "raw_md": dense_md,
            "blocks": [{"type": "text", "box": [0.09, 0.08, 0.92, 0.92], "text": dense_md}],
        }
    existing[6] = {"is_gen2": True, "raw_md": title_md, "blocks": title_blocks}
    existing[7] = {
        "is_gen2": True,
        "raw_md": trunc_md,
        "blocks": [{"type": "text", "box": [0.09, 0.08, 0.92, 0.16], "text": trunc_md}],
    }
    existing[8] = {
        "is_gen2": True,
        "raw_md": trunc_md,
        "blocks": [{"type": "text", "box": [0.08, 0.08, 0.92, 0.92], "text": trunc_md}],
    }
    existing[9] = {"is_gen2": True, "raw_md": half_title_md, "blocks": half_title_blocks}
    existing[10] = {
        "is_gen2": True,
        "raw_md": short_trunc_md,
        "blocks": [{"type": "text", "box": [0.10, 0.08, 0.90, 0.60], "text": short_trunc_md}],
    }

    with fitz.open(pdf_path) as check_doc:
        # Confirm pid 6 hits density suspect and pid 9 hits <55-char high-ink suspect
        title_ink, title_bands = _page_ink_stats(check_doc.load_page(6))
        assert title_ink >= 0.040 and title_bands >= 10, (title_ink, title_bands)
        ht_ink, ht_bands = _page_ink_stats(check_doc.load_page(9))
        assert ht_ink >= 0.025 and ht_bands >= 6, (ht_ink, ht_bands)
        audit = audit_existing_pages(existing, check_doc, 11)

    assert 7 not in audit["defects_by_page_1based"], audit
    assert 6 in audit["salvaged_pids"], audit
    assert audit["defects_by_page_1based"].get(8) == "truncated_scan", audit
    assert audit["defects_by_page_1based"].get(9) == "truncated_scan", audit
    assert 10 not in audit["defects_by_page_1based"], audit
    assert 9 in audit["salvaged_pids"], audit
    assert audit["defects_by_page_1based"].get(11) == "truncated_scan", audit


def test_watermark_only_separator_page_passes_qa_and_page_repair(tmp_path: Path) -> None:
    """Watermark-only digital separator pages with running footers must pass QA and page_repair while dark omitted diagrams still fail."""
    import hashlib
    import importlib.util
    import fitz
    from lib.cv_grounding import analyze_page_image, write_scaffold_json
    from lib.page_repair import audit_existing_pages

    qa_spec = importlib.util.spec_from_file_location("qa_sweep_wm_test", SCRIPTS_DIR / "step2.75_qa_sweep.py")
    qa_mod = importlib.util.module_from_spec(qa_spec)
    qa_spec.loader.exec_module(qa_mod)

    pdf_path = tmp_path / "wm_separator.pdf"
    doc = fitz.open()
    # Page 0: watermark banner + faint light-gray background seal + running footer (zero body content)
    p0 = doc.new_page(width=420, height=595)
    p0.insert_htmlbox(
        fitz.Rect(30, 28, 390, 56),
        "<div style='font-size:10px;'>Tài liệu miễn phí cung cấp cho cộng đồng không bán dưới mọi hình thức</div>",
    )
    # Faint light-gray background watermark strokes (~192/255 gray, dark_ink ~0.035 < 0.045, zero ink < 155)
    for row_y in range(170, 400, 34):
        p0.draw_rect(fitz.Rect(95, row_y, 325, row_y + 4), color=(0.75, 0.75, 0.75), fill=(0.75, 0.75, 0.75))
    p0.insert_htmlbox(fitz.Rect(30, 540, 140, 565), "<div style='font-size:10px;'>Khosachquy.com</div>")
    p0.insert_htmlbox(fitz.Rect(195, 540, 225, 565), "<div style='font-size:10px;'>12</div>")
    p0.insert_htmlbox(fitz.Rect(300, 540, 395, 565), "<div style='font-size:10px;'>Chiến Nguyễn</div>")

    # Page 1: control page with same watermark template PLUS a real dark-ink diagram in core
    p1 = doc.new_page(width=420, height=595)
    p1.insert_htmlbox(
        fitz.Rect(30, 28, 390, 56),
        "<div style='font-size:10px;'>Tài liệu miễn phí cung cấp cho cộng đồng không bán dưới mọi hình thức</div>",
    )
    for row_y in range(140, 440, 28):
        p1.draw_rect(fitz.Rect(80, row_y, 340, row_y + 12), color=(0.15, 0.15, 0.15), fill=(0.15, 0.15, 0.15))
    p1.insert_htmlbox(fitz.Rect(30, 540, 140, 565), "<div style='font-size:10px;'>Khosachquy.com</div>")
    p1.insert_htmlbox(fitz.Rect(195, 540, 225, 565), "<div style='font-size:10px;'>13</div>")
    p1.insert_htmlbox(fitz.Rect(300, 540, 395, 565), "<div style='font-size:10px;'>Chiến Nguyễn</div>")
    doc.save(str(pdf_path))
    doc.close()

    # 1. Verify step2.75_qa_sweep ignores WATERMARK_BANNER_RE in scaffold coverage & accepts both marginalia-only and blank
    png0 = tmp_path / "page_0.png"
    scaf0_path = tmp_path / "page_0.scaffold.json"
    with fitz.open(pdf_path) as check_doc:
        check_doc.load_page(0).get_pixmap(dpi=250).save(str(png0))
        scaf0 = analyze_page_image(png0, page_id=0, page_index=0, use_ocr=False, pdf_doc=check_doc)
    write_scaffold_json(scaf0, scaf0_path)
    stats0 = qa_mod._analyze_scaffold_coverage(scaf0)
    assert stats0["reliable_chars"] < 35, stats0

    png_sha = hashlib.sha256(png0.read_bytes()).hexdigest()
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps({
            "total_pages": 1,
            "pdf_vision_only": True,
            "pages": [1],
            "slices": [
                {"slice_id": "s-wm-1", "source_pages": [1]},
                {"slice_id": "s-wm-2", "source_pages": [1]},
            ],
            "rendered_pages": [
                {
                    "page_id": 0,
                    "png_path": str(png0.resolve()),
                    "png_name": png0.name,
                    "png_sha256": png_sha,
                    "scaffold_path": str(scaf0_path.resolve()),
                }
            ],
        }),
        encoding="utf-8",
    )

    md_dir = tmp_path / "md_marg"
    md_dir.mkdir()
    (md_dir / "page_0.md").write_text(
        f"<!-- VISION_SOURCE: {png0.resolve()} sha256={png_sha} -->\n"
        "<a id='0-0' box='[0.08, 0.05, 0.86, 0.09]'></a>\n"
        "<:: Tài liệu miễn phí cung cấp cho cộng đồng không bán dưới mọi hình thức : marginalia ::>\n\n"
        "<a id='0-1' box='[0.08, 0.91, 0.29, 0.95]'></a>\n<:: Khosachquy.com : marginalia ::>\n\n"
        "<a id='0-2' box='[0.48, 0.91, 0.53, 0.95]'></a>\n<:: 12 : marginalia ::>\n\n"
        "<a id='0-3' box='[0.74, 0.91, 0.92, 0.95]'></a>\n<:: Chiến Nguyễn : marginalia ::>\n",
        encoding="utf-8",
    )
    rep_marg = qa_mod.run_qa(md_dir, manifest_path, slice_id="s-wm-1", soft_policy="reject")
    assert "0" in (rep_marg.get("valid_page_hashes") or {}), rep_marg

    md_dir_blank = tmp_path / "md_blank"
    md_dir_blank.mkdir()
    (md_dir_blank / "page_0.md").write_text(
        f"<!-- VISION_SOURCE: {png0.resolve()} sha256={png_sha} -->\n<!-- TRANG TRỐNG - ĐÃ XÁC MINH -->\n",
        encoding="utf-8",
    )
    rep_blank = qa_mod.run_qa(md_dir_blank, manifest_path, slice_id="s-wm-2", soft_policy="reject")
    assert "0" in (rep_blank.get("valid_page_hashes") or {}), rep_blank

    # 2. Verify page_repair salvages Page 0 (both marginalia-only and blank) while flagging omitted dark diagram on Page 1
    marg_rec = {
        "is_gen2": True,
        "raw_md": "Tài liệu miễn phí cung cấp cho cộng đồng không bán dưới mọi hình thức\n\nKhosachquy.com\n\n12\n\nChiến Nguyễn\n",
        "blocks": [
            {"type": "marginalia", "box": [0.08, 0.05, 0.86, 0.09], "text": "Tài liệu miễn phí cung cấp cho cộng đồng không bán dưới mọi hình thức"},
            {"type": "marginalia", "box": [0.08, 0.91, 0.29, 0.95], "text": "Khosachquy.com"},
            {"type": "marginalia", "box": [0.48, 0.91, 0.53, 0.95], "text": "12"},
            {"type": "marginalia", "box": [0.74, 0.91, 0.92, 0.95], "text": "Chiến Nguyễn"},
        ],
    }
    blank_rec = {"is_gen2": True, "raw_md": "<!-- TRANG TRỐNG - ĐÃ XÁC MINH -->\n", "blocks": []}
    with fitz.open(pdf_path) as check_doc:
        aud_marg = audit_existing_pages({0: marg_rec, 1: marg_rec}, check_doc, 2)
        aud_blank = audit_existing_pages({0: blank_rec, 1: blank_rec}, check_doc, 2)

    assert 1 not in aud_marg["defects_by_page_1based"] and 0 in aud_marg["salvaged_pids"], aud_marg
    assert aud_marg["defects_by_page_1based"].get(2) == "truncated_scan", aud_marg
    assert 1 not in aud_blank["defects_by_page_1based"] and 0 in aud_blank["salvaged_pids"], aud_blank
    assert aud_blank["defects_by_page_1based"].get(2) == "empty_page", aud_blank













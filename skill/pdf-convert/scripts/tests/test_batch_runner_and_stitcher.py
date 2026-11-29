"""Regression tests for lossless PDF splitting, streaming ADE part stitching,
.ade_v2.json batch_manifest exclusion, and symlinked venv bind-root discovery.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import fitz
import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

import safe_pdf_pipeline
from lib.batch_manifest import is_conversion_output
from lib.part_stitcher import (
    StitchError,
    inspect_pdf_page_count,
    sha256_file,
    split_pdf_lossless,
    stitch_part_artifacts,
)


def _make_pdf(path: Path, page_count: int) -> Path:
    doc = fitz.open()
    for idx in range(page_count):
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 72), f"Synthetic Page {idx + 1} of {page_count}")
    doc.save(str(path))
    doc.close()
    return path


def _make_part_ade_json(path: Path, page_count: int, source_name: str) -> Path:
    split_level = []
    chunk_level = []
    grounding = {}
    full_parts = []
    for p in range(page_count):
        cid_text = f"{p}-0"
        cid_tbl = f"{p}-1"
        cid_cell = f"{p}-t0-r0-c0"
        md = (
            f"<a id='{cid_text}'></a>\n\nHeading page {p}\n\n"
            f"<table id='{cid_tbl}'><tr><td id='{cid_cell}'>Cell {p}</td></tr></table>"
        )
        full_parts.append(md)
        split_level.append({"page_number": p, "markdown": md})
        chunk_level.append({"chunk_id": cid_text, "page_number": p, "type": "chunkText", "content": f"Heading page {p}"})
        chunk_level.append({
            "chunk_id": cid_tbl,
            "page_number": p,
            "type": "chunkTable",
            "content": f"<table id='{cid_tbl}'><tr><td id='{cid_cell}'>Cell {p}</td></tr></table>",
        })
        grounding[cid_text] = {"type": "chunkText", "page": p, "bbox": [0.1, 0.1, 0.9, 0.2]}
        grounding[cid_tbl] = {"type": "chunkTable", "page": p, "bbox": [0.1, 0.3, 0.9, 0.6]}
        grounding[cid_cell] = {
            "type": "tableCell",
            "page": p,
            "bbox": [0.1, 0.3, 0.5, 0.45],
            "position": {"row": 0, "col": 0, "rowspan": 1, "colspan": 1, "chunk_id": cid_tbl},
        }
    payload = {
        "metadata": {
            "source": source_name,
            "total_pages": page_count,
            "total_chunks": len(chunk_level),
            "grounded_elements": len(grounding),
            "schema_version": "ade_landing_ai_v2",
        },
        "top_level": {"full_markdown": "\n\n".join(full_parts)},
        "split_level": split_level,
        "chunk_level": chunk_level,
        "grounding": grounding,
        "grounding_map": grounding,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_venv_bind_root_handles_symlinked_python_under_home(tmp_path: Path, monkeypatch):
    fake_home = tmp_path / "home"
    venv = fake_home / ".claude" / "skills" / ".venv"
    (venv / "bin").mkdir(parents=True)
    fake_sys_python = tmp_path / "usr_bin_python3"
    fake_sys_python.write_text("#!/bin/sh\n", encoding="utf-8")
    venv_py = venv / "bin" / "python3"
    venv_py.symlink_to(fake_sys_python)

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(safe_pdf_pipeline.sys, "prefix", str(venv))
    monkeypatch.setattr(safe_pdf_pipeline.sys, "executable", str(venv_py))

    roots = safe_pdf_pipeline._venv_bind_root()
    assert venv.resolve() in roots

    monkeypatch.setattr(safe_pdf_pipeline.sys, "prefix", "/usr")
    monkeypatch.setattr(safe_pdf_pipeline.sys, "executable", "/usr/bin/python3")
    assert safe_pdf_pipeline._venv_bind_root() == ()


def test_batch_manifest_excludes_ade_v2_sidecar():
    assert is_conversion_output("book.json") is True
    assert is_conversion_output("book.ade_v2.json") is False
    assert is_conversion_output("book.ade_v1.json") is False
    assert is_conversion_output("book.provenance.json") is False
    assert is_conversion_output("book.quality.json") is False


def test_part_stitcher_lossless_split_reuse_and_streaming_stitch(tmp_path: Path):
    src_pdf = _make_pdf(tmp_path / "big_book.pdf", 5)
    assert inspect_pdf_page_count(src_pdf) == 5

    split_dir = tmp_path / "split"
    parts = split_pdf_lossless(src_pdf, split_dir, max_pages_per_part=2)
    assert len(parts) == 3
    assert [p["page_count"] for p in parts] == [2, 2, 1]
    assert [p["page_offset"] for p in parts] == [0, 2, 4]
    inodes_first = [Path(p["path"]).stat().st_ino for p in parts]

    parts_again = split_pdf_lossless(src_pdf, split_dir, max_pages_per_part=2)
    assert [Path(p["path"]).stat().st_ino for p in parts_again] == inodes_first

    for p in parts:
        p_json = tmp_path / "parts_out" / f"part_{p['part_index']}.json"
        _make_part_ade_json(p_json, p["page_count"], f"part_{p['part_index']}.pdf")
        p["output_json"] = str(p_json)

    final_json = tmp_path / "out" / "big-book.json"
    res = stitch_part_artifacts(
        parts,
        final_json,
        source_basename=src_pdf.name,
        source_sha256=sha256_file(src_pdf),
        total_source_pages=5,
        export_v1=True,
    )
    assert final_json.is_file()
    assert Path(res["provenance_json"]).is_file()
    assert res["ade_v1_json"] and Path(res["ade_v1_json"]).is_file()

    # Primary output <book>.json is now LandingAI Gen2 (dpt-3 / OpenAPI v1.1.0) by default!
    v2 = json.loads(final_json.read_text(encoding="utf-8"))
    assert v2["metadata"]["schema_version"] == "ade_landing_ai_v2_structure"
    assert v2["metadata"]["page_count"] == 5
    assert v2["structure"]["type"] == "document"
    assert len(v2["structure"]["children"]) == 5
    assert v2["structure"]["children"][4]["grounding"]["page"] == 5
    assert "4-t0-r0-c0" in v2["markdown"]

    # Optional legacy Gen1 sidecar (.ade_v1.json) keeps rewritten IDs & mirrored grounding_map
    v1 = json.loads(Path(res["ade_v1_json"]).read_text(encoding="utf-8"))
    assert v1["metadata"]["total_pages"] == 5
    assert [sp["page_number"] for sp in v1["split_level"]] == [0, 1, 2, 3, 4]
    assert "2-0" in v1["grounding"]
    assert "2-t0-r0-c0" in v1["grounding"]
    assert v1["grounding"]["2-t0-r0-c0"]["page"] == 2
    assert v1["grounding"]["2-t0-r0-c0"]["position"]["chunk_id"] == "2-1"
    assert "<a id='4-0'></a>" in v1["split_level"][4]["markdown"]
    assert "<td id='4-t0-r0-c0'>" in v1["top_level"]["full_markdown"]
    assert v1["grounding"] == v1["grounding_map"]

    trunc_out = tmp_path / "out" / "trunc.json"
    with pytest.raises(StitchError, match="coverage too low"):
        stitch_part_artifacts(
            parts[:1],
            trunc_out,
            source_basename=src_pdf.name,
            source_sha256=sha256_file(src_pdf),
            total_source_pages=5,
        )
    assert not trunc_out.exists()
